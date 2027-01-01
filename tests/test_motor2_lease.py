import sys, time
sys.path.insert(0,"scripts")
from motor2_lease import Motor2Lease, LeaseHeld
import pytest
FLAT=lambda:{"open_positions":0,"open_orders":0,"unresolved_intents":0}
def test_acquire_release(tmp_path):
    l=Motor2Lease(tmp_path/"l.json"); l.acquire(verify_flat=FLAT); l.release()
    assert not (tmp_path/"l.json").exists()
def test_active_lease_blocks(tmp_path):
    Motor2Lease(tmp_path/"l.json").acquire(verify_flat=FLAT)
    with pytest.raises(LeaseHeld): Motor2Lease(tmp_path/"l.json").acquire(verify_flat=FLAT)
def test_expired_cleared_only_when_flat(tmp_path):
    t=[1000.0]; Motor2Lease(tmp_path/"l.json",ttl=10,now=lambda:t[0]).acquire(verify_flat=FLAT)
    t[0]+=1000
    with pytest.raises(LeaseHeld):
        Motor2Lease(tmp_path/"l.json",now=lambda:t[0]).acquire(verify_flat=lambda:{"open_positions":0,"open_orders":1,"unresolved_intents":0})
    Motor2Lease(tmp_path/"l.json",now=lambda:t[0]).acquire(verify_flat=FLAT)
