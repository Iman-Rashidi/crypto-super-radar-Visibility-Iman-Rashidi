import os, tempfile, unittest
from decimal import Decimal
from independent_radar.smart_wallet_mirror import SmartWalletMirror
from independent_radar.copytop_fifo import CopyTopFIFO

class Resp:
    def __init__(self,data): self.data=data
    def raise_for_status(self): pass
    def json(self): return self.data
class Session:
    def __init__(self,items): self.items=list(items); self.calls=[]
    def get(self,url,params=None,timeout=None):
        self.calls.append((url,params))
        return Resp(self.items.pop(0))

class CopyTopFifoTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        path=os.path.join(self.tmp.name,"mirror.sqlite3")
        self.m=SmartWalletMirror(path)
        self.m.register("trader-1","Trader One",10000)
        self.f=CopyTopFIFO(path)
    def tearDown(self): self.tmp.cleanup()
    def fill(self,tx,side,q,p,at,fee=0):
        return self.f.record_verified_fill("trader-1",tx,0,"ethereum","0xtoken",side,q,p,at,fee)
    def test_multiple_buys_and_full_sell_fifo(self):
        self.fill("b1","buy","2","10","2026-12-01T10:00:00Z")
        self.fill("b2","buy","3","20","2026-12-01T11:00:00Z")
        r=self.fill("s1","sell","5","25","2026-12-01T12:00:00Z")
        self.assertEqual(Decimal(r["realized_pnl_usd"]),Decimal("45"))
        self.assertAlmostEqual(float(r["realized_return_pct"]),56.25)
    def test_partial_sell_then_remaining_lot(self):
        self.fill("b1","buy","4","10","2026-12-01T10:00:00Z")
        self.assertEqual(Decimal(self.fill("s1","sell","1","12","2026-12-01T11:00:00Z")["realized_pnl_usd"]),Decimal("2"))
        self.assertEqual(Decimal(self.fill("s2","sell","3","11","2026-12-01T12:00:00Z")["realized_pnl_usd"]),Decimal("3"))
    def test_two_consecutive_losses_fire(self):
        self.fill("b1","buy","1","100","2026-12-01T10:00:00Z")
        self.assertEqual(self.fill("s1","sell","1","90","2026-12-01T11:00:00Z")["fire_status"],"ACTIVE")
        self.fill("b2","buy","1","100","2026-12-01T12:00:00Z")
        r=self.fill("s2","sell","1","80","2026-12-01T13:00:00Z")
        self.assertEqual(r["fire_status"],"FIRED")
        self.assertEqual(self.m.trader("trader-1")["loss_streak"],2)
    def test_win_resets_streak(self):
        self.fill("b1","buy","1","100","2026-12-01T10:00:00Z")
        self.fill("s1","sell","1","90","2026-12-01T11:00:00Z")
        self.fill("b2","buy","1","100","2026-12-01T12:00:00Z")
        self.fill("s2","sell","1","110","2026-12-01T13:00:00Z")
        self.assertEqual(self.m.trader("trader-1")["loss_streak"],0)
    def test_oversell_fails_closed_and_rolls_back(self):
        with self.assertRaisesRegex(ValueError,"INSUFFICIENT_VERIFIED_BUY_QUANTITY"):
            self.fill("s1","sell","1","12","2026-12-01T11:00:00Z")
        with self.f.db() as c: self.assertEqual(c.execute("SELECT COUNT(*) FROM fifo_fills").fetchone()[0],0)
    def test_duplicate_fill_ignored(self):
        self.fill("b1","buy","1","10","2026-12-01T10:00:00Z")
        self.assertEqual(self.fill("b1","buy","1","10","2026-12-01T10:00:00Z")["status"],"DUPLICATE_IGNORED")
    def test_copytop_usd_tape_never_counts_as_pnl(self):
        s=Session([{"traders":[{"handle":"trader-1","name":"Trader One","realized":5}]},
                   {"cursor":"c1","trades":[{"at":"2026-12-01T11:00:00Z","handle":"trader-1","side":"buy","chain":"solana","token":"mint","symbol":"TOK","usd":100}]}])
        client=CopyTopFIFO(self.f.path,session=s)
        r=client.sync()
        self.assertEqual(r["events_added"],1)
        self.assertEqual(r["events_pending_fill"],1)
        self.assertEqual(client.pending_events()[0]["fill_status"],"AWAITING_VERIFIED_FILL")
        self.assertEqual(len(s.calls),2)
if __name__=="__main__": unittest.main()
