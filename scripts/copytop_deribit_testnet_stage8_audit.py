"""Independent read-only audit of the latest Testnet dry-run Turso journal."""
import json
from decimal import Decimal

from crypto_super_radar.database import connect_database, storage_backend

TERMINAL = (
    "COMPLETE", "COMPLETE_RECOVERED", "FAILED_NO_EXCHANGE_ORDER",
    "SKIPPED_BELOW_MIN", "UNSUPPORTED_AMOUNT_STEP",
)
ALLOWED_SETTLEMENTS = {"BTC", "ETH", "USDC", "USDT"}


def main():
    if storage_backend() != "TURSO_CLOUD_SQLITE":
        raise RuntimeError("DURABLE_TURSO_STORAGE_REQUIRED")
    conn = connect_database("stage8-readonly-audit.sqlite3")
    try:
        tables = {row["name"] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        required = {
            "hl_deribit_dry_run_runs", "hl_deribit_dry_run_orders",
            "hl_mirror_meta", "hl_deribit_execution_intents",
        }
        if not required.issubset(tables):
            raise RuntimeError("STAGE8_REQUIRED_TURSO_TABLE_MISSING")

        run = conn.execute(
            "SELECT * FROM hl_deribit_dry_run_runs ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        if not run or run["status"] != "DRY_RUN_COMPLETE":
            raise RuntimeError("STAGE8_LATEST_DRY_RUN_NOT_COMPLETE")
        if int(run["orders_submitted"]) != 0 or int(run["proposed_orders"]) < 1:
            raise RuntimeError("STAGE8_DRY_RUN_COUNTS_INVALID")

        rows = [dict(row) for row in conn.execute(
            "SELECT instrument_name,side,normalized_amount,usd_value,"
            "settlement_currency,mark_price,source_wallets_json "
            "FROM hl_deribit_dry_run_orders WHERE run_id=? ORDER BY instrument_name",
            (run["run_id"],),
        ).fetchall()]
        if len(rows) != int(run["proposed_orders"]):
            raise RuntimeError("STAGE8_DRY_RUN_JOURNAL_COUNT_MISMATCH")

        for row in rows:
            amount = Decimal(str(row["normalized_amount"]))
            usd = Decimal(str(row["usd_value"]))
            mark = Decimal(str(row["mark_price"]))
            if (not row["instrument_name"] or row["side"] not in {"buy", "sell"}
                    or amount <= 0 or usd <= 0 or usd > Decimal("50")
                    or mark <= 0 or row["settlement_currency"] not in ALLOWED_SETTLEMENTS):
                raise RuntimeError("STAGE8_DRY_RUN_ROW_INVALID")
            wallets = json.loads(row["source_wallets_json"])
            if not isinstance(wallets, list) or not wallets:
                raise RuntimeError("STAGE8_DRY_RUN_SOURCE_WALLET_MISSING")

        locks = [dict(row) for row in conn.execute(
            "SELECT key,value FROM hl_mirror_meta WHERE key IN "
            "('stage2_copy_test_lock','stage2_copy_cycle_lock') AND value<>''"
        ).fetchall()]
        if locks:
            raise RuntimeError("STAGE8_COPY_LOCK_REMAINS")

        placeholders = ",".join("?" for _ in TERMINAL)
        unresolved = conn.execute(
            f"SELECT COUNT(*) AS n FROM hl_deribit_execution_intents "
            f"WHERE status NOT IN ({placeholders})", TERMINAL
        ).fetchone()["n"]
        if int(unresolved):
            raise RuntimeError("STAGE8_UNRESOLVED_EXECUTION_INTENT")

        print("COPYTOP_DERIBIT_STAGE8_AUDIT=" + json.dumps({
            "status": "SAFE",
            "run_id": run["run_id"],
            "dry_run_status": run["status"],
            "leaders_seen": int(run["leaders_seen"]),
            "eligible_leaders": int(run["eligible_leaders"]),
            "source_legs": int(run["source_legs"]),
            "proposed_orders": int(run["proposed_orders"]),
            "orders_submitted": int(run["orders_submitted"]),
            "journal_rows": rows,
            "locks": locks,
            "unresolved_intents": int(unresolved),
            "storage_backend": storage_backend(),
        }, sort_keys=True), flush=True)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
