"""Mega Hunter / Hunter Analyzer deep learning -- SEPARATE from trading models.

Distinct dataset, ledger and model registry from Motor 1 trading and
Motor 2 copy trading. Hard rejects (honeypot, sell tax > 5%, fake/thin
liquidity, mint/freeze, holder concentration, heavy unlock, wash volume)
are deterministic and can NEVER be overridden by this model. Output is a
calibrated probability of reaching staged paper-basket milestones
(2x/5x/10x before invalidation) with ensemble uncertainty. Shadow/
advisory until the out-of-sample promotion gate passes; even then it is
only one scored input and the Hunter Analyzer verdict is still required.
Paper/demo only; never a buy recommendation.
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from .learning_memory import MLP, LearningLedger, LearningMemoryError, _auc, _ece

HUNTER_MODEL_VERSION = "hunter-deep-mlp-shadow-v1"
HUNTER_FEATURES = (
    "hunter_score", "safety_score", "liquidity_usd_log", "market_cap_usd_log",
    "fdv_ratio", "unlock_30d_pct", "top10_holder_pct", "volume_mcap_ratio",
    "whale_net_flow_pct", "chart_base_score", "catalyst_score",
    "analyzer_score", "age_days_log", "sell_tax_pct",
)
MILESTONES = (2, 5, 10)
MIN_RESOLVED_TOTAL = 200
MIN_TEST_TOTAL = 40
MIN_TEST_PER_CLASS = 15
MAX_CALIBRATION_ECE = 0.10


def hunter_feature_vector(snapshot: Mapping[str, Any]) -> list[float]:
    """Point-in-time features only; identity is chain+contract, not ticker."""
    if not snapshot.get("chain") or not snapshot.get("contract"):
        raise LearningMemoryError("hunter snapshot needs chain + contract identity")
    values = []
    for name in HUNTER_FEATURES:
        raw = snapshot.get(name)
        if raw is None or isinstance(raw, bool) or not math.isfinite(float(raw)):
            raise LearningMemoryError(f"hunter feature {name} missing/non-finite")
        values.append(float(raw))
    return values


def hunter_dataset(ledger: LearningLedger) -> list[dict[str, Any]]:
    """Resolved paper candidates, winners AND losers, chronological.

    Ledger events: kind='decision' payload carries motor='hunter' plus a
    'snapshot' mapping; kind='outcome' payload carries milestones_reached
    (subset of [2,5,10]), max_drawdown_pct and net_pnl_usd.
    """
    decisions, outcomes = {}, {}
    for event in ledger.events():
        payload = event["payload"]
        if event["kind"] == "decision" and payload.get("motor") == "hunter":
            decisions[payload["decision_id"]] = payload
        elif event["kind"] == "outcome":
            outcomes[payload["decision_id"]] = payload
    rows = []
    for decision_id, decision in decisions.items():
        if decision_id not in outcomes:
            continue
        outcome = outcomes[decision_id]
        snapshot = decision.get("snapshot") or {}
        try:
            x = hunter_feature_vector(snapshot)
        except LearningMemoryError:
            continue
        reached = set(outcome.get("milestones_reached") or [])
        rows.append({
            "decision_id": decision_id, "decided_at": decision["decided_at"],
            "x": x, "hunter_score": float(snapshot["hunter_score"]),
            "labels": {m: 1 if m in reached else 0 for m in MILESTONES},
            "label": 1 if 2 in reached else 0,
            "net_pnl_usd": float(outcome.get("net_pnl_usd", 0.0)),
            "max_drawdown_pct": float(outcome.get("max_drawdown_pct", 0.0)),
            "hard_rejected": bool(decision.get("hard_rejected")),
        })
    return sorted(rows, key=lambda r: r["decided_at"])


class HunterDeepModel:
    """Three deep-MLP heads (2x/5x/10x), each a small seed ensemble."""

    def __init__(self, seeds: Sequence[int] = (42, 43, 44)):
        self.heads = {m: [MLP(n_in=len(HUNTER_FEATURES), hidden=(24, 12, 6), seed=s)
                          for s in seeds] for m in MILESTONES}

    def fit(self, rows: Sequence[Mapping[str, Any]],
            validation: Sequence[Mapping[str, Any]] | None = None) -> None:
        for milestone, models in self.heads.items():
            train = [{**r, "label": r["labels"][milestone]} for r in rows]
            valid = ([{**r, "label": r["labels"][milestone]} for r in validation]
                     if validation else None)
            if len({r["label"] for r in train}) < 2:
                continue  # head stays untrained; predict() reports uncertainty
            for model in models:
                model.fit(train, validation=valid)

    def predict(self, snapshot: Mapping[str, Any], *,
                hard_rejected: bool = False) -> dict[str, Any]:
        if hard_rejected:
            return {"verdict": "REJECT_HARD", "model_may_override": False,
                    "probabilities": None,
                    "reason": "deterministic hard reject; model cannot override"}
        x = hunter_feature_vector(snapshot)
        probabilities, uncertainty = {}, {}
        for milestone, models in self.heads.items():
            preds = [m.predict(x) for m in models]
            mean = sum(preds) / len(preds)
            probabilities[f"p_{milestone}x"] = mean
            uncertainty[f"p_{milestone}x"] = math.sqrt(
                sum((p - mean) ** 2 for p in preds) / len(preds))
        return {"verdict": "SHADOW_ADVISORY", "model_may_override": False,
                "probabilities": probabilities, "uncertainty_std": uncertainty,
                "model_version": HUNTER_MODEL_VERSION}


def hunter_promotion_gate(metrics: Mapping[str, Any], *, rollback: bool = False) -> bool:
    if rollback:
        return False
    return bool(
        metrics.get("resolved_total", 0) >= MIN_RESOLVED_TOTAL
        and metrics.get("test", 0) >= MIN_TEST_TOTAL
        and metrics.get("test_positives", 0) >= MIN_TEST_PER_CLASS
        and metrics.get("test_negatives", 0) >= MIN_TEST_PER_CLASS
        and metrics.get("model_auc_2x", 0) > metrics.get("baseline_auc_2x", 0)
        and metrics.get("calibration_ece_2x", 1) <= MAX_CALIBRATION_ECE
    )


def train_and_evaluate_hunter(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    rows = sorted(rows, key=lambda r: r["decided_at"])
    result: dict[str, Any] = {
        "model_version": HUNTER_MODEL_VERSION, "resolved_total": len(rows),
        "status": "SHADOW_ONLY", "promoted": False,
        "min_resolved_total": MIN_RESOLVED_TOTAL,
    }
    if len(rows) < 30:
        result["reason"] = f"insufficient resolved paper candidates: {len(rows)} < 30"
        return result
    cut1, cut2 = int(len(rows) * 0.6), int(len(rows) * 0.8)
    train, valid, test = rows[:cut1], rows[cut1:cut2], rows[cut2:]
    if len({r["labels"][2] for r in train}) < 2 or len({r["labels"][2] for r in test}) < 2:
        result["reason"] = "single-class 2x train or test split"
        return result
    model = HunterDeepModel(seeds=(42,))
    model.fit(train, validation=valid)
    probs = []
    for row in test:
        snap = dict(zip(HUNTER_FEATURES, row["x"]), chain="x", contract="0x0")
        probs.append(model.predict(snap)["probabilities"]["p_2x"])
    test_rows = [{**r, "label": r["labels"][2]} for r in test]
    result.update({
        "train": len(train), "validation": len(valid), "test": len(test),
        "test_positives": sum(r["label"] for r in test_rows),
        "test_negatives": len(test) - sum(r["label"] for r in test_rows),
        "model_auc_2x": _auc(test_rows, probs),
        "baseline_auc_2x": _auc(test_rows, [r["hunter_score"] for r in test]),
        "calibration_ece_2x": _ece(test_rows, probs),
    })
    result["promoted"] = hunter_promotion_gate(result)
    result["status"] = "ADVISORY_SCORED_INPUT" if result["promoted"] else "SHADOW_ONLY"
    if not result["promoted"]:
        result["reason"] = "promotion gate not passed; stays shadow/advisory"
    return result
