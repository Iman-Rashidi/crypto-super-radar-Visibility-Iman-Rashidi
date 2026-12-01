"""Automatic, read-only Solana whale-wallet discovery for Independent Radar.

Full holder discovery is attempted with getProgramAccounts for the mint's token
program. If the RPC provider blocks that indexed method, the scan falls back to
the 20 largest token accounts and explicitly labels the result partial.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests
from independent_radar.market_intelligence import MarketIntelligence
from independent_radar.whale_behavior import (
    analyze_wallet_flows, build_decision, build_persian_report,
    compare_snapshots, fetch_related_news, fetch_sol_price_usd,
    fetch_token_market, fetch_market_benchmarks,
)

TARGETS = [
    {"symbol": "DER", "chain_id": "solana", "token_address": "EhjFw3uP8jiB3iG8v8gdPDPDbRqp8HFPP38qsn1opump"},
    {"symbol": "UPCEMBER", "chain_id": "solana", "token_address": "6Sfv6ZyaZfp5MnaGVUjbB32s1rC7uVX8KdbsGehApump"},
    {"symbol": "SHT", "name": "ShitCoin", "chain_id": "solana", "token_address": "DcNQ31ZUJn1MQZAqMPbB6BKiUAjFTSJ5eGmYHP9Dpump"},
]

TOKEN_PROGRAMS = {
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA": "SPL_TOKEN",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb": "TOKEN_2022",
}
BURN_ADDRESSES = {"1nc1nerator11111111111111111111111111111111"}
WHALE_MIN_SUPPLY_SHARE_PCT = float(os.getenv("WALLET_FINDER_WHALE_MIN_SHARE_PCT", "0.50"))
MAX_ACTIVITY_TOKEN_ACCOUNTS = 40
MAX_SIGNATURES_PER_TOKEN_ACCOUNT = 3  # bounded recent-history sample per whale ATA
RPC_TIMEOUT_SECONDS = 10


def rpc_endpoints():
    configured = os.getenv("INDEPENDENT_RADAR_SOLANA_RPC", "").strip()
    candidates = [
        configured,
        "https://api.mainnet-beta.solana.com",
        "https://solana-rpc.publicnode.com",
    ]
    return list(dict.fromkeys(item for item in candidates if item))


def rpc_call(method, params):
    errors = []
    for endpoint in rpc_endpoints():
        for attempt in range(2):
            try:
                response = requests.post(
                    endpoint,
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                    timeout=RPC_TIMEOUT_SECONDS,
                )
                if response.status_code == 429 and attempt == 0:
                    time.sleep(2)
                    continue
                response.raise_for_status()
                payload = response.json()
                if payload.get("error"):
                    raise RuntimeError("JSON_RPC_ERROR:" + str(payload["error"])[:180])
                return payload.get("result"), endpoint
            except Exception as exc:
                errors.append({"endpoint": endpoint, "attempt": attempt + 1,
                               "error_type": type(exc).__name__, "error": str(exc)[:180]})
                break
    raise RuntimeError("ALL_SOLANA_RPC_ENDPOINTS_FAILED:" + json.dumps(errors, ensure_ascii=False)[:900])


def token_amount(info):
    amount = info.get("tokenAmount") or {}
    for key in ("uiAmount", "uiAmountString"):
        try:
            value = float(amount.get(key))
            if value >= 0:
                return value
        except (TypeError, ValueError):
            pass
    try:
        raw = float(amount["amount"])
        decimals = int(amount["decimals"])
        return raw / (10 ** decimals)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def aggregate_holder_accounts(accounts, supply):
    """Aggregate every discovered token account by its authority/owner wallet."""
    owners = {}
    valid_accounts = []
    for account in accounts:
        owner = account.get("owner")
        address = account.get("address")
        balance = account.get("uiAmount")
        if not owner or not address or balance is None:
            continue
        try:
            balance = float(balance)
        except (TypeError, ValueError):
            continue
        if balance <= 0:
            continue
        row = owners.setdefault(owner, {
            "wallet": owner,
            "token_balance": 0.0,
            "token_accounts": [],
            "token_accounts_count": 0,
            "classification": "WHALE_CANDIDATE_UNVERIFIED",
        })
        row["token_balance"] += balance
        row["token_accounts"].append(address)
        row["token_accounts_count"] += 1
        valid_accounts.append(account)

    try:
        supply_value = float(supply)
    except (TypeError, ValueError):
        supply_value = 0.0

    result = []
    for row in owners.values():
        share = (row["token_balance"] / supply_value * 100.0) if supply_value > 0 else None
        row["supply_share_pct"] = share
        if row["wallet"] in BURN_ADDRESSES:
            row["classification"] = "BURN_ADDRESS_NOT_WHALE"
        elif share is None:
            row["classification"] = "LARGE_HOLDER_UNRANKED_SUPPLY_UNKNOWN"
        elif share >= WHALE_MIN_SUPPLY_SHARE_PCT:
            row["classification"] = "WHALE_CANDIDATE_UNVERIFIED"
        else:
            row["classification"] = "HOLDER_BELOW_WHALE_THRESHOLD"
        result.append(row)
    result.sort(key=lambda item: item["token_balance"], reverse=True)
    valid_accounts.sort(key=lambda item: item.get("uiAmount", 0) or 0, reverse=True)
    return result, valid_accounts


def discover_token_accounts(mint):
    mint_info, mint_rpc = rpc_call(
        "getAccountInfo", [mint, {"encoding": "jsonParsed", "commitment": "confirmed"}]
    )
    mint_account = (mint_info or {}).get("value") or {}
    mint_parsed = (((mint_account.get("data") or {}).get("parsed") or {}).get("info") or {})
    token_program = mint_account.get("owner")
    if token_program not in TOKEN_PROGRAMS:
        raise RuntimeError("TOKEN_PROGRAM_UNKNOWN_OR_UNSUPPORTED:" + str(token_program))

    result, endpoint = rpc_call(
        "getProgramAccounts",
        [
            token_program,
            {
                "encoding": "jsonParsed",
                "commitment": "confirmed",
                "filters": [{"memcmp": {"offset": 0, "bytes": mint}}],
            },
        ],
    )
    accounts = []
    for item in result or []:
        parsed = (((item.get("account") or {}).get("data") or {}).get("parsed") or {})
        info = parsed.get("info") or {}
        if info.get("mint") != mint:
            continue
        balance = token_amount(info)
        owner = info.get("owner")
        address = item.get("pubkey")
        if owner and address and balance is not None and balance > 0:
            accounts.append({"address": address, "owner": owner, "uiAmount": balance})
    return accounts, {
        "coverage": "FULL_PROGRAM_ACCOUNT_SCAN",
        "token_program": TOKEN_PROGRAMS[token_program],
        "token_program_id": token_program,
        "mint_info_rpc": mint_rpc,
        "holder_scan_rpc": endpoint,
        "token_accounts_discovered": len(accounts),
        "mint_authority": mint_parsed.get("mintAuthority"),
        "freeze_authority": mint_parsed.get("freezeAuthority"),
        "mint_extensions": mint_parsed.get("extensions") or [],
    }


def fallback_largest_accounts(mint):
    largest, endpoint = rpc_call(
        "getTokenLargestAccounts", [mint, {"commitment": "confirmed"}]
    )
    accounts = []
    failures = 0
    largest_rows = (largest or {}).get("value", [])[:20]
    addresses = [item.get("address") for item in largest_rows if item.get("address")]
    # Resolve sampled token accounts in one bounded RPC request instead of
    # issuing up to 20 sequential getAccountInfo calls.
    if addresses:
        try:
            batch, _ = rpc_call(
                "getMultipleAccounts",
                [addresses, {"encoding": "jsonParsed", "commitment": "confirmed"}],
            )
            values = (batch or {}).get("value") or []
            for address, account_info in zip(addresses, values):
                parsed = ((((account_info or {}).get("data") or {}).get("parsed") or {}))
                detail = parsed.get("info") or {}
                owner = detail.get("owner")
                balance = token_amount(detail)
                if owner and balance is not None and balance > 0:
                    accounts.append({"address": address, "owner": owner, "uiAmount": balance})
                else:
                    failures += 1
        except Exception:
            failures = len(addresses)
    return accounts, {
        "coverage": "PARTIAL_TOP20_TOKEN_ACCOUNTS_ONLY",
        "holder_scan_rpc": endpoint,
        "token_accounts_discovered": len(accounts),
        "account_owner_resolution_failures": failures,
        "warning": "This fallback does not enumerate all holders and cannot claim complete whale discovery.",
    }


def scan_target(target, intelligence):
    started = datetime.now(timezone.utc).isoformat()
    errors = []
    supply, supply_rpc = rpc_call(
        "getTokenSupply", [target["token_address"], {"commitment": "confirmed"}]
    )
    supply_info = (supply or {}).get("value") or {}
    supply_amount = token_amount({"tokenAmount": supply_info})

    try:
        accounts, coverage = discover_token_accounts(target["token_address"])
    except Exception as exc:
        errors.append({"stage": "FULL_HOLDER_DISCOVERY", "type": type(exc).__name__, "error": str(exc)[:500]})
        accounts, coverage = fallback_largest_accounts(target["token_address"])

    holders, ordered_accounts = aggregate_holder_accounts(accounts, supply_amount)
    whales = [row for row in holders if row["classification"] == "WHALE_CANDIDATE_UNVERIFIED"]
    # Sample recent transactions for every discovered whale-owned token account.
    # The signature window remains bounded and the report declares this limitation.
    whale_owners = {row["wallet"] for row in whales}
    whale_accounts = [row for row in ordered_accounts if row.get("owner") in whale_owners]
    # Bound activity sampling to at most two highest-balance ATAs per owner,
    # preserving owner coverage while avoiding unbounded RPC fan-out.
    sampled_accounts = []
    sampled_per_owner = {}
    for account in whale_accounts:
        owner = account.get("owner")
        if sampled_per_owner.get(owner, 0) >= 2:
            continue
        sampled_accounts.append(account)
        sampled_per_owner[owner] = sampled_per_owner.get(owner, 0) + 1
        if len(sampled_accounts) >= MAX_ACTIVITY_TOKEN_ACCOUNTS:
            break
    activity = []
    if whale_accounts:
        try:
            activity = intelligence._solana_wallet_activity(
                target["token_address"], sampled_accounts,
                signature_limit=MAX_SIGNATURES_PER_TOKEN_ACCOUNT,
                max_accounts=MAX_ACTIVITY_TOKEN_ACCOUNTS,
            )
        except Exception as exc:
            errors.append({"stage": "WALLET_ACTIVITY_SAMPLE", "type": type(exc).__name__, "error": str(exc)[:300]})

    for whale in whales:
        whale["explorer_url"] = "https://explorer.solana.com/address/" + whale["wallet"]
        whale["token_account_explorer_urls"] = [
            "https://explorer.solana.com/address/" + address
            for address in whale["token_accounts"]
        ]
        whale["recent_activity"] = "NOT_SAMPLED"
        whale["recent_events"] = []
    activity_by_owner = {row.get("wallet"): row for row in (activity or [])}
    for whale in whales:
        sampled = activity_by_owner.get(whale["wallet"])
        if sampled:
            whale["recent_activity"] = "SAMPLED_PARTIAL"
            whale["recent_events"] = sampled.get("recent_events", [])
            whale["inflow_events"] = sampled.get("inflow_events")
            whale["outflow_events"] = sampled.get("outflow_events")

    return {
        **target,
        "mint_explorer_url": "https://explorer.solana.com/address/" + target["token_address"],
        "started_at": started,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "status": "AVAILABLE" if coverage["coverage"] == "FULL_PROGRAM_ACCOUNT_SCAN" else "PARTIAL",
        "supply": supply_amount,
        "supply_decimals": supply_info.get("decimals"),
        "supply_rpc": supply_rpc,
        **coverage,
        "holders_discovered": len(holders),
        "whale_threshold_supply_share_pct": WHALE_MIN_SUPPLY_SHARE_PCT,
        "whale_wallets_found": len(whales),
        "whale_wallets": whales,
        "top_wallets": holders[:100],
        "activity_sampling": {
            "scope": "WHALE_OWNED_TOKEN_ACCOUNTS_RECENT_SIGNATURE_SAMPLE",
            "accounts_available": len(whale_accounts),
            "accounts_sampled": len(sampled_accounts),
            "max_two_token_accounts_per_owner": True,
            "signature_limit_per_account": MAX_SIGNATURES_PER_TOKEN_ACCOUNT,
            "whale_owners_not_sampled": max(0, len(whales) - len({row.get("wallet") for row in (activity or [])})),
            "owner_activity_records": len(activity or []),
            "audit": getattr(intelligence, "_last_wallet_activity_audit", {}),
        },
        "errors": errors,
        "limitations": [
            "Wallet owner is an on-chain token-account authority, not verified beneficial identity.",
            "A whale candidate is based on aggregate share of token supply, not verified human ownership.",
            "Pool, exchange, custody, vesting and program-controlled wallets require separate labeling and are not automatically excluded.",
            "Recent activity samples up to five recent signatures per whale-owned token account; it is not complete transaction history.",
            "Cross-run balance comparison is available only when the previous successful artifact is downloaded; long-term history remains bounded by artifact retention.",
            "Buy/sell candidates remain unverified unless independently corroborated.",
        ],
    }


def overall_exit_code(results) -> int:
    """Fail the workflow if any requested token could not be scanned."""
    if not results:
        return 2
    return 0 if all(row.get("status") in {"AVAILABLE", "PARTIAL"} for row in results) else 2


def main() -> int:
    intelligence = MarketIntelligence()
    intelligence._rpc = lambda method, params: rpc_call(method, params)[0]
    results = []
    for index, target in enumerate(TARGETS):
        try:
            result = scan_target(target, intelligence)
        except Exception as exc:
            result = {
                **target,
                "status": "FAILED",
                "error_type": type(exc).__name__,
                "error": str(exc)[:600],
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }
        results.append(result)
        print(json.dumps({
            "symbol": target["symbol"],
            "status": result.get("status"),
            "coverage": result.get("coverage"),
            "holders_discovered": result.get("holders_discovered"),
            "whale_wallets_found": result.get("whale_wallets_found"),
            "rpc": result.get("holder_scan_rpc"),
            "error": result.get("error"),
        }, ensure_ascii=False), flush=True)
        if index < len(TARGETS) - 1:
            time.sleep(2)

    output = {
        "report_type": "INDEPENDENT_RADAR_AUTOMATIC_WHALE_WALLET_DISCOVERY",
        "snapshot_at": datetime.now(timezone.utc).isoformat(),
        "chain": "solana",
        "execution_mode": "READ_ONLY_NO_SIGNING_NO_ORDERS_NO_TELEGRAM",
        "whale_threshold_supply_share_pct": WHALE_MIN_SUPPLY_SHARE_PCT,
        "targets": results,
        "summary": {
            "targets_total": len(results),
            "targets_full_discovery": sum(x.get("coverage") == "FULL_PROGRAM_ACCOUNT_SCAN" for x in results),
            "targets_partial_discovery": sum(x.get("coverage") == "PARTIAL_TOP20_TOKEN_ACCOUNTS_ONLY" for x in results),
            "targets_failed": sum(x.get("status") == "FAILED" for x in results),
            "holders_discovered": sum(x.get("holders_discovered", 0) for x in results),
            "whale_wallets_found": sum(x.get("whale_wallets_found", 0) for x in results),
        },
        "limitations": [
            "Full discovery depends on the selected RPC allowing getProgramAccounts for the mint's token program.",
            "If full enumeration is blocked, the report falls back to at most 20 largest token accounts and is explicitly partial.",
            "A wallet candidate is not proof of beneficial ownership, whale intent, or buy/sell activity.",
            "Cross-run comparisons require the prior successful workflow artifact; comparisons are snapshots, not proof of trading intent.",
            "No private keys are accessed, no transaction is signed, no funds are moved, and no Telegram message is sent.",
        ],
    }
    previous_path = Path(os.getenv("WALLET_FINDER_PREVIOUS_OUTPUT", "previous-wallet-report/wallet-finder-report.json"))
    previous_report = None
    if previous_path.exists():
        try:
            previous_report = json.loads(previous_path.read_text(encoding="utf-8"))
        except Exception:
            previous_report = None
    history = compare_snapshots(output, previous_report)
    output["history_comparison"] = history
    sol_price = fetch_sol_price_usd()
    benchmarks = fetch_market_benchmarks()
    output["market_benchmarks"] = benchmarks
    for target in results:
        market = fetch_token_market(target.get("token_address"), target.get("symbol"))
        news = fetch_related_news(target.get("token_address"), target.get("symbol"), target.get("name"))
        technical = {}
        if market.get("status") == "AVAILABLE" and market.get("pool_address"):
            try:
                technical, technical_errors = intelligence._technical(
                    {"chain_id": "solana", "pair_address": market.get("pool_address")}, None
                )
                if technical_errors:
                    target.setdefault("errors", []).append({
                        "stage": "MULTI_TIMEFRAME_TECHNICAL",
                        "errors": technical_errors,
                    })
            except Exception as exc:
                target.setdefault("errors", []).append({
                    "stage": "MULTI_TIMEFRAME_TECHNICAL", "type": type(exc).__name__
                })
        sentiment = intelligence._fear_greed()
        flows = analyze_wallet_flows(
            target, market, sol_price_usd=sol_price,
            sentiment=sentiment, news=news, benchmarks=benchmarks,
        )
        decision = build_decision(target, market, flows, technical, sentiment, news)
        token_history = {
            "status": history.get("status"),
            "previous_snapshot_at": history.get("previous_snapshot_at"),
            "wallet_changes": [
                row for row in history.get("wallet_changes", [])
                if row.get("symbol") == target.get("symbol")
            ],
        }
        token_history["compared_wallets"] = len(token_history["wallet_changes"])
        target["market_snapshot"] = market
        target["sol_reference_price_usd"] = sol_price
        target["market_psychology"] = sentiment
        target["related_news"] = news
        target["technical_multi_timeframe"] = technical
        target["whale_behavior"] = flows
        target["decision"] = decision
        target["history_comparison"] = token_history
        target["persian_analysis"] = build_persian_report(
            target, market, flows, technical, sentiment, news, decision, token_history, benchmarks
        )
    output["summary"]["targets_with_market_price"] = sum(
        (x.get("market_snapshot") or {}).get("price_usd") is not None for x in results
    )
    output["summary"]["targets_with_whale_swap_candidates"] = sum(
        ((x.get("whale_behavior") or {}).get("totals") or {}).get("buy_candidate_events", 0)
        + ((x.get("whale_behavior") or {}).get("totals") or {}).get("sell_candidate_events", 0) > 0
        for x in results
    )
    output_path = Path(os.getenv("WALLET_FINDER_OUTPUT", "wallet-finder-report.json"))
    output_path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(output["summary"], ensure_ascii=False), flush=True)
    return overall_exit_code(results)


if __name__ == "__main__":
    raise SystemExit(main())
