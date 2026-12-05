"""Durable journal schema and conservative lease recovery."""
from __future__ import annotations
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

LOCK_KEYS = ("stage2_copy_test_lock", "stage2_copy_cycle_lock")

def sanitize_error_text(value, limit=500):
    """Bound diagnostic text and redact common credential-bearing fields."""
    text = str(value or "").replace("\r", " ").replace("\n", " ")
    text = re.sub(r"(?i)(access_token|client_secret|password|authorization)\s*[:=]\s*[^,;\s]+",
                  r"\1=[REDACTED]", text)
    text = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [REDACTED]", text)
    return text[:max(0, int(limit))]

def ensure_journal_tables(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS hl_deribit_execution_intents(
        intent_id TEXT PRIMARY KEY, status TEXT NOT NULL, plan_json TEXT NOT NULL,
        proposed_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        error_code TEXT NOT NULL DEFAULT '', error_detail TEXT NOT NULL DEFAULT '')""")
    intent_columns = {row["name"] for row in conn.execute(
        "PRAGMA table_info(hl_deribit_execution_intents)").fetchall()}
    if "error_detail" not in intent_columns:
        conn.execute("ALTER TABLE hl_deribit_execution_intents ADD COLUMN error_detail TEXT NOT NULL DEFAULT ''")
    conn.execute("""CREATE TABLE IF NOT EXISTS hl_deribit_execution_orders(
        intent_id TEXT NOT NULL, instrument_name TEXT NOT NULL, client_label TEXT NOT NULL,
        order_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, before_size TEXT NOT NULL,
        target_size TEXT NOT NULL, side TEXT NOT NULL, amount TEXT NOT NULL,
        reduce_only INTEGER NOT NULL, filled_amount TEXT NOT NULL DEFAULT '0',
        updated_at TEXT NOT NULL, PRIMARY KEY(intent_id,instrument_name))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS hl_deribit_lock_leases(
        lock_key TEXT PRIMARY KEY, owner_id TEXT NOT NULL, created_at_utc TEXT NOT NULL,
        expires_at_utc TEXT NOT NULL, updated_at_utc TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS hl_deribit_lock_events(
        event_id INTEGER PRIMARY KEY AUTOINCREMENT, lock_key TEXT NOT NULL,
        owner_id TEXT NOT NULL DEFAULT '', event TEXT NOT NULL,
        details_json TEXT NOT NULL DEFAULT '{}', created_at_utc TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_deribit_lock_events_created ON hl_deribit_lock_events(created_at_utc)")

def acquire_lock(conn, lock_key, owner_id, ttl_seconds=600, now=None):
    if lock_key not in LOCK_KEYS:
        raise ValueError("UNKNOWN_COPY_LOCK")
    now = now or datetime.now(timezone.utc)
    stamp, expiry = now.isoformat(), (now + timedelta(seconds=int(ttl_seconds))).isoformat()
    row = conn.execute("SELECT value FROM hl_mirror_meta WHERE key=?", (lock_key,)).fetchone()
    if row and row["value"]:
        raise RuntimeError("COPY_LOCK_ALREADY_HELD")
    conn.execute("""INSERT INTO hl_mirror_meta(key,value) VALUES(?,?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (lock_key, owner_id))
    conn.execute("""INSERT INTO hl_deribit_lock_leases VALUES(?,?,?,?,?)
        ON CONFLICT(lock_key) DO UPDATE SET owner_id=excluded.owner_id,
        created_at_utc=excluded.created_at_utc, expires_at_utc=excluded.expires_at_utc,
        updated_at_utc=excluded.updated_at_utc""", (lock_key, owner_id, stamp, expiry, stamp))

def release_lock(conn, lock_key, owner_id):
    conn.execute("DELETE FROM hl_mirror_meta WHERE key=? AND value=?", (lock_key, owner_id))
    conn.execute("DELETE FROM hl_deribit_lock_leases WHERE lock_key=? AND owner_id=?", (lock_key, owner_id))


WORKER_ACTIVITY_SOURCES = (
    ("hl_copy_test_runs", "updated_at"),
    ("hl_mirror_leaders", "updated_at"),
    ("hl_source_positions", "updated_at"),
    ("hl_deribit_positions", "updated_at"),
    ("hl_mirror_events", "created_at"),
    ("hl_deribit_leader_allocations", "updated_at"),
    ("hl_deribit_execution_intents", "updated_at"),
    ("hl_deribit_execution_orders", "updated_at"),
    ("hl_deribit_fills", "traded_at"),
    ("hl_mirror_fills", "fill_at"),
)

def worker_activity_snapshot(conn, *, now=None, stale_after_minutes=15):
    """Infer worker inactivity from durable mirror/journal writes, not HF app uptime."""
    now = now or datetime.now(timezone.utc)
    tables = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    observations = []
    for table, column in WORKER_ACTIVITY_SOURCES:
        if table not in tables:
            continue
        columns = {r["name"] for r in conn.execute(
            f"PRAGMA table_info({table})").fetchall()}
        if column not in columns:
            continue
        row = conn.execute(f"SELECT MAX({column}) AS stamp FROM {table}").fetchone()
        raw = row["stamp"] if row else None
        if not raw:
            continue
        try:
            stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            stamp = stamp.astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue
        observations.append((stamp, table, column))
    if not observations:
        return {"inactive": False, "last_activity_at": None, "age_seconds": None,
                "stale_after_seconds": int(stale_after_minutes * 60), "sources": [],
                "reason": "NO_VALID_WORKER_ACTIVITY_TIMESTAMP"}
    # The worker heartbeat is the primary liveness signal; table activity remains
    # a secondary witness so an idle but healthy worker is not mistaken for dead.
    if "hl_mirror_meta" in tables:
        meta_columns = {r["name"] for r in conn.execute("PRAGMA table_info(hl_mirror_meta)").fetchall()}
        if {"key", "value"} <= meta_columns:
            heartbeat = conn.execute(
                "SELECT value FROM hl_mirror_meta WHERE key='copy_worker_heartbeat_at'"
            ).fetchone()
            if heartbeat and heartbeat["value"]:
                try:
                    stamp = datetime.fromisoformat(str(heartbeat["value"]).replace("Z", "+00:00"))
                    if stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=timezone.utc)
                    observations.append((stamp.astimezone(timezone.utc), "hl_mirror_meta", "copy_worker_heartbeat_at"))
                except (TypeError, ValueError):
                    pass
    latest = max(item[0] for item in observations)
    age = max(0, int((now - latest).total_seconds()))
    stale_seconds = int(stale_after_minutes * 60)
    sources = [f"{table}.{column}" for stamp, table, column in observations if stamp == latest]
    inactive = age > stale_seconds
    return {"inactive": inactive, "last_activity_at": latest.isoformat(),
            "age_seconds": age, "stale_after_seconds": stale_seconds,
            "sources": sources,
            "reason": "WORKER_ACTIVITY_STALE" if inactive else "WORKER_ACTIVITY_RECENT"}

def recover_stale_locks(conn, *, account_flat, worker_inactive, allow_legacy=False, now=None):
    now = now or datetime.now(timezone.utc)
    if not account_flat or not worker_inactive:
        return {"status":"SAFE_HOLD","cleared":[],"reason":"ACCOUNT_OR_WORKER_NOT_VERIFIED_SAFE"}
    # Capture the legacy RUNNING-record age witness before mutating any run rows.
    # Otherwise clearing the test lock changes RUNNING -> EXPIRED_RECOVERED and
    # accidentally removes the evidence needed to recover the cycle lock.
    tables = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    legacy_witness_expired = False
    if allow_legacy and "hl_copy_test_runs" in tables:
        # created_at is immutable; updated_at may be rewritten when another
        # stale lock is recovered earlier in this same or a prior pass.
        witness = conn.execute("SELECT MAX(created_at) AS stamp FROM hl_copy_test_runs").fetchone()
        try:
            legacy_witness_expired = bool(witness and witness["stamp"] and
                datetime.fromisoformat(witness["stamp"]) <= now - timedelta(minutes=15))
        except (TypeError, ValueError):
            legacy_witness_expired = False

    cleared = []
    for key in LOCK_KEYS:
        row = conn.execute("SELECT value FROM hl_mirror_meta WHERE key=?", (key,)).fetchone()
        if not row or not row["value"]:
            continue
        lease = conn.execute("SELECT * FROM hl_deribit_lock_leases WHERE lock_key=?", (key,)).fetchone()
        legacy = lease is None
        owner = str(row["value"])
        expired = False
        if lease:
            owner = lease["owner_id"]
            try:
                expired = datetime.fromisoformat(lease["expires_at_utc"]) <= now
            except (TypeError, ValueError):
                expired = False
        elif allow_legacy:
            # Reuse the pre-mutation witness for every legacy lock in this recovery pass.
            expired = legacy_witness_expired
        if not expired:
            continue
        conn.execute("DELETE FROM hl_mirror_meta WHERE key=? AND value=?", (key, row["value"]))
        conn.execute("DELETE FROM hl_deribit_lock_leases WHERE lock_key=?", (key,))
        if key == "stage2_copy_test_lock" and "hl_copy_test_runs" in {
                r["name"] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}:
            conn.execute("UPDATE hl_copy_test_runs SET status='EXPIRED_RECOVERED',updated_at=? "
                         "WHERE status='RUNNING' AND updated_at<=?",
                         (now.isoformat(), (now - timedelta(minutes=15)).isoformat()))
        conn.execute("""INSERT INTO hl_deribit_lock_events(lock_key,owner_id,event,details_json,created_at_utc)
            VALUES(?,?,?,?,?)""", (key, owner, "STALE_LOCK_CLEARED",
            json.dumps({"legacy_without_timestamp":legacy,"account_flat":True,"worker_inactive":True}),
            now.isoformat()))
        cleared.append(key)
    held = []
    for key in LOCK_KEYS:
        meta_row = conn.execute("SELECT value FROM hl_mirror_meta WHERE key=?", (key,)).fetchone()
        if not meta_row or not meta_row["value"]:
            continue
        lease = conn.execute("SELECT owner_id,created_at_utc,expires_at_utc,updated_at_utc "
                             "FROM hl_deribit_lock_leases WHERE lock_key=?", (key,)).fetchone()
        held.append({
            "lock_key": key,
            "owner_id": str(lease["owner_id"]) if lease else str(meta_row["value"]),
            "lease_present": bool(lease),
            "created_at_utc": lease["created_at_utc"] if lease else None,
            "expires_at_utc": lease["expires_at_utc"] if lease else None,
            "updated_at_utc": lease["updated_at_utc"] if lease else None,
            "lease_expired": bool(lease and datetime.fromisoformat(lease["expires_at_utc"]) <= now),
        })
    return {"status":"SAFE_HOLD" if held else "SAFE","cleared":cleared,"held":held}


def reconcile_known_pre_submit_intent_and_release_test_lock(
    conn, *, intent_id, expected_error_code, expected_owner_id,
    account_flat, history_complete, history_empty, now=None
):
    """Terminalize one known pre-RPC failure and release only its expired one-shot lock.

    This narrow recovery does not require the whole HF worker to be paused: it
    requires complete empty exchange history, a flat account, the exact intent
    and lock owner, an expired lease, and no active cycle lease.
    """
    now = now or datetime.now(timezone.utc)
    if not account_flat or not history_complete or not history_empty:
        return {"status": "SAFE_HOLD", "reason": "EXCHANGE_STATE_NOT_PROVEN_EMPTY"}
    cycle = conn.execute(
        "SELECT value FROM hl_mirror_meta WHERE key='stage2_copy_cycle_lock'"
    ).fetchone()
    if cycle and cycle["value"]:
        return {"status": "SAFE_HOLD", "reason": "ACTIVE_COPY_CYCLE_LOCK"}

    intent = conn.execute(
        "SELECT status,error_code FROM hl_deribit_execution_intents WHERE intent_id=?",
        (intent_id,),
    ).fetchone()
    if not intent or intent["status"] != "SAFE_HOLD" or intent["error_code"] != expected_error_code:
        return {"status": "SAFE_HOLD", "reason": "TARGET_INTENT_NOT_IN_EXPECTED_STATE"}

    rows = conn.execute(
        "SELECT order_id,status,filled_amount FROM hl_deribit_execution_orders WHERE intent_id=?",
        (intent_id,),
    ).fetchall()
    if len(rows) != 1:
        return {"status": "SAFE_HOLD", "reason": "TARGET_ORDER_ROW_COUNT_UNEXPECTED"}
    order = rows[0]
    if order["order_id"] or order["status"] != "SUBMITTING" or Decimal(str(order["filled_amount"] or "0")) != 0:
        return {"status": "SAFE_HOLD", "reason": "TARGET_ORDER_ROW_NOT_PROVABLY_UNSUBMITTED"}

    meta = conn.execute(
        "SELECT value FROM hl_mirror_meta WHERE key='stage2_copy_test_lock'"
    ).fetchone()
    lease = conn.execute(
        "SELECT owner_id,expires_at_utc FROM hl_deribit_lock_leases WHERE lock_key='stage2_copy_test_lock'"
    ).fetchone()
    if not meta or meta["value"] != expected_owner_id or not lease or lease["owner_id"] != expected_owner_id:
        return {"status": "SAFE_HOLD", "reason": "EXPECTED_TEST_LOCK_NOT_FOUND"}
    try:
        expiry = datetime.fromisoformat(lease["expires_at_utc"].replace("Z", "+00:00"))
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return {"status": "SAFE_HOLD", "reason": "TEST_LOCK_EXPIRY_INVALID"}
    if expiry > now:
        return {"status": "SAFE_HOLD", "reason": "TEST_LOCK_NOT_EXPIRED"}

    stamp = now.isoformat()
    conn.execute(
        "UPDATE hl_deribit_execution_orders SET status='FAILED_NO_EXCHANGE_ORDER',updated_at=? "
        "WHERE intent_id=? AND order_id='' AND status='SUBMITTING' AND CAST(filled_amount AS REAL)=0",
        (stamp, intent_id),
    )
    conn.execute(
        "UPDATE hl_deribit_execution_intents SET status='FAILED_NO_EXCHANGE_ORDER',"
        "error_code='DERIBIT_HISTORY_CONFIRMED_NO_ORDER',"
        "error_detail='Complete Deribit Testnet history confirmed no exchange order',updated_at=? "
        "WHERE intent_id=? AND status='SAFE_HOLD' AND error_code=?",
        (stamp, intent_id, expected_error_code),
    )
    conn.execute(
        "DELETE FROM hl_mirror_meta WHERE key='stage2_copy_test_lock' AND value=?",
        (expected_owner_id,),
    )
    conn.execute(
        "DELETE FROM hl_deribit_lock_leases WHERE lock_key='stage2_copy_test_lock' AND owner_id=?",
        (expected_owner_id,),
    )
    conn.execute(
        """INSERT INTO hl_deribit_lock_events(lock_key,owner_id,event,details_json,created_at_utc)
           VALUES(?,?,?,?,?)""",
        ("stage2_copy_test_lock", expected_owner_id, "EXPIRED_PRE_SUBMIT_LOCK_RECONCILED",
         json.dumps({"intent_id": intent_id, "account_flat": True,
                     "history_complete": True, "history_empty": True,
                     "lease_expired": True, "cycle_lock_absent": True}),
         stamp),
    )
    return {"status": "SAFE", "reason": "EXPIRED_PRE_SUBMIT_INTENT_RECONCILED",
            "intent_id": intent_id, "cleared": ["stage2_copy_test_lock"]}


TERMINAL_EXECUTION_INTENT_STATUSES = (
    "COMPLETE",
    "COMPLETE_RECOVERED",
    "FAILED_NO_EXCHANGE_ORDER",
    "SKIPPED_BELOW_MIN",
    "UNSUPPORTED_AMOUNT_STEP",
)

def has_unresolved_execution_intents(conn):
    """Return whether any execution intent is not in a verified terminal state."""
    placeholders = ",".join("?" for _ in TERMINAL_EXECUTION_INTENT_STATUSES)
    row = conn.execute(
        f"SELECT 1 FROM hl_deribit_execution_intents "
        f"WHERE status NOT IN ({placeholders}) LIMIT 1",
        TERMINAL_EXECUTION_INTENT_STATUSES,
    ).fetchone()
    return row is not None
