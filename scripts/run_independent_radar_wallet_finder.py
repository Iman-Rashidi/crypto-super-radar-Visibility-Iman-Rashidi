"""Read-only Solana holder/wallet evidence scan for Independent Radar.

Scans only the three explicitly configured public token mints. It never signs,
submits transactions, accesses private keys, or sends Telegram messages.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
import sys

# Make the repository package importable when this file is executed by path.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests
from independent_radar.market_intelligence import MarketIntelligence, SOLANA_RPC

TARGETS = [
    {
        "symbol": "DER",
        "chain_id": "solana",
        "token_address": "EhjFw3uP8jiB3iG8v8gdPDPDbRqp8HFPP38qsn1opump",
    },
    {
        "symbol": "UPCEMBER",
        "chain_id": "solana",
        "token_address": "6Sfv6ZyaZfp5MnaGVUjbB32s1rC7uVX8KdbsGehApump",
    },
    {
        "symbol": "SHT",
        "name": "ShitCoin",
        "chain_id": "solana",
        "token_address": "DcNQ31ZUJn1MQZAqMPbB6BKiUAjFTSJ5eGmYHP9Dpump",
    },
]

def main() -> int:
    try:
        probe = requests.post(
            SOLANA_RPC,
            json={"jsonrpc": "2.0", "id": 1, "method": "getHealth", "params": []},
            timeout=12,
        )
        print(json.dumps({
            "rpc_preflight_http_status": probe.status_code,
            "rpc_preflight_body": probe.text[:240],
            "rpc_endpoint": SOLANA_RPC,
        }, ensure_ascii=False), flush=True)
    except Exception as exc:
        print(json.dumps({
            "rpc_preflight_error": type(exc).__name__,
            "rpc_preflight_detail": str(exc)[:240],
            "rpc_endpoint": SOLANA_RPC,
        }, ensure_ascii=False), flush=True)

    intelligence = MarketIntelligence()
    results = []
    for index, target in enumerate(TARGETS):
        started = datetime.now(timezone.utc).isoformat()
        try:
            diagnostics = {}
            for method, params in (
                ("getTokenSupply", [target["token_address"], {"commitment": "confirmed"}]),
                ("getTokenLargestAccounts", [target["token_address"], {"commitment": "confirmed"}]),
            ):
                probe = requests.post(
                    SOLANA_RPC,
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                    timeout=15,
                )
                diagnostics[method] = {
                    "http_status": probe.status_code,
                    "body": probe.text[:360],
                }
                probe.raise_for_status()
            print(json.dumps({"symbol": target["symbol"], "rpc_methods": diagnostics}, ensure_ascii=False), flush=True)
            holders = intelligence._solana_holders(target["token_address"])
            audit = holders.get("wallet_sampling_audit") or {}
            results.append({
                **target,
                "started_at": started,
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "status": holders.get("status", "UNKNOWN"),
                "holders": holders,
                "wallets_found": len(holders.get("wallet_activity") or []),
                "transactions_examined": audit.get("transactions_examined"),
                "transactions_unavailable": audit.get("transactions_unavailable"),
                "account_info_failures": audit.get("account_info_failures"),
                "signature_fetch_failures": audit.get("signature_fetch_failures"),
                "transaction_fetch_failures": audit.get("transaction_fetch_failures"),
            })
        except Exception as exc:
            results.append({
                **target,
                "started_at": started,
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "status": "FAILED",
                "error_type": type(exc).__name__,
                "error": str(exc)[:300],
            })
        print(json.dumps({
            "symbol": target["symbol"],
            "status": results[-1]["status"],
            "wallets_found": results[-1].get("wallets_found", 0),
            "transactions_examined": results[-1].get("transactions_examined"),
            "audit": results[-1].get("holders", {}).get("wallet_sampling_audit", {}),
            "error_type": results[-1].get("error_type"),
            "error": results[-1].get("error"),
            "holders_reason": results[-1].get("holders", {}).get("reason"),
        }, ensure_ascii=False), flush=True)
        if index < len(TARGETS) - 1:
            time.sleep(2)

    output = {
        "report_type": "INDEPENDENT_RADAR_READ_ONLY_WALLET_FINDER",
        "snapshot_at": datetime.now(timezone.utc).isoformat(),
        "chain": "solana",
        "execution_mode": "READ_ONLY_NO_SIGNING_NO_ORDERS_NO_TELEGRAM",
        "rpc_endpoint_class": "PUBLIC_OR_CONFIGURED_SOLANA_RPC",
        "targets": results,
        "summary": {
            "targets_total": len(results),
            "targets_with_partial_or_available_data": sum(
                item.get("status") in ("PARTIAL", "AVAILABLE") for item in results
            ),
            "targets_failed_or_unavailable": sum(
                item.get("status") not in ("PARTIAL", "AVAILABLE") for item in results
            ),
            "wallet_owners_sampled": sum(item.get("wallets_found", 0) for item in results),
            "transactions_examined": sum(item.get("transactions_examined") or 0 for item in results),
        },
        "limitations": [
            "Only the top 10 token accounts per mint are sampled.",
            "At most 3 recent signatures per sampled token account are examined.",
            "An owner address is not proof of a human identity or beneficial ownership.",
            "Token balance changes and DEX instruction matches are not verified whale trades.",
            "BUY_CANDIDATE_UNVERIFIED and SELL_CANDIDATE_UNVERIFIED remain unverified.",
            "This scan does not inspect private keys, sign transactions, move funds, or send Telegram messages.",
        ],
    }
    output_path = Path(os.getenv("WALLET_FINDER_OUTPUT", "wallet-finder-report.json"))
    output_path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(output["summary"], ensure_ascii=False), flush=True)
    return 0 if output["summary"]["targets_with_partial_or_available_data"] else 2

if __name__ == "__main__":
    raise SystemExit(main())
