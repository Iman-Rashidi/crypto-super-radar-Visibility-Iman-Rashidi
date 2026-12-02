"""Evidence-labelled multi-factor crypto market intelligence. Research-only; never places orders."""
from __future__ import annotations

import html
import math
import os
from datetime import datetime, timedelta, timezone

import requests

BINANCE_SPOT = "https://api.binance.com"
BINANCE_FUTURES = "https://fapi.binance.com"
GECKO = "https://api.geckoterminal.com/api/v2"
SOLANA_RPC = os.getenv("INDEPENDENT_RADAR_SOLANA_RPC", "https://api.mainnet-beta.solana.com")
TIMEFRAMES = ("5m", "15m", "1h", "4h", "1d")
GECKO_NETWORKS = {
    "solana": "solana", "ethereum": "eth", "base": "base",
    "bsc": "bsc", "arbitrum": "arbitrum", "polygon": "polygon_pos",
    "optimism": "optimism", "avalanche": "avax",
}
SYMBOLS = {"BTC": "BTCUSDT", "ETH": "ETHUSDT", "SOL": "SOLUSDT",
           "XRP": "XRPUSDT", "LINK": "LINKUSDT", "DOGE": "DOGEUSDT",
           "BNB": "BNBUSDT"}
SOLANA_STABLE_MINTS = {
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC",
    "Es9vMFrzaCERmJfrF4H2FYD4kCoNkY11McCe8BenwNYB": "USDT",
}
SOLANA_QUOTE_MINTS = {
    **SOLANA_STABLE_MINTS,
    "So11111111111111111111111111111111111111112": "WSOL",
}
SOLANA_DEX_PROGRAMS = {
    "675kPX9MHTjS2zt1qfr1NYHuzejVb8F6QZ2Y7f3v": "RAYDIUM_AMM_V4",
    "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc": "ORCA_WHIRLPOOL",
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4": "JUPITER_V6",
}



def _num(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _token_amount(ui_token_amount):
    """Read Solana token amounts across parsed and raw JSON amount formats."""
    data = ui_token_amount or {}
    for key in ("uiAmount", "uiAmountString"):
        value = _num(data.get(key))
        if value is not None:
            return value
    raw = _num(data.get("amount"))
    decimals = _num(data.get("decimals"))
    if raw is None or decimals is None or decimals < 0 or decimals > 30:
        return None
    return raw / (10 ** int(decimals))


def _ema(values, period):
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = value * alpha + result * (1.0 - alpha)
    return result


def _rsi(values, period=14):
    if len(values) <= period:
        return None
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(change, 0.0) for change in changes[-period:]]
    losses = [max(-change, 0.0) for change in changes[-period:]]
    avg_gain, avg_loss = sum(gains) / period, sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain else 50.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def analyze_candles(candles):
    """Candles are chronological dicts with open/high/low/close/volume."""
    valid = [c for c in candles if all(_num(c.get(k)) is not None for k in ("open","high","low","close","volume"))]
    if len(valid) < 30:
        return {"status": "INSUFFICIENT_HISTORY", "candles": len(valid)}
    closes = [float(c["close"]) for c in valid]
    highs = [float(c["high"]) for c in valid]
    lows = [float(c["low"]) for c in valid]
    volumes = [float(c["volume"]) for c in valid]
    last = closes[-1]
    ema20, ema50 = _ema(closes, 20), _ema(closes, 50)
    rsi = _rsi(closes)
    macd_fast, macd_slow = _ema(closes, 12), _ema(closes, 26)
    macd = macd_fast - macd_slow if macd_fast is not None and macd_slow is not None else None
    true_ranges = []
    for i in range(1, len(valid)):
        true_ranges.append(max(highs[i] - lows[i], abs(highs[i] - closes[i-1]), abs(lows[i] - closes[i-1])))
    atr = sum(true_ranges[-14:]) / 14 if len(true_ranges) >= 14 else None
    base_volume = sum(volumes[-21:-1]) / 20 if len(volumes) >= 21 else None
    volume_ratio = volumes[-1] / base_volume if base_volume and base_volume > 0 else None
    returns = {}
    for count, label in ((2, "1bar"), (4, "4bar"), (12, "12bar"), (24, "24bar")):
        if len(closes) > count and closes[-count-1] > 0:
            returns[label] = (last / closes[-count-1] - 1) * 100
    trend = "BULLISH" if ema20 and ema50 and last > ema20 > ema50 else (
        "BEARISH" if ema20 and ema50 and last < ema20 < ema50 else "MIXED")
    momentum = "OVERBOUGHT" if rsi is not None and rsi >= 70 else (
        "OVERSOLD" if rsi is not None and rsi <= 30 else "NEUTRAL")
    recent_high, recent_low = max(highs[-20:]), min(lows[-20:])
    previous, current = valid[-2], valid[-1]
    prev_open, prev_close = float(previous["open"]), float(previous["close"])
    curr_open, curr_close = float(current["open"]), float(current["close"])
    candle_range = max(highs[-1] - lows[-1], 1e-15)
    body = abs(curr_close - curr_open)
    upper_wick = highs[-1] - max(curr_open, curr_close)
    lower_wick = min(curr_open, curr_close) - lows[-1]
    if body / candle_range <= 0.1:
        pattern = "DOJI"
    elif prev_close < prev_open and curr_close > curr_open and curr_open <= prev_close and curr_close >= prev_open:
        pattern = "BULLISH_ENGULFING"
    elif prev_close > prev_open and curr_close < curr_open and curr_open >= prev_close and curr_close <= prev_open:
        pattern = "BEARISH_ENGULFING"
    elif lower_wick >= body * 2 and upper_wick <= body:
        pattern = "HAMMER_CANDIDATE"
    elif upper_wick >= body * 2 and lower_wick <= body:
        pattern = "SHOOTING_STAR_CANDIDATE"
    else:
        pattern = "NO_CLEAR_PATTERN"
    return {
        "status": "AVAILABLE", "candles": len(valid), "close": last,
        "ema20": ema20, "ema50": ema50, "rsi14": rsi, "macd": macd,
        "atr14": atr, "atr_pct": (atr / last * 100) if atr and last else None,
        "volume_ratio": volume_ratio, "trend": trend, "momentum": momentum,
        "candlestick_pattern": pattern,
        "recent_high_20": recent_high, "recent_low_20": recent_low,
        "returns_pct": returns,
    }


class MarketIntelligence:
    """Combines public candles, derivatives, sentiment and partial on-chain evidence."""

    def __init__(self, session=None):
        self.session = session or requests

    def _get_json(self, url, params=None, headers=None, timeout=12):
        response = self.session.get(url, params=params, headers=headers or {
            "User-Agent": "IndependentRadar/2.0"}, timeout=timeout)
        response.raise_for_status()
        return response.json()

    def _rpc(self, method, params):
        response = self.session.post(SOLANA_RPC, json={
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params
        }, timeout=15)
        response.raise_for_status()
        payload = response.json()
        if payload.get("error"):
            raise RuntimeError("SOLANA_RPC_ERROR")
        return payload.get("result")

    def _binance_candles(self, symbol, interval):
        payload = self._get_json(BINANCE_SPOT + "/api/v3/klines",
                                 {"symbol": symbol, "interval": interval, "limit": 100})
        return [{"open": r[1], "high": r[2], "low": r[3], "close": r[4],
                 "volume": r[5], "timestamp": r[0]} for r in payload]

    def _gecko_candles(self, chain, pool, timeframe):
        network = GECKO_NETWORKS.get(chain)
        if not network or not pool:
            return []
        unit, aggregate = ("minute", 5) if timeframe == "5m" else (
            ("minute", 15) if timeframe == "15m" else (
            ("hour", 1) if timeframe == "1h" else (
            ("hour", 4) if timeframe == "4h" else ("day", 1))))
        url = f"{GECKO}/networks/{network}/pools/{pool}/ohlcv/{unit}"
        payload = self._get_json(url, {"aggregate": aggregate, "limit": 100, "currency": "usd"})
        rows = ((payload.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        return [{"timestamp": r[0], "open": r[1], "high": r[2], "low": r[3],
                 "close": r[4], "volume": r[5]} for r in reversed(rows)]

    def _technical(self, row, symbol):
        result, errors = {}, []
        dex = bool(row and row.get("pair_address"))
        for timeframe in TIMEFRAMES:
            try:
                candles = (self._gecko_candles(str(row.get("chain_id")), row.get("pair_address"), timeframe)
                           if dex else self._binance_candles(symbol, timeframe))
                result[timeframe] = analyze_candles(candles)
            except Exception as exc:
                result[timeframe] = {"status": "UNAVAILABLE", "reason": type(exc).__name__}
                errors.append(f"{timeframe}:{type(exc).__name__}")
        return result, errors

    def _derivatives(self, symbol):
        if not symbol:
            return {"status": "NOT_APPLICABLE", "note": "این دارایی جفت دائمی بایننس ندارد یا نماد آن مشخص نیست."}
        result, errors = {}, []
        calls = {
            "open_interest": ("/fapi/v1/openInterest", {"symbol": symbol}),
            "funding": ("/fapi/v1/premiumIndex", {"symbol": symbol}),
            "long_short": ("/futures/data/globalLongShortAccountRatio", {"symbol": symbol, "period": "1h", "limit": 1}),
            "taker_flow": ("/futures/data/takerlongshortRatio", {"symbol": symbol, "period": "1h", "limit": 1}),
        }
        for key, (path, params) in calls.items():
            try:
                data = self._get_json(BINANCE_FUTURES + path, params)
                result[key] = data[-1] if isinstance(data, list) and data else data
            except Exception as exc:
                result[key] = {"status": "UNAVAILABLE", "reason": type(exc).__name__}
                errors.append(key)
        try:
            end = int(datetime.now(timezone.utc).timestamp() * 1000)
            start = end - 24 * 60 * 60 * 1000
            liquidations = self._get_json(BINANCE_FUTURES + "/fapi/v1/allForceOrders",
                {"symbol": symbol, "startTime": start, "endTime": end, "limit": 1000})
            buys = sum(_num(x.get("origQty")) or 0 for x in liquidations if x.get("side") == "BUY")
            sells = sum(_num(x.get("origQty")) or 0 for x in liquidations if x.get("side") == "SELL")
            result["liquidations_24h"] = {"status": "AVAILABLE", "events": len(liquidations),
                "buy_side_qty": buys, "sell_side_qty": sells,
                "note": "BUY/SELL سمت سفارش اجباری است؛ جهت پوزیشن لیکوییدشده باید با قرارداد و معنای endpoint تفسیر شود."}
        except Exception as exc:
            result["liquidations_24h"] = {"status": "UNAVAILABLE", "reason": type(exc).__name__}
            errors.append("liquidations")
        result["status"] = "PARTIAL" if errors else "AVAILABLE"
        result["errors"] = errors
        return result

    def _solana_wallet_activity(self, mint, accounts, signature_limit=3, max_accounts=10):
        """Aggregate sampled token-account evidence by owner; never assert whale trades."""
        audit = {
            "accounts_requested": min(len(accounts), max_accounts),
            "signature_limit_per_account": signature_limit,
            "owner_resolved_accounts": 0,
            "account_info_failures": 0,
            "signature_fetch_failures": 0,
            "transaction_fetch_failures": 0,
            "transactions_examined": 0,
            "transactions_unavailable": 0,
        }
        owners = {}
        for account in accounts[:max_accounts]:
            token_account = account.get("address")
            if not token_account:
                continue
            owner = account.get("owner")
            if not owner:
                try:
                    info = self._rpc("getAccountInfo", [token_account, {"encoding": "jsonParsed", "commitment": "confirmed"}])
                    parsed = (((info or {}).get("value") or {}).get("data") or {}).get("parsed") or {}
                    owner = ((parsed.get("info") or {}).get("owner"))
                    if not owner:
                        audit["account_info_failures"] += 1
                        continue
                except Exception:
                    audit["account_info_failures"] += 1
                    continue
            audit["owner_resolved_accounts"] += 1
            entry = owners.setdefault(owner, {
                "wallet": owner, "token_accounts": [], "token_balance": 0.0,
                "recent_events": [], "_transaction_cache": {},
            })
            balance = _num(account.get("uiAmount"))
            if balance is not None:
                entry["token_balance"] += balance
            entry["token_accounts"].append(token_account)
            try:
                signatures = self._rpc("getSignaturesForAddress", [token_account, {"limit": signature_limit, "commitment": "confirmed"}]) or []
            except Exception:
                audit["signature_fetch_failures"] += 1
                continue
            for signature in signatures[:signature_limit]:
                sig = signature.get("signature")
                if not sig:
                    continue
                # A signature can be returned for several sampled ATAs of one owner.
                # Fetch it once, but evaluate it separately against every sampled ATA.
                if sig not in entry["_transaction_cache"]:
                    try:
                        tx = self._rpc("getTransaction", [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}])
                    except Exception:
                        audit["transaction_fetch_failures"] += 1
                        entry["_transaction_cache"][sig] = None
                        continue
                    entry["_transaction_cache"][sig] = tx
                    if tx:
                        audit["transactions_examined"] += 1
                    else:
                        audit["transactions_unavailable"] += 1
                tx = entry["_transaction_cache"][sig]
                if not tx:
                    continue
                meta = tx.get("meta") or {}
                pre_rows = [x for x in meta.get("preTokenBalances", []) if x.get("owner") == owner]
                post_rows = [x for x in meta.get("postTokenBalances", []) if x.get("owner") == owner]
                pre_by_mint, post_by_mint = {}, {}
                pre_by_account, post_by_account = {}, {}
                for row in pre_rows:
                    value = _token_amount(row.get("uiTokenAmount"))
                    if value is not None:
                        asset = row.get("mint")
                        pre_by_mint[asset] = pre_by_mint.get(asset, 0.0) + value
                        index = row.get("accountIndex")
                        if isinstance(index, int):
                            key = (index, asset)
                            pre_by_account[key] = pre_by_account.get(key, 0.0) + value
                for row in post_rows:
                    value = _token_amount(row.get("uiTokenAmount"))
                    if value is not None:
                        asset = row.get("mint")
                        post_by_mint[asset] = post_by_mint.get(asset, 0.0) + value
                        index = row.get("accountIndex")
                        if isinstance(index, int):
                            key = (index, asset)
                            post_by_account[key] = post_by_account.get(key, 0.0) + value
                all_mints = set(pre_by_mint) | set(post_by_mint)
                deltas = {asset: post_by_mint.get(asset, 0.0) - pre_by_mint.get(asset, 0.0) for asset in all_mints}
                delta = deltas.get(mint, 0.0)
                quote_deltas = {SOLANA_QUOTE_MINTS[asset]: value for asset, value in deltas.items() if asset in SOLANA_QUOTE_MINTS and abs(value) >= 1e-12}
                message = (tx.get("transaction") or {}).get("message") or {}
                program_ids = set()
                for instruction in message.get("instructions", []) or []:
                    if instruction.get("programId"): program_ids.add(instruction["programId"])
                for group in meta.get("innerInstructions", []) or []:
                    for instruction in group.get("instructions", []) or []:
                        if instruction.get("programId"): program_ids.add(instruction["programId"])
                dex_programs = sorted(SOLANA_DEX_PROGRAMS[p] for p in program_ids if p in SOLANA_DEX_PROGRAMS)
                account_keys = []
                for key in message.get("accountKeys", []) or []:
                    account_keys.append(key.get("pubkey") if isinstance(key, dict) else key)
                loaded = meta.get("loadedAddresses") or {}
                account_keys.extend(loaded.get("writable", []) or [])
                account_keys.extend(loaded.get("readonly", []) or [])
                account_deltas = {key: post_by_account.get(key, 0.0) - pre_by_account.get(key, 0.0) for key in set(pre_by_account) | set(post_by_account)}
                target_account_index = next((index for index, address in enumerate(account_keys) if address == token_account), None)
                target_account_delta = account_deltas.get((target_account_index, mint)) if target_account_index is not None else None
                # Native SOL balance changes are diagnostic only: they can include
                # rent, tips, transfers and priority fees, so they are not accepted as
                # standalone swap quote evidence. Wrapped SOL token deltas remain usable.
                native_sol_delta = None
                try:
                    owner_index = account_keys.index(owner)
                    pre_lamports = (meta.get("preBalances") or [])[owner_index]
                    post_lamports = (meta.get("postBalances") or [])[owner_index]
                    lamport_delta = float(post_lamports) - float(pre_lamports)
                    if owner_index == 0:
                        lamport_delta += float(meta.get("fee") or 0)
                    native_sol_delta = lamport_delta / 1_000_000_000
                except (ValueError, IndexError, TypeError):
                    native_sol_delta = None
                if abs(delta) < 1e-15 and (target_account_delta is None or abs(target_account_delta) < 1e-15):
                    continue
                quote_account_deltas = {}
                for (index, asset), value in account_deltas.items():
                    if asset not in SOLANA_QUOTE_MINTS or abs(value) < 1e-12:
                        continue
                    if 0 <= index < len(account_keys):
                        quote_account_deltas[account_keys[index]] = (asset, value)
                instruction_groups = [message.get("instructions", []) or []]
                instruction_groups.extend(
                    group.get("instructions", []) or []
                    for group in meta.get("innerInstructions", []) or []
                )
                matched_dex_programs = set()
                for instructions in instruction_groups:
                    for instruction in instructions:
                        program_id = instruction.get("programId")
                        if program_id not in SOLANA_DEX_PROGRAMS:
                            continue
                        refs = instruction.get("accounts", []) or []
                        resolved_refs = {
                            ref if isinstance(ref, str) else account_keys[ref]
                            for ref in refs
                            if isinstance(ref, str) or (isinstance(ref, int) and 0 <= ref < len(account_keys))
                        }
                        has_target = token_account in resolved_refs and target_account_delta is not None
                        has_opposing_quote = any(
                            account in resolved_refs and (
                                (target_account_delta > 0 and quote_delta[1] < 0) or
                                (target_account_delta < 0 and quote_delta[1] > 0)
                            )
                            for account, quote_delta in quote_account_deltas.items()
                        )
                        if has_target and has_opposing_quote:
                            matched_dex_programs.add(SOLANA_DEX_PROGRAMS[program_id])
                dex_instruction_match = bool(matched_dex_programs)
                quote_out = any(value < 0 for value in quote_deltas.values())
                quote_in = any(value > 0 for value in quote_deltas.values())
                swap_candidate = bool(dex_instruction_match and target_account_delta is not None and abs(target_account_delta) >= 1e-15)
                if dex_instruction_match:
                    dex_programs = sorted(matched_dex_programs)
                interpretation = ("BUY_CANDIDATE_UNVERIFIED" if swap_candidate and target_account_delta > 0 else "SELL_CANDIDATE_UNVERIFIED" if swap_candidate and target_account_delta < 0 else "TRANSFER_OR_OTHER")
                logs = meta.get("logMessages") or []
                swap_hint = any("Instruction: Swap" in str(line) for line in logs)
                entry["recent_events"].append({
                    "signature": sig, "token_account": token_account,
                    "token_delta": delta,
                    "sampled_account_token_delta": target_account_delta,
                    "direction": "INFLOW" if delta > 0 else "OUTFLOW" if delta < 0 else "NO_NET_OWNER_DELTA",
                    "quote_asset_deltas": quote_deltas,
                    "native_sol_net_delta_diagnostic": native_sol_delta,
                    "dex_programs_seen": dex_programs,
                    "interpretation": interpretation, "swap_log_hint_unverified": swap_hint,
                    "slot": tx.get("slot"), "block_time": tx.get("blockTime"),
                })
        self._last_wallet_activity_audit = audit
        result = []
        for owner in owners.values():
            owner["token_accounts_sampled"] = len(owner["token_accounts"])
            # Collapse repeated owner/signature rows only after every sampled ATA has
            # been evaluated. Keep per-ATA deltas and let any corroborated ATA match
            # preserve the unverified candidate classification.
            events_by_signature = {}
            for event in owner["recent_events"]:
                sig = event.get("signature")
                current = events_by_signature.get(sig)
                account_evidence = {
                    "token_account": event.get("token_account"),
                    "delta": event.get("sampled_account_token_delta"),
                }
                if current is None:
                    current = dict(event)
                    current["sampled_account_deltas"] = [account_evidence]
                    events_by_signature[sig] = current
                    continue
                current["sampled_account_deltas"].append(account_evidence)
                if event.get("interpretation") in ("BUY_CANDIDATE_UNVERIFIED", "SELL_CANDIDATE_UNVERIFIED"):
                    current["interpretation"] = event["interpretation"]
                    current["sampled_account_token_delta"] = event.get("sampled_account_token_delta")
                    current["matched_token_account"] = event.get("token_account")
                    current["dex_programs_seen"] = sorted(set(current.get("dex_programs_seen", [])) | set(event.get("dex_programs_seen", [])))
                current["swap_log_hint_unverified"] = current.get("swap_log_hint_unverified") or event.get("swap_log_hint_unverified")
            owner["recent_events"] = sorted(
                events_by_signature.values(), key=lambda event: event.get("slot") or 0, reverse=True)
            owner["net_sampled_token_delta"] = sum(
                event["token_delta"] for event in owner["recent_events"])
            owner["inflow_events"] = sum(event["direction"] == "INFLOW" for event in owner["recent_events"])
            owner["outflow_events"] = sum(event["direction"] == "OUTFLOW" for event in owner["recent_events"])
            result.append(owner)
        return sorted(result, key=lambda item: item["token_balance"], reverse=True)

    def _solana_holders(self, mint):
        if not mint:
            return {"status": "NOT_APPLICABLE"}
        try:
            supply = self._rpc("getTokenSupply", [mint, {"commitment": "confirmed"}])
            largest = self._rpc("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}])
            amount = _num(((supply or {}).get("value") or {}).get("uiAmount"))
            accounts = ((largest or {}).get("value") or [])
            top_amount = sum(_num(x.get("uiAmount")) or 0 for x in accounts[:10])
            wallets = self._solana_wallet_activity(mint, accounts)
            sampled_events = [event for wallet in wallets for event in wallet["recent_events"]]
            return {"status": "PARTIAL", "top_token_accounts_sampled": len(accounts[:10]),
                    "top10_account_concentration_pct": (top_amount / amount * 100) if amount else None,
                    "sampled_unique_wallet_owners": len(wallets),
                    "sampled_wallets_with_inflow": sum(wallet["inflow_events"] > 0 for wallet in wallets),
                    "sampled_wallets_with_outflow": sum(wallet["outflow_events"] > 0 for wallet in wallets),
                    "sampled_inflow_events": sum(event["direction"] == "INFLOW" for event in sampled_events),
                    "sampled_outflow_events": sum(event["direction"] == "OUTFLOW" for event in sampled_events),
                    "wallet_activity": wallets, "wallet_sampling_audit": getattr(self, "_last_wallet_activity_audit", {}), "holder_count": None,
                    "note": "تمرکز مربوط به ۱۰ حساب توکن بزرگ است، نه ۱۰ مالک مستقل. مالکان حساب‌ها تجمیع شده‌اند؛ حداکثر ۳ امضای اخیر برای هر حساب نمونه‌برداری شده و رویدادهای تکراری حذف شده‌اند. تغییر موجودی فقط ورود/خروج توکن است، نه خرید/فروش قطعی یا اثبات نهنگ."}
        except Exception as exc:
            return {"status": "UNAVAILABLE", "reason": type(exc).__name__,
                    "note": "داده هولدر/تمرکز از RPC عمومی دریافت نشد."}

    def _fear_greed(self):
        try:
            payload = self._get_json("https://api.alternative.me/fng/", {"limit": 1})
            item = (payload.get("data") or [])[0]
            return {"status": "AVAILABLE", "value": int(item["value"]), "classification": item["value_classification"]}
        except Exception as exc:
            return {"status": "UNAVAILABLE", "reason": type(exc).__name__}

    def analyze(self, row=None, symbol=None):
        row = row or {}
        ticker = str(symbol or row.get("token_symbol") or "").upper().replace("/", "")
        cex_symbol = None if row.get("pair_address") else (SYMBOLS.get(ticker) or (ticker if ticker.endswith("USDT") else None))
        technical, errors = self._technical(row, cex_symbol) if row.get("pair_address") or cex_symbol else ({}, ["NO_MARKET_SYMBOL"])
        derivatives = self._derivatives(cex_symbol) if cex_symbol else {
            "status": "NOT_APPLICABLE", "note": "داده مشتقات برای این توکن از منبع پشتیبانی‌شده در دسترس نیست."}
        holders = self._solana_holders(row.get("token_address")) if row.get("chain_id") == "solana" else {
            "status": "UNAVAILABLE", "holder_count": None,
            "note": "شمارش هولدر این شبکه در منبع رایگان متصل موجود نیست."}
        sentiment = self._fear_greed()
        trends = [v.get("trend") for v in technical.values() if v.get("status") == "AVAILABLE"]
        bullish = trends.count("BULLISH")
        bearish = trends.count("BEARISH")
        coverage_pct = len(trends) / len(TIMEFRAMES) * 100
        if len(trends) < 3:
            divergence = "UNKNOWN"
        elif bullish >= 3 and bearish == 0:
            divergence = "BULLISH"
        elif bearish >= 3 and bullish == 0:
            divergence = "BEARISH"
        else:
            divergence = "MIXED"
        wallet_samples = holders.get("wallet_activity") or []
        whale = {"status": "UNKNOWN", "note":
            ("نمونه فعالیت مالکان حساب‌های بزرگ توکن بررسی شده است؛ این نمونه محدود، مالکیت ذی‌نفع، نهنگ بودن، خرید/فروش یا جریان صرافی را اثبات نمی‌کند."
             if wallet_samples else
             "ردیابی نهنگ‌ها تأیید نشده است؛ داده معاملات DEX آدرس معامله‌گر، ارزش دلاری و جریان کیف‌پول را ارائه نمی‌کند.")}
        return {
            "asset": ticker or row.get("token_symbol") or "UNKNOWN",
            "chain": row.get("chain_id") or "CEX",
            "contract": row.get("token_address") or "",
            "snapshot_at": datetime.now(timezone.utc).isoformat(),
            "technical": technical, "multi_timeframe_bias": divergence,
            "timeframe_coverage_pct": coverage_pct,
            "derivatives": derivatives, "holders": holders, "whale": whale,
            "market_psychology": sentiment, "errors": errors,
            "research_only": True, "trade_authorization": "NO_TRADE",
        }

    @staticmethod
    def format_persian(report):
        lines = [
            "📡 <b>INDEPENDENT RADAR | تحلیل چندعاملی بازار</b>",
            f"دارایی: <b>{html.escape(str(report.get('asset')))}</b> · شبکه: {html.escape(str(report.get('chain')))}",
            f"زمان Snapshot: {html.escape(str(report.get('snapshot_at')))}",
            f"جهت چندتایم‌فریمی: <b>{html.escape(str(report.get('multi_timeframe_bias')))}</b> · پوشش داده: {report.get('timeframe_coverage_pct', 0):.0f}%",
            "", "📊 <b>تحلیل تکنیکال چندبازه‌ای</b>",
        ]
        for timeframe, data in report.get("technical", {}).items():
            if data.get("status") != "AVAILABLE":
                lines.append(f"{timeframe}: داده در دسترس نیست ({html.escape(str(data.get('reason') or data.get('status')))})")
                continue
            rsi_value = data.get("rsi14")
            atr_value = data.get("atr_pct")
            fmt = lambda value: f"{value:.8g}" if isinstance(value, (int, float)) else "ناموجود"
            lines.append(
                f"{timeframe}: روند {data.get('trend')} · RSI14 {f'{rsi_value:.1f}' if rsi_value is not None else 'ناموجود'} · "
                f"EMA20 {fmt(data.get('ema20'))} · EMA50 {fmt(data.get('ema50'))} · "
                f"MACD {fmt(data.get('macd'))} · ATR% {f'{atr_value:.2f}' if atr_value is not None else 'ناموجود'} · "
                f"الگوی کندل {data.get('candlestick_pattern') or 'ناموجود'} · "
                f"حجم نسبی {data.get('volume_ratio') if data.get('volume_ratio') is not None else 'ناموجود'} · "
                f"سقف/کف ۲۰ کندل {fmt(data.get('recent_high_20'))}/{fmt(data.get('recent_low_20'))}"
            )
        deriv = report.get("derivatives") or {}
        lines += ["", "⚖️ <b>مشتقات و لیکوییدیشن</b>"]
        if deriv.get("status") in ("AVAILABLE", "PARTIAL"):
            oi = deriv.get("open_interest") or {}
            fund = deriv.get("funding") or {}
            liq = deriv.get("liquidations_24h") or {}
            long_short = deriv.get("long_short") or {}
            taker = deriv.get("taker_flow") or {}
            lines.append(f"Open Interest: {oi.get('openInterest', 'ناموجود')} · Funding: {fund.get('lastFundingRate', 'ناموجود')}")
            lines.append(f"نسبت حساب‌های Long/Short: {long_short.get('longShortRatio', 'ناموجود')} · نسبت حجم Taker خرید/فروش: {taker.get('buySellRatio', 'ناموجود')}")
            lines.append(f"لیکوییدیشن ۲۴ساعته: {liq.get('events', 'ناموجود')} رویداد · مقدار سفارش اجباری BUY/SELL: {liq.get('buy_side_qty', 'ناموجود')}/{liq.get('sell_side_qty', 'ناموجود')} · وضعیت: {liq.get('status', 'ناموجود')}")
        else:
            lines.append("داده مشتقات/لیکوییدیشن معتبر موجود نیست.")
        holders = report.get("holders") or {}
        lines += ["", "👥 <b>هولدرها و تمرکز عرضه</b>",
                  f"تعداد هولدرها: {holders.get('holder_count') if holders.get('holder_count') is not None else 'در منبع فعلی موجود نیست'}",
                  f"تمرکز ۱۰ حساب بزرگ: {holders.get('top10_account_concentration_pct') if holders.get('top10_account_concentration_pct') is not None else 'نامشخص'}"]
        whale = report.get("whale") or {}
        lines += ["", "🐋 <b>ردیابی نهنگ‌ها · وضعیت: NOT VERIFIED</b>", html.escape(whale.get("note", "داده موجود نیست"))]
        def display_count(key):
            return str(holders[key]) if holders.get(key) is not None else "ناموجود"
        lines.append(
            f"نمونه مالکان یکتا: {display_count('sampled_unique_wallet_owners')} · "
            f"مالکان دارای ورود/خروج: {display_count('sampled_wallets_with_inflow')}/"
            f"{display_count('sampled_wallets_with_outflow')} · "
            f"رویدادهای ورود/خروج: {display_count('sampled_inflow_events')}/"
            f"{display_count('sampled_outflow_events')}"
        )
        audit = holders.get("wallet_sampling_audit") or {}
        if audit:
            lines.append(
                "ممیزی RPC: حساب‌های درخواستی/مالک‌یابی‌شده "
                f"{audit.get('accounts_requested', 'ناموجود')}/{audit.get('owner_resolved_accounts', 'ناموجود')} · "
                f"تراکنش‌های خوانده‌شده: {audit.get('transactions_examined', 'ناموجود')} · "
                f"خطاهای مالک‌یابی/امضا/تراکنش: {audit.get('account_info_failures', 'ناموجود')}/"
                f"{audit.get('signature_fetch_failures', 'ناموجود')}/{audit.get('transaction_fetch_failures', 'ناموجود')}"
            )
        lines += ["", "👛 <b>نمونه حساب‌های بزرگ (نه تأیید نهنگ)</b>"]
        for wallet in holders.get("wallet_activity", [])[:5]:
            lines.append("مالک نمونه: <code>" + html.escape(str(wallet.get("wallet"))) + "</code> · موجودی توکن: " +
                html.escape(str(wallet.get("token_balance"))) + " · مالکیت ذی‌نفع/هویت مستقل تأیید نشده")
            for event in wallet.get("recent_events", [])[:3]:
                direction_labels = {
                    "INFLOW": "ورود خالص در مجموع حساب‌های مالک",
                    "OUTFLOW": "خروج خالص در مجموع حساب‌های مالک",
                    "NO_NET_OWNER_DELTA": "بدون تغییر خالص در مجموع حساب‌های مالک",
                }
                direction = direction_labels.get(event.get("direction"), "جهت خالص مالک نامشخص")
                owner_delta = event.get("token_delta")
                account_delta = event.get("sampled_account_token_delta")
                delta_text = ("تغییر خالص مالک: " + (f"{owner_delta:+.8g}" if isinstance(owner_delta, (int, float)) else "ناموجود"))
                if account_delta is not None:
                    delta_text += " · تغییر ATA نمونه: " + (f"{account_delta:+.8g}" if isinstance(account_delta, (int, float)) else "ناموجود")
                matched_account = event.get("matched_token_account") or event.get("token_account")
                if matched_account:
                    delta_text += " · ATA تطبیق‌یافته: " + html.escape(str(matched_account))
                account_rows = event.get("sampled_account_deltas") or []
                if len(account_rows) > 1:
                    account_details = []
                    for row in account_rows:
                        address = html.escape(str(row.get("token_account") or "ATA نامشخص"))
                        value = row.get("delta")
                        rendered = f"{value:+.8g}" if isinstance(value, (int, float)) else "ناموجود"
                        account_details.append(f"{address}: {rendered}")
                    delta_text += " · شواهد ATAها: " + "؛ ".join(account_details)
                quote_deltas = event.get("quote_asset_deltas") or {}
                quote_text = "، ".join(f"{asset}: {amount:+.8g}" for asset, amount in quote_deltas.items()) or "تغییر خالص دارایی مظنه ثبت نشده"
                programs = ", ".join(event.get("dex_programs_seen") or []) or "برنامه DEX شناسایی نشد"
                block_time = event.get("block_time")
                try:
                    event_time = datetime.fromtimestamp(float(block_time), timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if block_time is not None else "زمان ناموجود"
                except (TypeError, ValueError, OverflowError, OSError):
                    event_time = "زمان نامعتبر"
                lines.append(
                    f"  • {direction} · {delta_text} توکن · {event.get('interpretation')} · "
                    f"مظنه: {html.escape(quote_text)} · DEX: {html.escape(programs)} · {html.escape(event_time)} · "
                    "<a href='https://solscan.io/tx/" + html.escape(str(event.get("signature"))) + "'>تراکنش</a>"
                )
        mood = report.get("market_psychology") or {}
        lines += ["", "🧠 <b>روان‌شناسی بازار</b>"]
        lines.append(f"شاخص کلی بازار Fear & Greed (نه احساسات اختصاصی این توکن): {mood.get('value', 'ناموجود')} · {mood.get('classification', mood.get('status'))}")
        news = report.get("related_news") or []
        lines += ["", "📰 <b>اخبار مرتبط با دارایی</b>"]
        if news:
            for item in news[:5]:
                title = item.get("title_fa") or item.get("title") or "عنوان ناموجود"
                lines.append("• " + html.escape(str(title)) + " · " +
                    html.escape(str(item.get("priority") or "اولویت نامشخص")) + " · " +
                    html.escape(str(item.get("published_at") or "زمان ناموجود")))
        else:
            lines.append("در پایگاه خبر فعلی، خبر تازه و دارای برچسب مرتبط با این دارایی پیدا نشد؛ این به معنی نبود خبر در کل بازار نیست.")
        lines += ["", "⚠️ این گزارش پژوهشی است؛ داده ناقص سیگنال قطعی تولید نمی‌کند. وضعیت: <b>NO_TRADE</b>"]
        return "\n".join(lines)

    def send_telegram(self, report):
        token = os.getenv("INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN", "").strip()
        chat = os.getenv("INDEPENDENT_RADAR_TELEGRAM_CHAT_ID", "").strip()
        if not token or not chat:
            return {"status": "NOT_CONFIGURED"}
        message = self.format_persian(report)
        if len(message.encode("utf-16-le")) // 2 > 4096:
            return {"status": "FAILED", "reason": "MESSAGE_TOO_LONG"}
        try:
            response = self.session.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat, "text": message, "parse_mode": "HTML",
                      "disable_web_page_preview": True}, timeout=15)
            response.raise_for_status()
            payload = response.json()
            return {"status": "SENT", "message_id": (payload.get("result") or {}).get("message_id")} if payload.get("ok") else {"status": "FAILED", "reason": "TELEGRAM_API_REJECTED"}
        except Exception as exc:
            return {"status": "FAILED", "reason": type(exc).__name__}
