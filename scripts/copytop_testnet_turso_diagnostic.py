"""Read-only diagnostic of the one-shot CopyTop Testnet run and Turso journal."""
import json
import os
from crypto_super_radar.database import connect_database, storage_backend

RUN_KEY = "copytop-deribit-testnet-one-shot-20261204-issue115"

def main():
    backend = storage_backend()
    if backend != "TURSO_CLOUD_SQLITE":
        raise RuntimeError("TURSO_STORAGE_REQUIRED")
    conn = connect_database("copytop-diagnostic.sqlite3")
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        def rows(query, params=()):
            return [dict(r) for r in conn.execute(query, params).fetchall()]
        meta = {}
        if "hl_mirror_meta" in tables:
            for key in ("stage2_copy_test_lock","stage2_copy_cycle_lock","stage2_basket_armed","active_wallet"):
                row = conn.execute("SELECT value FROM hl_mirror_meta WHERE key=?", (key,)).fetchone()
                meta[key] = row["value"] if row else None
        run = None
        run_created = None
        if "hl_copy_test_runs" in tables:
            row = conn.execute("SELECT * FROM hl_copy_test_runs WHERE run_key=?", (RUN_KEY,)).fetchone()
            run = dict(row) if row else None
            run_created = row["created_at"] if row else None
        intents, orders, allocations, positions = [], [], [], []
        if run_created and "hl_deribit_execution_intents" in tables:
            intents = rows("SELECT intent_id,status,error_code,created_at,updated_at FROM hl_deribit_execution_intents WHERE created_at>=? ORDER BY created_at", (run_created,))
            if "hl_deribit_execution_orders" in tables:
                orders = rows("""SELECT instrument_name,order_id,status,amount,reduce_only,filled_amount,updated_at
                    FROM hl_deribit_execution_orders WHERE intent_id IN
                    (SELECT intent_id FROM hl_deribit_execution_intents WHERE created_at>=?)
                    ORDER BY updated_at""", (run_created,))
        if "hl_deribit_leader_allocations" in tables:
            allocations = rows("SELECT wallet,coin,instrument_name,side,target_amount FROM hl_deribit_leader_allocations")
        if "hl_deribit_positions" in tables:
            positions = rows("SELECT wallet,coin,instrument_name,side,target_amount FROM hl_deribit_positions")
        result = {
            "status":"READ_ONLY_TURSO_DIAGNOSTIC",
            "storage_backend":backend,
            "run_key":RUN_KEY,
            "run":run,
            "mirror_meta":meta,
            "intents":intents,
            "orders":orders,
            "allocations":allocations,
            "ledger_positions":positions,
            "tables_present":sorted(tables),
        }
        print(json.dumps(result,ensure_ascii=False,sort_keys=True))
    finally:
        conn.close()

if __name__ == "__main__":
    main()
