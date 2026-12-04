import os,tempfile,unittest
from unittest.mock import patch
from datetime import datetime,timezone
from independent_radar.smart_wallet_mirror import SmartWalletMirror,copy_size
class MirrorTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.m=SmartWalletMirror(os.path.join(self.tmp.name,"mirror.sqlite3")); self.m.register("wallet-A","Trader A",10000)
 def tearDown(self): self.tmp.cleanup()
 def close(self,tid,outcome,ret): return self.m.record_close("wallet-A",tid,outcome,ret,1000,100,95,2000,1,1)
 def test_hosted_mirror_can_require_turso_storage(self):
  with patch("independent_radar.smart_wallet_mirror.storage_backend",return_value="LOCAL_SQLITE"):
   with self.assertRaisesRegex(RuntimeError,"DURABLE_TURSO_STORAGE_REQUIRED"):
    SmartWalletMirror(os.path.join(self.tmp.name,"mirror.sqlite3"),require_turso=True)
 def test_fire_at_two_losses_and_block_next_copy(self):
  self.assertEqual(self.close("1","LOSS",-1)["wallet_status"],"ACTIVE")
  second=self.close("2","LOSS",-1); self.assertEqual(second["wallet_status"],"FIRED"); self.assertTrue(second["copied"])
  self.assertFalse(self.close("3","WIN",1)["copied"])
 def test_win_resets_streak(self):
  self.close("1","LOSS",-1); self.assertEqual(self.close("2","WIN",1)["loss_streak"],0)
  self.assertEqual(self.close("3","LOSS",-1)["wallet_status"],"ACTIVE")
 def test_proportional_size_and_risk_cap(self):
  s=copy_size(2000,10000,1000,.5,1,100,95); self.assertAlmostEqual(s["copy_notional"],100); self.assertAlmostEqual(s["risk_amount"],5)
  capped=copy_size(9000,10000,1000,2,1,100,95); self.assertTrue(capped["risk_capped"]); self.assertAlmostEqual(capped["copy_notional"],200)
  self.assertLessEqual(capped["risk_amount"],capped["risk_budget"])
 def test_invalid_stop_fails_closed(self):
  with self.assertRaises(ValueError): copy_size(1000,10000,1000,1,1,100,100)
 def test_duplicate_close_is_idempotent(self):
  self.assertEqual(self.close("same","WIN",1)["status"],"RECORDED"); self.assertEqual(self.close("same","WIN",1)["status"],"DUPLICATE_IGNORED")
 def test_dashboard_escapes_wallet_labels(self):
  self.m.register("wallet-X","<script>alert(1)</script>",10000)
  self.m.record_close("wallet-X","x1","WIN",1,1000,100,95,1000,1,1)
  html=self.m.dashboard_html()
  self.assertNotIn("<script>",html)
  self.assertIn("&lt;script&gt;",html)
 def test_weekly_ranker_limits_six(self):
  for i in range(7):
   w="wallet-"+str(i); self.m.register(w,w,10000); self.m.record_close(w,"t","WIN",1,1000,100,95,1000,1,1,datetime(2026,12,2,10,i,tzinfo=timezone.utc).isoformat())
  self.assertEqual([x["rank"] for x in self.m.weekly_rank(datetime(2026,12,2,12,tzinfo=timezone.utc))],[1,2,3,4,5,6])
if __name__=="__main__": unittest.main()
