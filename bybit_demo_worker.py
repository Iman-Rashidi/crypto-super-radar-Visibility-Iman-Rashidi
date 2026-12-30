"""Scheduled worker: Copy.top event -> on-chain proof -> Bybit Demo only."""
import json,os,sqlite3
from pathlib import Path
from independent_radar.smart_wallet_mirror import SmartWalletMirror
from independent_radar.copytop_fifo import CopyTopFIFO
from chain_receipt_verifier import ChainReceiptVerifier
from bybit_demo_executor import BybitDemoExecutor
def run_cycle():
 if os.getenv("BYBIT_DEMO_TRADING_ENABLED","false").lower()!="true": return {"status":"DISABLED_BY_DEFAULT"}
 root=Path(os.getenv("INDEPENDENT_RADAR_DATA_DIR","./independent_radar_data")); root.mkdir(parents=True,exist_ok=True)
 mirror=SmartWalletMirror(); fifo=CopyTopFIFO(mirror.path); verifier=ChainReceiptVerifier(); executor=BybitDemoExecutor(db_path=mirror.path)
 try: sync=fifo.sync()
 except Exception as exc: sync={"status":"COPYTOP_SYNC_FAILED","reason":type(exc).__name__}
 with sqlite3.connect(mirror.path) as c:
  c.row_factory=sqlite3.Row
  rows=c.execute("SELECT event_key,handle,event_at,side,chain,token,payload_json FROM copytop_events WHERE fill_status='AWAITING_VERIFIED_FILL' ORDER BY event_at ASC LIMIT 100").fetchall()
 results=[]
 for row in rows:
  try:
   raw=json.loads(row["payload_json"]); tx=raw.get("txHash") or raw.get("tx_hash") or raw.get("transactionHash")
   wallet=str(raw.get("wallet") or raw.get("address") or row["handle"] or "").strip()
   if not tx: results.append({"event_key":row["event_key"],"status":"PENDING_NO_TRANSACTION_HASH"}); continue
   proof=verifier.verify(chain=row["chain"],tx_hash=tx,wallet=wallet,token_address=row["token"],expected_side=row["side"])
   if proof.get("status")!="VERIFIED": results.append({"event_key":row["event_key"],"status":proof.get("status","PENDING")}); continue
   trader=mirror.trader(wallet)
   if not trader:
    mirror.register(wallet,str(raw.get("name") or wallet),float(os.getenv("BYBIT_DEMO_MIRROR_CAPITAL_USDT","1000")))
    trader=mirror.trader(wallet)
   if not trader: results.append({"event_key":row["event_key"],"status":"PENDING_TRADER_NOT_REGISTERED"}); continue
   if trader.get("status")!="ACTIVE": results.append({"event_key":row["event_key"],"status":"SKIPPED_TRADER_FIRED"}); continue
   fifo_result=fifo.record_verified_fill(wallet,proof["tx_hash"],"net:"+proof["token_address"],proof["chain"],proof["token_address"],proof["side"],proof["quantity"],proof["execution_price"],proof["executed_at"],0)
   order_fill=dict(proof); order_fill["wallet_status"]="ACTIVE"
   order=executor.execute_verified_fill(order_fill)
   with sqlite3.connect(mirror.path) as c: c.execute("UPDATE copytop_events SET fill_status=? WHERE event_key=?",("VERIFIED_"+str(order.get("status")),row["event_key"]))
   results.append({"event_key":row["event_key"],"receipt":"VERIFIED","fifo":fifo_result.get("status"),"order":order.get("status")})
  except Exception as exc: results.append({"event_key":row["event_key"],"status":"PENDING_WORKER_ERROR","reason":type(exc).__name__})
 with sqlite3.connect(mirror.path) as c: c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
 return {"status":"CYCLE_COMPLETE","sync":sync,"pending_scanned":len(rows),"events":results}
if __name__=="__main__":
    try:
        print(json.dumps(run_cycle(),ensure_ascii=False,default=str))
    except Exception as exc:
        # Never let the Copy.top leg kill the demo cycle silently: report
        # it and still run the multi-agent demo leg below.
        print(json.dumps({"status":"CYCLE_FAILED","reason":type(exc).__name__,"detail":str(exc)[:200]}))
    # Copy-trading learner (Bybit Demo only): learn multiplier from demo
    # closed PnL and place one tiny guarded demo order if no position open.
    try:
        import bybit_demo_copytrade
        bybit_demo_copytrade.REPORT_PATH = __import__("pathlib").Path(
            __import__("os").getenv("INDEPENDENT_RADAR_DATA_DIR", "./independent_radar_data")
        ) / "bybit-demo-copytrade-last.json"
        result = bybit_demo_copytrade.main()
        print("COPY_TRADE_DEMO_RESULT", result)
        raise SystemExit(result)
    except Exception as exc:
        print("COPY_TRADE_DEMO_ERROR", type(exc).__name__, str(exc)[:200])
