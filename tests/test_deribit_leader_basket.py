import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from decimal import Decimal

from independent_radar.deribit_leader_basket import DeribitLeaderBasket


class FakeExecutor:
    def __init__(self, position=0, partial=False, margin_error=False, notional_limit=Decimal("100000")):
        self.position=Decimal(str(position)); self.orders=[]
        self.partial=partial; self.margin_error=margin_error; self.notional_limit=Decimal(str(notional_limit))
    def order_notional_usd(self,instrument,amount):
        value=Decimal(str(amount))
        if value>self.notional_limit: raise RuntimeError("USD 50 order cap")
        return value
    def _enforce_effective_leverage_cap(self,instrument,amount):
        if self.margin_error: raise RuntimeError("effective leverage exceeds 3x")
    def get_position(self,instrument): return {"size":str(self.position)}
    def submit_order(self,*,instrument_name,side,amount,label,reduce_only=False):
        if self.margin_error and not reduce_only: raise RuntimeError("3x cap")
        amount=Decimal(str(amount)); delta=amount if side=="buy" else -amount
        if reduce_only and (self.position==0 or abs(delta)>abs(self.position) or
                            (self.position>0 and delta>0) or (self.position<0 and delta<0)):
            raise AssertionError("invalid reduce-only order")
        self.orders.append({"side":side,"amount":amount,"reduce_only":reduce_only})
        self.position += delta if not self.partial else delta/2
        return {"order":{"order_id":"fake-"+str(len(self.orders))}}
    def get_order_state(self,order_id):
        amount=self.orders[-1]["amount"]
        return {"order_state":"filled" if not self.partial else "cancelled",
                "filled_amount":str(amount if not self.partial else amount/2)}
    def cancel_order(self,order_id): return {"order_id":order_id}
    def get_user_trades_by_order(self,order_id): return []


class FakeMirror:
    def __init__(self,path,executor):
        self.path=path; self.executor=executor; self.execute_enabled=True
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE hl_mirror_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            conn.execute("""CREATE TABLE hl_deribit_positions(
                wallet TEXT NOT NULL,coin TEXT NOT NULL,instrument_name TEXT NOT NULL,
                side TEXT NOT NULL,target_amount TEXT NOT NULL,updated_at TEXT NOT NULL,
                PRIMARY KEY(wallet,coin))""")
        @contextmanager
        def db():
            conn=sqlite3.connect(path,timeout=20); conn.row_factory=sqlite3.Row
            try: yield conn; conn.commit()
            except Exception: conn.rollback(); raise
            finally: conn.close()
        self.db=db
    def _place(self,instrument,side,amount,*,reduce_only=False,label,wallet,coin):
        result=self.executor.submit_order(instrument_name=instrument,side=side,amount=amount,
            label=label,reduce_only=reduce_only)
        state=self.executor.get_order_state(result["order"]["order_id"])
        filled=Decimal(str(state["filled_amount"]))
        if state["order_state"]!="filled" or filled<Decimal(str(amount)):
            return {"status":"PARTIAL_OR_UNFILLED","filled_amount":str(filled)}
        return {"status":"FILLED","order_id":result["order"]["order_id"]}
    def _set_active_wallet(self,value): pass


class BasketTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.path=self.tmp.name+"/basket.sqlite"
    def tearDown(self): self.tmp.cleanup()
    def make(self,executor):
        self.mirror=FakeMirror(self.path,executor); return DeribitLeaderBasket(self.mirror)
    def seed(self,basket,rows):
        with basket.mirror.db() as conn:
            for wallet,side,amount in rows:
                conn.execute("""INSERT INTO hl_deribit_leader_allocations
                    (wallet,coin,instrument_name,side,target_amount,source_size,updated_at)
                    VALUES(?,?,?,?,?,?,?)""",(wallet,"BTC","BTC-PERPETUAL",side,str(amount),"1","t0"))

    def test_migration_idempotent(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE TABLE hl_mirror_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            conn.execute("""CREATE TABLE hl_deribit_positions(wallet TEXT,coin TEXT,instrument_name TEXT,
                side TEXT,target_amount TEXT,updated_at TEXT,PRIMARY KEY(wallet,coin))""")
            conn.execute("INSERT INTO hl_deribit_positions VALUES('leader-a','BTC','BTC-PERPETUAL','LONG','2','t0')")
        mirror=FakeMirror.__new__(FakeMirror); mirror.path=self.path; mirror.executor=FakeExecutor(2); mirror.execute_enabled=True
        @contextmanager
        def db():
            conn=sqlite3.connect(self.path,timeout=20); conn.row_factory=sqlite3.Row
            try: yield conn; conn.commit()
            except Exception: conn.rollback(); raise
            finally: conn.close()
        mirror.db=db
        a=DeribitLeaderBasket(mirror); b=DeribitLeaderBasket(mirror)
        self.assertEqual(len(a.allocations()),1); self.assertEqual(len(b.allocations()),1)

    def test_exit_one_preserves_other_four_and_uses_reduce_only_delta(self):
        ex=FakeExecutor(50); basket=self.make(ex)
        self.seed(basket,[(f"leader-{i}","LONG",10) for i in range(5)])
        result=basket.reconcile(remove_wallets=["leader-0"])
        self.assertEqual(result["status"],"MIRROR_CYCLE_COMPLETE")
        self.assertEqual(ex.position,Decimal("40")); self.assertEqual(len(basket.allocations()),4)
        self.assertTrue(ex.orders[0]["reduce_only"]); self.assertEqual(ex.orders[0]["amount"],Decimal("10"))

    def test_opposing_share_exit_that_increases_net_is_safe_hold(self):
        ex=FakeExecutor(30); basket=self.make(ex)
        self.seed(basket,[("long-a","LONG",40),("short-b","SHORT",10)])
        result=basket.reconcile(remove_wallets=["short-b"])
        self.assertEqual(result["status"],"SAFE_HOLD")
        self.assertEqual(result["reason"],"DIRECTION_CONFLICT_NET_EXPOSURE_WOULD_INCREASE")
        self.assertEqual(ex.orders,[]); self.assertEqual(len(basket.allocations()),2)

    def test_exchange_mismatch_is_safe_hold(self):
        ex=FakeExecutor(31); basket=self.make(ex); self.seed(basket,[("leader-a","LONG",30)])
        result=basket.reconcile({("leader-a","BTC"):{"instrument_name":"BTC-PERPETUAL","signed_amount":20}})
        self.assertEqual(result["status"],"SAFE_HOLD"); self.assertEqual(result["reason"],"EXCHANGE_POSITION_MISMATCH")
        self.assertEqual(ex.orders,[])

    def test_partial_fill_is_safe_hold_and_does_not_commit_ledger(self):
        ex=FakeExecutor(50,partial=True); basket=self.make(ex)
        self.seed(basket,[(f"leader-{i}","LONG",10) for i in range(5)])
        result=basket.reconcile(remove_wallets=["leader-0"])
        self.assertEqual(result["status"],"SAFE_HOLD")
        self.assertEqual(result["reason"],"PARTIAL_OR_UNCONFIRMED_FILL")
        self.assertEqual(len(basket.allocations()),5)

    def test_3x_margin_rejection_is_safe_hold(self):
        ex=FakeExecutor(10,margin_error=True); basket=self.make(ex); self.seed(basket,[("leader-a","LONG",10)])
        result=basket.reconcile({("leader-a","BTC"):{"instrument_name":"BTC-PERPETUAL","signed_amount":20}})
        self.assertEqual(result["status"],"SAFE_HOLD")
        self.assertEqual(result["reason"],"ORDER_OR_MARGIN_VALIDATION_FAILED")
        self.assertEqual(len(basket.allocations()),1)

    def test_order_over_50_usd_is_blocked(self):
        ex=FakeExecutor(10,notional_limit=Decimal("50")); basket=self.make(ex)
        self.seed(basket,[("leader-a","LONG",10)])
        result=basket.reconcile({("leader-a","BTC"):{"instrument_name":"BTC-PERPETUAL","signed_amount":70}})
        self.assertEqual(result["status"],"SAFE_HOLD")
        self.assertEqual(result["reason"],"ORDER_OR_MARGIN_VALIDATION_FAILED")
        self.assertEqual(ex.orders,[])

    def test_selects_maximum_five_from_ten(self):
        rows=[({"address":f"leader-{i}"},{"profile":{"metrics":{"score":i,"profitFactor":2,"maxDd30dPct":4}}},{}) for i in range(10)]
        chosen=DeribitLeaderBasket.rank_eligible(rows,5)
        self.assertEqual(len(chosen),5); self.assertEqual(chosen[0][0]["address"],"leader-9")


if __name__=="__main__": unittest.main()
