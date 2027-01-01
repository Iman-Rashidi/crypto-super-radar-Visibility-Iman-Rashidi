"""Mega Hunter: sub-one-cent token radar scoring (paper/analysis only).

Written 2027-01-01 at Iman's order («کاری کن که مگا هانتر بشه»).
Identity is always chain + contract address, never ticker alone.
Price under one cent is only the entry door; valuation is market cap / FDV /
liquidity / unlocks. Hard rejects override any score. EVM candidates are
fail-closed when contract safety is unproven. This module never places
orders and never reads secrets; spot tokens are paper-basket only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

MAX_PRICE_USD = 0.01
MIN_LIQUIDITY_USD = 50_000
MAX_SELL_TAX_PCT = 5.0
MAX_TOP10_HOLDER_PCT = 60.0
WATCH_SCORE = 65
SERIOUS_SCORE = 75


@dataclass
class Candidate:
    chain: str
    contract: str
    symbol: str = ""
    price_usd: Optional[float] = None
    market_cap_usd: Optional[float] = None
    fdv_usd: Optional[float] = None
    liquidity_usd: Optional[float] = None
    volume_24h_usd: Optional[float] = None
    holders: Optional[int] = None
    top10_holder_pct: Optional[float] = None
    sell_tax_pct: Optional[float] = None
    honeypot: Optional[bool] = None
    mint_active: Optional[bool] = None
    freeze_active: Optional[bool] = None
    safety_proven: bool = False          # independent contract check passed
    team_known: bool = False
    unlock_30d_pct_supply: Optional[float] = None
    product_score: float = 0.0           # 0..20 judged: product/team/utility
    whale_accumulation: float = 0.0      # 0..1 signal strength
    chart_score: float = 0.0             # 0..10 base/breakout, not mid-pump
    catalyst_score: float = 0.0          # 0..10 news/catalyst
    wash_volume_suspected: bool = False
    source: str = ""
    observed_at_utc: str = ""

    @property
    def identity(self) -> str:
        return f"{self.chain.lower()}:{self.contract.lower()}"


def hard_rejects(c: Candidate) -> list[str]:
    """Rejects that override any score. Missing safety data fails closed."""
    out: list[str] = []
    if not c.chain or not c.contract:
        out.append("NO_CHAIN_CONTRACT_IDENTITY")
    if c.price_usd is None or c.price_usd <= 0:
        out.append("NO_PRICE")
    elif c.price_usd >= MAX_PRICE_USD:
        out.append("PRICE_NOT_SUB_CENT")
    if c.honeypot:
        out.append("HONEYPOT")
    if c.sell_tax_pct is not None and c.sell_tax_pct > MAX_SELL_TAX_PCT:
        out.append("SELL_TAX_OVER_5PCT")
    if c.mint_active:
        out.append("MINT_ACTIVE")
    if c.freeze_active:
        out.append("FREEZE_ACTIVE")
    if c.liquidity_usd is None or c.liquidity_usd < MIN_LIQUIDITY_USD:
        out.append("THIN_OR_UNKNOWN_LIQUIDITY")
    if c.top10_holder_pct is not None and c.top10_holder_pct > MAX_TOP10_HOLDER_PCT:
        out.append("HOLDER_CONCENTRATION")
    if (not c.team_known) and (c.unlock_30d_pct_supply or 0) > 5:
        out.append("ANON_TEAM_HEAVY_UNLOCK")
    if c.wash_volume_suspected:
        out.append("WASH_VOLUME")
    # EVM (and any chain) without proven contract safety: fail closed.
    if not c.safety_proven:
        out.append("SAFETY_UNPROVEN_FAIL_CLOSED")
    return out


def score(c: Candidate) -> dict[str, Any]:
    """Score /100: safety+liquidity 25, valuation/unlock 20, product 20,
    flow/holders/whales 15, chart 10, catalyst 10."""
    parts: dict[str, float] = {}
    liq = c.liquidity_usd or 0
    parts["safety_liquidity"] = (15 if c.safety_proven else 0) + min(10, liq / 50_000)
    mc = c.market_cap_usd or c.fdv_usd or 0
    # Sweet spot: small but real valuation; huge FDV vs liquidity is penalised.
    val = 0.0
    if 1_000_000 <= mc <= 200_000_000:
        val += 12
    elif mc > 0:
        val += 5
    unlock = c.unlock_30d_pct_supply
    val += 8 if (unlock is not None and unlock <= 2) else (4 if unlock is not None and unlock <= 5 else 0)
    parts["valuation_unlock"] = min(20, val)
    parts["product_team"] = max(0.0, min(20.0, c.product_score))
    flow = 0.0
    if mc > 0 and c.volume_24h_usd:
        flow += min(6, (c.volume_24h_usd / mc) * 30)
    if c.holders:
        flow += min(4, c.holders / 5_000)
    flow += max(0.0, min(1.0, c.whale_accumulation)) * 5
    parts["flow_holders_whales"] = min(15, flow)
    parts["chart_timing"] = max(0.0, min(10.0, c.chart_score))
    parts["news_catalyst"] = max(0.0, min(10.0, c.catalyst_score))
    total = round(sum(parts.values()), 1)
    rejects = hard_rejects(c)
    if rejects:
        verdict = "REJECT"
    elif total > SERIOUS_SCORE:
        verdict = "SERIOUS_CANDIDATE"
    elif total >= WATCH_SCORE:
        verdict = "WATCH"
    else:
        verdict = "REJECT_LOW_SCORE"
    return {"identity": c.identity, "symbol": c.symbol, "score": total,
            "parts": {k: round(v, 1) for k, v in parts.items()},
            "hard_rejects": rejects, "verdict": verdict,
            "telegram_worthy": verdict == "SERIOUS_CANDIDATE",
            "decision": {"SERIOUS_CANDIDATE": "PAPER_BASKET", "WATCH": "WATCH"}.get(verdict, "REJECT")}


def snapshot_record(c: Candidate, result: Mapping[str, Any]) -> dict[str, Any]:
    """Point-in-time snapshot so future backtests are honest (losers too)."""
    return {"observed_at_utc": c.observed_at_utc or datetime.now(timezone.utc).isoformat(),
            "identity": c.identity, "chain": c.chain, "contract": c.contract,
            "symbol": c.symbol, "price_usd": c.price_usd,
            "market_cap_usd": c.market_cap_usd, "fdv_usd": c.fdv_usd,
            "liquidity_usd": c.liquidity_usd, "volume_24h_usd": c.volume_24h_usd,
            "score": result.get("score"), "verdict": result.get("verdict"),
            "hard_rejects": list(result.get("hard_rejects") or []),
            "decision": result.get("decision"), "source": c.source}


@dataclass
class PaperPosition:
    identity: str
    entry_price: float
    entry_at_utc: str
    size_usd: float = 100.0
    remaining_pct: float = 100.0
    realised_usd: float = 0.0
    events: list[str] = field(default_factory=list)


def paper_basket_step(pos: PaperPosition, price: float) -> PaperPosition:
    """Staged profit-lock: 2x principal out, 5x/10x partials, trailing rest.
    Paper only; no order is ever placed."""
    if pos.entry_price <= 0 or price <= 0 or pos.remaining_pct <= 0:
        return pos
    multiple = price / pos.entry_price
    rules = [(10.0, 25.0, "10X_PARTIAL"), (5.0, 25.0, "5X_PARTIAL"), (2.0, 50.0, "2X_PRINCIPAL_OUT")]
    for trigger, sell_pct, label in rules:
        if multiple >= trigger and label not in pos.events:
            sell = min(pos.remaining_pct, sell_pct)
            pos.realised_usd += pos.size_usd * (sell / 100.0) * multiple
            pos.remaining_pct -= sell
            pos.events.append(label)
    return pos


def hunter_analyze(c: Candidate, result: Mapping[str, Any]) -> dict[str, Any]:
    """Hunter Analyzer: deep check of every serious candidate (score >= 65).

    Mega Hunter finds; Hunter Analyzer decides. No candidate enters the
    paper basket on hunter score alone. Output verdict is one of
    REJECT / WATCH / PAPER_BASKET_CANDIDATE with reasons and invalidation
    conditions. Analysis only — never a buy recommendation.
    """
    reasons: list[str] = []
    invalidation: list[str] = []
    if result.get("hard_rejects"):
        return {"stage": "HUNTER_ANALYZER", "verdict": "REJECT",
                "reasons": [f"hard reject: {r}" for r in result["hard_rejects"]],
                "invalidation": ["safety/liquidity proof must change first"]}
    if (result.get("score") or 0) < WATCH_SCORE:
        return {"stage": "HUNTER_ANALYZER", "verdict": "REJECT",
                "reasons": ["hunter score below 65"], "invalidation": []}
    # Fundamentals / tokenomics
    if c.product_score >= 12:
        reasons.append("product/team evidence present")
    else:
        reasons.append("product/team evidence weak")
        invalidation.append("no verifiable product or team")
    if c.unlock_30d_pct_supply is not None and c.unlock_30d_pct_supply > 5:
        reasons.append("heavy unlock within 30d")
        invalidation.append("unlock over 5% of supply within 30 days")
    # Liquidity depth / sell feasibility
    liq = c.liquidity_usd or 0
    mc = c.market_cap_usd or c.fdv_usd or 0
    if liq >= 250_000 and (mc == 0 or liq / mc >= 0.02):
        reasons.append("liquidity depth allows paper-size exit")
    else:
        reasons.append("liquidity thin versus valuation; exit feasibility unproven")
        invalidation.append("liquidity below 250k or under 2% of market cap")
    # Holders / whales
    if c.top10_holder_pct is not None and c.top10_holder_pct > 45:
        reasons.append("top-10 holders concentrated")
        invalidation.append("top-10 holder share above 45%")
    if c.whale_accumulation >= 0.5:
        reasons.append("whale accumulation signal present")
    # Chart timing: base/breakout, not mid-pump
    if c.chart_score >= 6:
        reasons.append("chart base/breakout timing acceptable")
    else:
        reasons.append("chart timing weak or mid-pump chasing risk")
        invalidation.append("entry would chase an extended move")
    if c.catalyst_score >= 5:
        reasons.append("news/catalyst present")
    blocking = [i for i in invalidation if "unlock" in i or "liquidity" in i]
    if blocking:
        verdict = "WATCH"
    elif (result.get("score") or 0) > SERIOUS_SCORE and not invalidation:
        verdict = "PAPER_BASKET_CANDIDATE"
    else:
        verdict = "WATCH"
    return {"stage": "HUNTER_ANALYZER", "verdict": verdict,
            "reasons": reasons, "invalidation": invalidation,
            "note_fa": "تحلیل است، توصیه خرید نیست؛ آدرس درست یعنی امن نیست."}
