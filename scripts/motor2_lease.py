"""Expiring lease lock for Motor 2 (demo/testnet only).
Acquire writes owner+expiry; release only by owner; stale lease may be
cleared ONLY after caller verifies flat account, zero open orders and
zero unresolved intents (fail-closed otherwise)."""
from __future__ import annotations
import json, os, time, uuid
from pathlib import Path

LEASE_TTL_SECONDS = 900  # 15 min, > worker timeout
STALE_INACTIVE_SECONDS = 300

class LeaseHeld(RuntimeError): pass

class Motor2Lease:
    def __init__(self, path, ttl=LEASE_TTL_SECONDS, now=None):
        self.path=Path(path); self.ttl=ttl; self.now=now or time.time
        self.owner=uuid.uuid4().hex; self.acquired=False
    def _read(self):
        try: return json.loads(self.path.read_text())
        except Exception: return None
    def acquire(self, *, verify_flat):
        """verify_flat() -> dict(open_positions, open_orders, unresolved_intents)
        called only when an expired lease exists; must prove all zero."""
        cur=self._read(); now=self.now()
        if cur and float(cur.get("expires_at",0))>now:
            raise LeaseHeld("MOTOR2_LEASE_ACTIVE")
        if cur:  # expired stale lease: fail-closed recovery
            state=verify_flat()
            if state.get("open_positions") or state.get("open_orders") or state.get("unresolved_intents"):
                raise LeaseHeld("SAFE_HOLD_LOCK_AMBIGUOUS")
            if now-float(cur.get("acquired_at",0)) < STALE_INACTIVE_SECONDS:
                raise LeaseHeld("SAFE_HOLD_LOCK_TOO_FRESH")
        self.path.parent.mkdir(parents=True,exist_ok=True)
        tmp=self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"owner":self.owner,"acquired_at":now,"expires_at":now+self.ttl}))
        os.replace(tmp,self.path); self.acquired=True; return self
    def release(self):
        cur=self._read()
        if self.acquired and cur and cur.get("owner")==self.owner:
            self.path.unlink(missing_ok=True)
        self.acquired=False
    __enter__=lambda s:s
    def __exit__(self,*a): self.release()
