"""Long-term learning memory + lightweight neural network (shadow-first).

Honest scope: this module records every decision append-only and trains a
small pure-Python MLP (one hidden layer) ONLY on point-in-time features.
It never places orders, never holds secrets, and cannot influence entries
until the promotion gate passes out-of-sample. Motor 1 and Motor 2 data
are kept strictly separate: a dataset is built for exactly one motor.
Demo/paper/testnet only; protective exits are never blocked by this layer.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = "learning-memory-v1"
MODEL_VERSION = "csr-deep-mlp-shadow-v1"
MOTORS = ("motor1", "motor2")
FEATURES = (
    "rule_score", "trend_score", "pullback_score", "trigger_score",
    "volume_score", "rsi", "adx", "ema_distance_pct", "spread_bps",
    "funding_pct", "volatility_pct", "hour_sin", "hour_cos",
)
# Promotion thresholds: deliberately stricter than the 100-closed-trade
# evidence gate, because a neural net overfits small samples easily.
MIN_LABELED_TOTAL = 300
MIN_TEST_TOTAL = 60
MIN_TEST_PER_CLASS = 30
MAX_CALIBRATION_ECE = 0.10


class LearningMemoryError(ValueError):
    pass


def _parse_ts(value: str) -> datetime:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise LearningMemoryError(f"invalid timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


@dataclass(frozen=True)
class DecisionRecord:
    decision_id: str
    motor: str  # motor1 | motor2 -- never mixed in one dataset
    decided_at: str  # ISO-8601 UTC
    symbol: str
    chain: str = ""
    contract: str = ""
    direction: str = "NONE"  # LONG | SHORT | NONE (NO_TRADE)
    features: Mapping[str, float] = field(default_factory=dict)
    features_at: str = ""  # when features were observed; must be <= decided_at
    score_breakdown: Mapping[str, float] = field(default_factory=dict)
    colleague_verdicts: Mapping[str, str] = field(default_factory=dict)
    gate_result: str = "NO_TRADE"
    engine_version: str = ""
    policy_version: str = ""

    def validate(self) -> None:
        if self.motor not in MOTORS:
            raise LearningMemoryError(f"motor must be one of {MOTORS}")
        if not self.decision_id or not self.symbol:
            raise LearningMemoryError("decision_id and symbol are required")
        decided = _parse_ts(self.decided_at)
        if self.features_at and _parse_ts(self.features_at) > decided:
            raise LearningMemoryError("leakage: features observed after decision")
        for name, value in self.features.items():
            if name not in FEATURES:
                raise LearningMemoryError(f"unknown feature: {name}")
            if isinstance(value, bool) or not math.isfinite(float(value)):
                raise LearningMemoryError(f"feature {name} must be finite")


@dataclass(frozen=True)
class OutcomeRecord:
    decision_id: str
    closed_at: str
    net_pnl_usd: float  # after fees/funding/slippage where known
    r_multiple: float
    entry_price: float | None = None
    exit_price: float | None = None
    fees_usd: float | None = None
    funding_usd: float | None = None
    slippage_bps: float | None = None
    shadow: bool = False  # veto / NO_TRADE counterfactual outcome

    @property
    def label(self) -> int:
        return 1 if self.net_pnl_usd > 0 else 0


class LearningLedger:
    """Append-only JSONL ledger with a hash chain (tamper-evident).

    Decisions and outcomes are separate appended events; an outcome never
    rewrites its decision. Export = the JSONL file itself.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _last_hash(self) -> str:
        if not self.path.exists():
            return "GENESIS"
        last = ""
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                last = line
        return json.loads(last)["event_hash"] if last else "GENESIS"

    def _append(self, kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        event = {
            "schema": SCHEMA_VERSION, "kind": kind,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "prev_hash": self._last_hash(), "payload": dict(payload),
        }
        canonical = json.dumps(event, sort_keys=True, ensure_ascii=False)
        event["event_hash"] = hashlib.sha256(canonical.encode()).hexdigest()
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, sort_keys=True, ensure_ascii=False) + "\n")
        return event

    def record_decision(self, record: DecisionRecord) -> dict[str, Any]:
        record.validate()
        return self._append("decision", {
            "decision_id": record.decision_id, "motor": record.motor,
            "decided_at": record.decided_at, "symbol": record.symbol,
            "chain": record.chain, "contract": record.contract,
            "direction": record.direction, "features": dict(record.features),
            "features_at": record.features_at,
            "score_breakdown": dict(record.score_breakdown),
            "colleague_verdicts": dict(record.colleague_verdicts),
            "gate_result": record.gate_result,
            "engine_version": record.engine_version,
            "policy_version": record.policy_version,
        })

    def record_outcome(self, outcome: OutcomeRecord) -> dict[str, Any]:
        _parse_ts(outcome.closed_at)
        if not math.isfinite(outcome.net_pnl_usd):
            raise LearningMemoryError("net_pnl_usd must be finite")
        return self._append("outcome", {
            "decision_id": outcome.decision_id, "closed_at": outcome.closed_at,
            "net_pnl_usd": outcome.net_pnl_usd, "r_multiple": outcome.r_multiple,
            "entry_price": outcome.entry_price, "exit_price": outcome.exit_price,
            "fees_usd": outcome.fees_usd, "funding_usd": outcome.funding_usd,
            "slippage_bps": outcome.slippage_bps, "shadow": outcome.shadow,
        })

    def events(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return [json.loads(line) for line in
                self.path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def verify_chain(self) -> bool:
        prev = "GENESIS"
        for event in self.events():
            if event.get("prev_hash") != prev:
                return False
            body = {k: v for k, v in event.items() if k != "event_hash"}
            digest = hashlib.sha256(
                json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()
            if digest != event.get("event_hash"):
                return False
            prev = event["event_hash"]
        return True

    def dataset(self, motor: str) -> list[dict[str, Any]]:
        """Labeled rows for ONE motor, chronological, leakage-guarded."""
        if motor not in MOTORS:
            raise LearningMemoryError(f"motor must be one of {MOTORS}")
        decisions, outcomes = {}, {}
        for event in self.events():
            payload = event["payload"]
            if event["kind"] == "decision":
                decisions[payload["decision_id"]] = payload
            elif event["kind"] == "outcome":
                outcomes[payload["decision_id"]] = payload
        rows = []
        for decision_id, decision in decisions.items():
            if decision["motor"] != motor or decision_id not in outcomes:
                continue
            outcome = outcomes[decision_id]
            if _parse_ts(outcome["closed_at"]) < _parse_ts(decision["decided_at"]):
                raise LearningMemoryError("leakage: outcome closed before decision")
            if decision.get("features_at") and _parse_ts(decision["features_at"]) > _parse_ts(decision["decided_at"]):
                raise LearningMemoryError("leakage: features after decision")
            features = decision.get("features") or {}
            if any(name not in features for name in FEATURES):
                continue  # incomplete feature rows are not trainable
            rows.append({
                "decision_id": decision_id, "decided_at": decision["decided_at"],
                "x": [float(features[name]) for name in FEATURES],
                "rule_score": float(features["rule_score"]),
                "label": 1 if outcome["net_pnl_usd"] > 0 else 0,
                "net_pnl_usd": float(outcome["net_pnl_usd"]),
                "shadow": bool(outcome.get("shadow")),
            })
        return sorted(rows, key=lambda r: r["decided_at"])


class MLP:
    """Deep MLP: input -> 24 -> 12 -> 6 (tanh) -> sigmoid.

    Pure-Python CPU training with Adam, L2 weight decay and optional
    validation early stopping. No paid infra, no external ML dependency.
    Output = probability that the trade closes with net PnL > 0.
    Loss = binary cross-entropy. Shadow/advisory until promotion gate.
    """

    HIDDEN = (24, 12, 6)

    def __init__(self, n_in: int = len(FEATURES), hidden: tuple[int, ...] = HIDDEN, seed: int = 42):
        rng = random.Random(seed)
        sizes = [n_in, *hidden, 1]
        self.weights: list[list[list[float]]] = []
        self.biases: list[list[float]] = []
        for fan_in, fan_out in zip(sizes, sizes[1:]):
            scale = math.sqrt(2.0 / max(1, fan_in))
            self.weights.append([[rng.gauss(0, scale) for _ in range(fan_in)]
                                 for _ in range(fan_out)])
            self.biases.append([0.0] * fan_out)
        self.mean = [0.0] * n_in
        self.std = [1.0] * n_in
        self.hidden = tuple(hidden)
        self.n_in = n_in

    # Backwards-compatible views used by older tests/docs.
    @property
    def w1(self): return self.weights[0]
    @property
    def b1(self): return self.biases[0]
    @property
    def w2(self): return [row[0] for row in self.weights[-1]] if False else self.weights[-1][0]
    @property
    def b2(self): return self.biases[-1][0]

    def _forward(self, x: Sequence[float]):
        acts = [[(float(v) - m) / s for v, m, s in zip(x, self.mean, self.std)]]
        for li, (w, b) in enumerate(zip(self.weights, self.biases)):
            out = []
            for row, bias in zip(w, b):
                z = sum(wi * ai for wi, ai in zip(row, acts[-1])) + bias
                out.append(1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))
                           if li == len(self.weights) - 1 else math.tanh(z))
            acts.append(out)
        return acts, acts[-1][0]

    def predict(self, x: Sequence[float]) -> float:
        return self._forward(x)[1]

    def _loss(self, rows) -> float:
        eps = 1e-9
        return -sum(r["label"] * math.log(max(eps, self.predict(r["x"])))
                    + (1 - r["label"]) * math.log(max(eps, 1 - self.predict(r["x"])))
                    for r in rows) / max(1, len(rows))

    def fit(self, rows: Sequence[Mapping[str, Any]], *, epochs: int = 120,
            lr: float = 0.01, l2: float = 1e-4,
            validation: Sequence[Mapping[str, Any]] | None = None,
            patience: int = 30) -> dict[str, Any]:
        if not rows:
            raise LearningMemoryError("no training rows")
        n_in = self.n_in
        self.mean = [sum(r["x"][i] for r in rows) / len(rows) for i in range(n_in)]
        self.std = []
        for i in range(n_in):
            var = sum((r["x"][i] - self.mean[i]) ** 2 for r in rows) / len(rows)
            self.std.append(math.sqrt(var) or 1.0)
        # Adam state
        m_w = [[[0.0] * len(row) for row in layer] for layer in self.weights]
        v_w = [[[0.0] * len(row) for row in layer] for layer in self.weights]
        m_b = [[0.0] * len(b) for b in self.biases]
        v_b = [[0.0] * len(b) for b in self.biases]
        step = 0
        best_val, best_state, bad_epochs = float("inf"), None, 0
        rng = random.Random(7)
        order = list(range(len(rows)))
        for epoch in range(epochs):
            rng.shuffle(order)
            for idx in order:
                row = rows[idx]
                acts, p = self._forward(row["x"])
                delta = [p - float(row["label"])]
                step += 1
                for li in range(len(self.weights) - 1, -1, -1):
                    grad_w = [[delta[j] * a + l2 * self.weights[li][j][i]
                               for i, a in enumerate(acts[li])]
                              for j in range(len(delta))]
                    grad_b = list(delta)
                    if li > 0:
                        delta = [sum(self.weights[li][j][i] * delta[j]
                                     for j in range(len(delta)))
                                 * (1 - acts[li][i] ** 2)
                                 for i in range(len(acts[li]))]
                    for j in range(len(grad_w)):
                        for i in range(len(grad_w[j])):
                            g = grad_w[j][i]
                            m_w[li][j][i] = 0.9 * m_w[li][j][i] + 0.1 * g
                            v_w[li][j][i] = 0.999 * v_w[li][j][i] + 0.001 * g * g
                            m_hat = m_w[li][j][i] / (1 - 0.9 ** step)
                            v_hat = v_w[li][j][i] / (1 - 0.999 ** step)
                            self.weights[li][j][i] -= lr * m_hat / (math.sqrt(v_hat) + 1e-8)
                        g = grad_b[j]
                        m_b[li][j] = 0.9 * m_b[li][j] + 0.1 * g
                        v_b[li][j] = 0.999 * v_b[li][j] + 0.001 * g * g
                        self.biases[li][j] -= lr * (m_b[li][j] / (1 - 0.9 ** step)) / \
                            (math.sqrt(v_b[li][j] / (1 - 0.999 ** step)) + 1e-8)
            if validation:
                val = self._loss(validation)
                if val < best_val - 1e-6:
                    best_val, bad_epochs = val, 0
                    best_state = json.loads(json.dumps(
                        {"weights": self.weights, "biases": self.biases}))
                else:
                    bad_epochs += 1
                    if bad_epochs >= patience:
                        break
        if best_state:
            self.weights, self.biases = best_state["weights"], best_state["biases"]
        return {"epochs_run": epoch + 1, "best_validation_loss": best_val if validation else None}

    def to_dict(self) -> dict[str, Any]:
        return {"model_version": MODEL_VERSION, "architecture": "deep_mlp",
                "hidden_layers": list(self.hidden), "activation": "tanh",
                "optimizer": "adam", "loss": "binary_cross_entropy",
                "features": list(FEATURES) if self.n_in == len(FEATURES) else self.n_in,
                "weights": self.weights, "biases": self.biases,
                "mean": self.mean, "std": self.std}


def sequence_rows(rows: Sequence[Mapping[str, Any]], window: int = 4) -> list[dict[str, Any]]:
    """Temporal model input: flatten the last `window` feature vectors.

    Row i uses features of rows i-window+1..i (all observed at or before
    decision i) and the label/outcome of row i. Point-in-time safe.
    """
    rows = sorted(rows, key=lambda r: r["decided_at"])
    out = []
    for i in range(window - 1, len(rows)):
        x: list[float] = []
        for j in range(i - window + 1, i + 1):
            x.extend(rows[j]["x"])
        out.append({**rows[i], "x": x, "window": window})
    return out


def _auc(rows: Sequence[Mapping[str, Any]], scores: Sequence[float]) -> float | None:
    pos = [s for r, s in zip(rows, scores) if r["label"] == 1]
    neg = [s for r, s in zip(rows, scores) if r["label"] == 0]
    if not pos or not neg:
        return None
    wins = sum(1.0 if p > n else 0.5 if p == n else 0.0 for p in pos for n in neg)
    return wins / (len(pos) * len(neg))


def _expectancy_pf(rows: Sequence[Mapping[str, Any]],
                   keep: Sequence[bool]) -> tuple[float, float]:
    pnls = [float(r["net_pnl_usd"]) for r, k in zip(rows, keep) if k]
    if not pnls:
        return 0.0, 0.0
    gross_win = sum(p for p in pnls if p > 0)
    gross_loss = -sum(p for p in pnls if p < 0)
    pf = gross_win / gross_loss if gross_loss > 0 else (float("inf") if gross_win else 0.0)
    return sum(pnls) / len(pnls), pf


def _ece(rows: Sequence[Mapping[str, Any]], probs: Sequence[float], bins: int = 5) -> float:
    total, error = len(rows), 0.0
    for b in range(bins):
        idx = [i for i, p in enumerate(probs) if b / bins <= p < (b + 1) / bins
               or (b == bins - 1 and p == 1.0)]
        if idx:
            error += len(idx) / total * abs(
                sum(probs[i] for i in idx) / len(idx)
                - sum(rows[i]["label"] for i in idx) / len(idx))
    return error


def train_and_evaluate(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Time split 60/20/20. Returns honest metrics + promotion verdict."""
    rows = sorted(rows, key=lambda r: r["decided_at"])
    n = len(rows)
    result: dict[str, Any] = {
        "model_version": MODEL_VERSION, "labeled_total": n,
        "status": "SHADOW_ONLY", "promoted": False,
        "min_labeled_total": MIN_LABELED_TOTAL,
    }
    if n < 30:
        result["reason"] = f"insufficient labeled rows: {n} < 30 for any split"
        return result
    cut1, cut2 = int(n * 0.6), int(n * 0.8)
    train, valid, test = rows[:cut1], rows[cut1:cut2], rows[cut2:]
    if len({r["label"] for r in train}) < 2 or len({r["label"] for r in test}) < 2:
        result["reason"] = "single-class train or test split"
        return result
    model = MLP()
    model.fit(train, validation=valid)
    # Threshold chosen on validation only (never on test).
    best_threshold, best_exp = 0.5, float("-inf")
    for t in [i / 20 for i in range(2, 19)]:
        exp, _ = _expectancy_pf(valid, [model.predict(r["x"]) >= t for r in valid])
        if exp > best_exp:
            best_threshold, best_exp = t, exp
    probs = [model.predict(r["x"]) for r in test]
    model_exp, model_pf = _expectancy_pf(test, [p >= best_threshold for p in probs])
    base_exp, base_pf = _expectancy_pf(test, [r["rule_score"] >= 65 for r in test])
    result.update({
        "train": len(train), "validation": len(valid), "test": len(test),
        "test_positives": sum(r["label"] for r in test),
        "test_negatives": len(test) - sum(r["label"] for r in test),
        "threshold_from_validation": best_threshold,
        "model_auc": _auc(test, probs),
        "baseline_auc": _auc(test, [r["rule_score"] for r in test]),
        "model_expectancy_usd": model_exp, "model_profit_factor": model_pf,
        "baseline_expectancy_usd": base_exp, "baseline_profit_factor": base_pf,
        "calibration_ece": _ece(test, probs),
        "model": model.to_dict(),
    })
    result["promoted"] = promotion_gate(result)
    result["status"] = "ADVISORY_SCORED_INPUT" if result["promoted"] else "SHADOW_ONLY"
    if not result["promoted"]:
        result["reason"] = "promotion gate not passed; stays shadow/advisory"
    return result


def promotion_gate(metrics: Mapping[str, Any], *, rollback: bool = False) -> bool:
    """Model may only become one scored input inside existing risk gates."""
    if rollback:
        return False
    return bool(
        metrics.get("labeled_total", 0) >= MIN_LABELED_TOTAL
        and metrics.get("test", 0) >= MIN_TEST_TOTAL
        and metrics.get("test_positives", 0) >= MIN_TEST_PER_CLASS
        and metrics.get("test_negatives", 0) >= MIN_TEST_PER_CLASS
        and metrics.get("model_expectancy_usd", 0) > metrics.get("baseline_expectancy_usd", 0)
        and metrics.get("model_expectancy_usd", 0) > 0
        and metrics.get("model_profit_factor", 0) > metrics.get("baseline_profit_factor", 0)
        and metrics.get("model_profit_factor", 0) >= 1.2
        and metrics.get("calibration_ece", 1) <= MAX_CALIBRATION_ECE
    )


def drift_psi(reference: Sequence[float], current: Sequence[float], bins: int = 5) -> float:
    """Population Stability Index for one feature; >0.25 = major drift."""
    if not reference or not current:
        return 0.0
    lo, hi = min(reference), max(reference)
    if hi == lo:
        return 0.0
    width = (hi - lo) / bins
    psi = 0.0
    for b in range(bins):
        a = sum(1 for v in reference if lo + b * width <= v < lo + (b + 1) * width
                or (b == bins - 1 and v == hi)) / len(reference)
        c = sum(1 for v in current if lo + b * width <= v < lo + (b + 1) * width
                or (b == bins - 1 and v == hi)) / len(current)
        a, c = max(a, 1e-4), max(c, 1e-4)
        psi += (c - a) * math.log(c / a)
    return psi
