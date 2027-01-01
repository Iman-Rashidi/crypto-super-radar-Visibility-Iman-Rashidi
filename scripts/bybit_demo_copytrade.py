"""Bybit DEMO copy-trading learner + TradingAgents-gated tiny demo order.

Multi-agent gate: four analysts -> bull/bear debate -> risk veto ->
final decision (scripts/multi_agent.py, rule-based, no LLM key).
An order is placed only on LONG/SHORT consensus with risk approval;
NO_TRADE places nothing. Leverage is forced to 1x before ordering.

Safety: the base URL is hard-coded to https://api-demo.bybit.com.
Live endpoints are rejected unconditionally. No real money, ever.
Credentials come only from environment (GitHub Secrets in Actions).

Copy-trading learning: reads this demo account's closed PnL history,
computes win rate / average PnL, and adapts the copy multiplier
within hard caps [0.10, 0.50]. A losing record shrinks size; it
never grows beyond the cap and never uses leverage.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from urllib.parse import urlencode

import requests

DEMO_BASE_URL = "https://api-demo.bybit.com"
SYMBOL = os.getenv("BYBIT_DEMO_SYMBOL", "BTCUSDT").upper()
BASE_NOTIONAL_USDT = Decimal("100")
MIN_MULTIPLIER = Decimal("0.10")
MAX_MULTIPLIER = Decimal("0.50")
DEFAULT_MULTIPLIER = Decimal("0.25")
TAKE_PROFIT_PCT = Decimal("0.02")
STOP_LOSS_PCT = Decimal("0.01")
RECV_WINDOW = "5000"
REPORT_PATH = Path(os.getenv("BYBIT_DEMO_REPORT", "reports/bybit-demo-copytrade-last.json"))
LEASE_PATH = Path(os.getenv("MOTOR2_LEASE_PATH", "reports/motor2-lease.json"))


def learn_multiplier(closed_pnls: list[Decimal]) -> dict:
    """Adapt copy multiplier from demo closed-PnL history, hard-capped."""
    if not closed_pnls:
        return {"samples": 0, "win_rate": None, "avg_pnl_usdt": None,
                "multiplier": str(DEFAULT_MULTIPLIER),
                "lesson": "no closed demo trades yet; default multiplier"}
    wins = sum(1 for p in closed_pnls if p > 0)
    win_rate = Decimal(wins) / Decimal(len(closed_pnls))
    avg = sum(closed_pnls) / Decimal(len(closed_pnls))
    raw = DEFAULT_MULTIPLIER + (win_rate - Decimal("0.5")) * Decimal("0.4")
    if avg < 0:
        raw -= Decimal("0.05")
    multiplier = max(MIN_MULTIPLIER, min(MAX_MULTIPLIER, raw))
    return {"samples": len(closed_pnls), "win_rate": str(win_rate),
            "avg_pnl_usdt": str(avg), "multiplier": str(multiplier),
            "lesson": "multiplier adapted from demo closed PnL, capped 0.10-0.50"}


class BybitDemo:
    def __init__(self) -> None:
        self.api_key = os.getenv("BYBIT_DEMO_API_KEY", "")
        self.api_secret = os.getenv("BYBIT_DEMO_API_SECRET", "")
        self.session = requests.Session()

    def request(self, method: str, path: str, params: dict | None = None) -> dict:
        if not self.api_key or not self.api_secret:
            raise RuntimeError("BYBIT_DEMO_CREDENTIALS_MISSING")
        params = params or {}
        timestamp = str(int(time.time() * 1000))
        payload = (urlencode(sorted((k, str(v)) for k, v in params.items()))
                   if method == "GET" else json.dumps(params, separators=(",", ":")))
        signature = hmac.new(self.api_secret.encode(),
                             (timestamp + self.api_key + RECV_WINDOW + payload).encode(),
                             "sha256").hexdigest()
        headers = {"X-BAPI-API-KEY": self.api_key, "X-BAPI-TIMESTAMP": timestamp,
                   "X-BAPI-RECV-WINDOW": RECV_WINDOW, "X-BAPI-SIGN": signature,
                   "Content-Type": "application/json"}
        url = DEMO_BASE_URL + path
        resp = (self.session.get(url, params=params, headers=headers, timeout=20)
                if method == "GET" else
                self.session.post(url, json=params, headers=headers, timeout=20))
        resp.raise_for_status()
        body = resp.json()
        if body.get("retCode") != 0:
            raise RuntimeError(f"BYBIT_DEMO_API_REJECTED_{body.get('retCode')}_{body.get('retMsg','')[:120]}")
        return body.get("result") or {}


def floor_step(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def _run() -> int:
    report: dict = {
        "environment": "Bybit Demo (api-demo.bybit.com) — no real money",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "symbol": SYMBOL,
        "order_placed": False,
    }
    client = BybitDemo()
    try:
        # 1) Connection proof: demo wallet balance.
        wallet = client.request("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED"})
        accounts = wallet.get("list") or []
        report["connected"] = True
        report["demo_available_balance_usdt"] = (
            str(accounts[0].get("totalAvailableBalance", "")) if accounts else "")

        # 2) Copy-trading learning from demo closed PnL.
        closed = client.request("GET", "/v5/position/closed-pnl",
                                {"category": "linear", "limit": 50})
        pnls = []
        for item in closed.get("list") or []:
            try:
                pnls.append(Decimal(str(item.get("closedPnl", "0"))))
            except Exception:
                pass
        report["copy_trading_learning"] = learn_multiplier(pnls)
        multiplier = Decimal(report["copy_trading_learning"]["multiplier"])

        # 3) Existing position? Report it as evidence, do not stack.
        positions = client.request("GET", "/v5/position/list",
                                   {"category": "linear", "symbol": SYMBOL})
        open_positions = [p for p in (positions.get("list") or [])
                          if Decimal(str(p.get("size", "0"))) > 0]
        report["open_positions"] = [
            {"symbol": p.get("symbol"), "side": p.get("side"), "size": p.get("size"),
             "avg_price": p.get("avgPrice"), "unrealised_pnl": p.get("unrealisedPnl")}
            for p in open_positions]
        if open_positions:
            report["status"] = "DEMO_POSITION_ALREADY_OPEN_NO_NEW_ORDER"
            return finish(report)

        # 3b) TradingAgents multi-agent gate (public data, no LLM key).
        try:
            from multi_agent import decide as multi_agent_decide
        except ImportError:  # main branch layout: scripts/multi_agent.py
            import sys
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from multi_agent import decide as multi_agent_decide
        base_symbol = SYMBOL[:-4] if SYMBOL.endswith("USDT") else SYMBOL
        decision = multi_agent_decide(base_symbol)
        report["multi_agent"] = decision
        if decision["decision"] not in ("LONG", "SHORT") or not decision["risk_approved"]:
            report["status"] = "MULTI_AGENT_NO_TRADE_NO_ORDER"
            return finish(report)
        side = "Buy" if decision["decision"] == "LONG" else "Sell"
        report["multi_agent_side"] = side

        # 3c) Force 1x leverage on the demo account; veto if it fails.
        try:
            client.request("POST", "/v5/position/set-leverage",
                           {"category": "linear", "symbol": SYMBOL,
                            "buyLeverage": "1", "sellLeverage": "1"})
            report["leverage_set"] = "1x"
        except Exception as exc:
            if "110043" in str(exc) or "not modified" in str(exc).lower():
                report["leverage_set"] = "1x (already set)"
            else:
                report["status"] = "LEVERAGE_1X_NOT_CONFIRMED_NO_ORDER"
                report["error"] = f"{type(exc).__name__}: {exc}"[:200]
                return finish(report)

        # 4) Instrument + price, size from learned multiplier (capped).
        instrument = client.request("GET", "/v5/market/instruments-info",
                                    {"category": "linear", "symbol": SYMBOL})
        items = instrument.get("list") or []
        if not items or items[0].get("status") != "Trading":
            report["status"] = "SYMBOL_NOT_TRADING_ON_DEMO"
            return finish(report)
        lot = items[0].get("lotSizeFilter") or {}
        tick = Decimal(str((items[0].get("priceFilter") or {}).get("tickSize", "0.01")))
        step = Decimal(str(lot.get("qtyStep", "0.001")))
        min_qty = Decimal(str(lot.get("minOrderQty", "0.001")))
        ticker = client.request("GET", "/v5/market/tickers",
                                {"category": "linear", "symbol": SYMBOL})
        price = Decimal(str((ticker.get("list") or [{}])[0].get("lastPrice", "0")))
        if price <= 0:
            report["status"] = "NO_DEMO_PRICE"
            return finish(report)
        notional = BASE_NOTIONAL_USDT * multiplier
        qty = max(min_qty, floor_step(notional / price, step))
        report["reference_price"] = str(price)
        report["planned_qty"] = str(qty)
        report["planned_notional_usdt"] = str(qty * price)

        # 5) Tiny guarded demo market buy with TP/SL. Idempotent link id per day+symbol.
        link_id = "noor-agents-" + hashlib.sha256(
            f"{SYMBOL}-{side}-{datetime.now(timezone.utc).date()}".encode()).hexdigest()[:24]
        direction = 1 if side == "Buy" else -1
        order = {
            "category": "linear", "symbol": SYMBOL, "side": side,
            "orderType": "Market", "qty": str(qty), "timeInForce": "IOC",
            "positionIdx": 0, "orderLinkId": link_id,
            "tpslMode": "Full",
            "takeProfit": str(floor_step(price * (1 + direction * TAKE_PROFIT_PCT), tick)),
            "stopLoss": str(floor_step(price * (1 - direction * STOP_LOSS_PCT), tick)),
            "tpTriggerBy": "MarkPrice", "slTriggerBy": "MarkPrice",
            "tpOrderType": "Market", "slOrderType": "Market",
        }
        result = client.request("POST", "/v5/order/create", order)
        order_id = result.get("orderId")
        report["order_id"] = order_id
        report["order_link_id"] = link_id
        report["order_placed"] = bool(order_id)

        # 6) Fill evidence.
        if order_id:
            time.sleep(2)
            realtime = client.request("GET", "/v5/order/realtime",
                                      {"category": "linear", "symbol": SYMBOL,
                                       "orderId": order_id})
            orders = realtime.get("list") or []
            if orders:
                o = orders[0]
                report["order_status"] = o.get("orderStatus")
                report["executed_qty"] = o.get("cumExecQty")
                report["avg_price"] = o.get("avgPrice")
            executions = client.request("GET", "/v5/execution/list",
                                        {"category": "linear", "symbol": SYMBOL,
                                         "orderId": order_id})
            report["executions"] = [
                {"exec_qty": e.get("execQty"), "exec_price": e.get("execPrice"),
                 "exec_fee": e.get("execFee"), "exec_time": e.get("execTime")}
                for e in (executions.get("list") or [])]
        report["status"] = "DEMO_ORDER_SUBMITTED" if order_id else "ORDER_ID_MISSING"
    except Exception as exc:  # evidence, never fake success
        report["connected"] = report.get("connected", False)
        report["status"] = "FAILED"
        report["error"] = f"{type(exc).__name__}: {exc}"[:300]
    return finish(report)


def finish(report: dict) -> int:
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                           encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    output = os.getenv("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as fh:
            fh.write(f"order_placed={str(report.get('order_placed', False)).lower()}\n")
            fh.write(f"status={report.get('status', '')}\n")
    return 0 if report.get("status") != "FAILED" else 1


if __name__ == "__main__":
    raise SystemExit(main())


def main() -> int:
    """Motor2 expiring lease: stale lease cleared only if demo account
    verified flat with zero open orders (Iman 2027-01-01: سفارش نیست)."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from motor2_lease import Motor2Lease, LeaseHeld
    client = BybitDemo()
    def verify_flat():
        pos = client.request("GET", "/v5/position/list", {"category": "linear", "symbol": SYMBOL})
        open_pos = [p for p in (pos.get("list") or []) if Decimal(str(p.get("size", "0"))) > 0]
        ords = client.request("GET", "/v5/order/realtime", {"category": "linear", "symbol": SYMBOL})
        return {"open_positions": len(open_pos),
                "open_orders": len(ords.get("list") or []),
                "unresolved_intents": 0}
    lease = Motor2Lease(LEASE_PATH)
    try:
        lease.acquire(verify_flat=verify_flat)
    except LeaseHeld as exc:
        return finish({"environment": "Bybit Demo", "order_placed": False,
                       "status": str(exc)})
    try:
        return _run()
    finally:
        lease.release()
