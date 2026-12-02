import os,tempfile,unittest
from bybit_demo_executor import BybitDemoExecutor,DEMO_BASE_URL
class R:
 def __init__(self,b): self.b=b
 def raise_for_status(self): pass
 def json(self): return self.b
class S:
 def __init__(self): self.gets=[]; self.posts=[]
 def get(self,url,params=None,headers=None,timeout=None):
  self.gets.append(url)
  if url.endswith("instruments-info"): return R({"retCode":0,"result":{"list":[{"symbol":"BTCUSDT","status":"Trading","lotSizeFilter":{"qtyStep":"0.001","minOrderQty":"0.001"},"priceFilter":{"tickSize":"0.1"}}]}})
  return R({"retCode":0,"result":{"list":[{"totalAvailableBalance":"500"}]}})
 def post(self,url,json=None,headers=None,timeout=None): self.posts.append((url,json)); return R({"retCode":0,"result":{"orderId":"demo-order"}})
class T(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.s=S()
  self.e=BybitDemoExecutor(session=self.s,db_path=os.path.join(self.tmp.name,"x.db"),api_key="k",api_secret="s",symbol_map={"ethereum:0xtoken":"BTCUSDT"})
  self.f={"status":"VERIFIED","chain":"ethereum","tx_hash":"0x"+"a"*64,"wallet":"0x"+"1"*40,"token_address":"0xtoken","side":"buy","quantity":"2","execution_price":"100","wallet_status":"ACTIVE"}
 def tearDown(self): self.tmp.cleanup()
 def test_live_url_rejected(self):
  with self.assertRaises(ValueError): BybitDemoExecutor(base_url="https://api.bybit.com",db_path=os.path.join(self.tmp.name,"l.db"))
 def test_unverified_no_request(self):
  self.f["status"]="PENDING"; self.assertEqual(self.e.execute_verified_fill(self.f)["status"],"PENDING_UNVERIFIED_RECEIPT"); self.assertFalse(self.s.gets)
 def test_demo_order_caps_and_tpsl(self):
  r=self.e.execute_verified_fill(self.f); self.assertEqual(r["status"],"SUBMITTED_DEMO"); self.assertTrue(all(x.startswith(DEMO_BASE_URL) for x in self.s.gets)); self.assertEqual(r["stop_loss"],"85.0"); self.assertEqual(r["take_profit"],"145.0"); self.assertLessEqual(float(r["allocation_usdt"]),50)
 def test_duplicate_order_blocked_after_executor_restart(self):
  self.e.execute_verified_fill(self.f)
  restarted=BybitDemoExecutor(session=self.s,db_path=os.path.join(self.tmp.name,"x.db"),api_key="k",api_secret="s",symbol_map={"ethereum:0xtoken":"BTCUSDT"})
  self.assertEqual(restarted.execute_verified_fill(self.f)["status"],"DUPLICATE_IGNORED")
  self.assertEqual(len(self.s.posts),1)
 def test_missing_mapping_skipped(self):
  self.f["token_address"]="0x"+"b"*40; self.assertEqual(self.e.execute_verified_fill(self.f)["status"],"SKIPPED_NOT_LISTED"); self.assertFalse(self.s.gets)
 def test_fired_wallet_blocked(self):
  self.f["wallet_status"]="FIRED"; self.assertEqual(self.e.execute_verified_fill(self.f)["status"],"SKIPPED_TRADER_FIRED"); self.assertFalse(self.s.gets)
 def test_missing_secrets_do_not_claim_order(self):
  e=BybitDemoExecutor(session=self.s,db_path=os.path.join(self.tmp.name,"n.db"),api_key="",api_secret="",symbol_map={"ethereum:0xtoken":"BTCUSDT"}); self.assertEqual(e.execute_verified_fill(self.f)["status"],"SKIPPED_CREDENTIALS_MISSING")
if __name__=="__main__": unittest.main()
