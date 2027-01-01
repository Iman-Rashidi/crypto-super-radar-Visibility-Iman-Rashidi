"""GAP-01: experience/signal/client/exchange/position/exit ID linkage.

Standalone repair module for Motor 1 (BloFin Demo, staging 43e137a).
Read-only reconciliation: it connects to no exchange and writes nothing.

At 43e137a the ID chain is scattered and never reconciled as a whole:
- ``blofin_demo_orders``: signal_id, client_order_id, exchange_order_id,
  experience_id, position_id, position_history_id
- ``challenge1_v2_position_exit_state``: position_id, client_order_id,
  exit_order_id
- ``learning_experience_events``: experience_id (+ decision payload signal)
- BloFin history rows: positionId, historyId, instId
- ``alpha_learning`` derives ``alpha:<cycle>:<symbol>`` experience IDs that
  may never appear on an order row (``NO_LINKED_EXPERIENCE``).

This module takes partial observations from any of those sources (snake_case
or BloFin camelCase), merges records that share an ID (union-find), and
reports every component that is not a clean 1:1:1:1:1:1 chain as a
deterministic exception with its own idempotency key, so a scheduled
reconciliation can dedupe alerts across runs instead of re-alerting.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

ID_FIELDS = ("experience_id", "signal_id", "client_order_id",
             "exchange_order_id", "position_id", "exit_order_id")

_ALIASES: dict[str, tuple[str, ...]] = {
    "experience_id": ("experience_id", "learning_experience_id"),
    "signal_id": ("signal_id",),
    "client_order_id": ("client_order_id", "clientOrderId"),
    "exchange_order_id": ("exchange_order_id", "orderId", "order_id"),
    "position_id": ("position_id", "positionId"),
    "exit_order_id": ("exit_order_id", "exitOrderId", "exit_client_order_id"),
    "history_id": ("history_id", "historyId", "position_history_id"),
    "instrument_id": ("instrument_id", "instId", "symbol"),
}


def _pick(row: Mapping[str, Any], field_name: str) -> str:
    for alias in _ALIASES[field_name]:
        value = str(row.get(alias) or "").strip()
        if value:
            return value.upper() if field_name == "instrument_id" else value
    return ""


@dataclass(frozen=True)
class LinkageRecord:
    """One partial observation of the ID chain, from one source."""

    source: str = "UNKNOWN"
    experience_id: str = ""
    signal_id: str = ""
    client_order_id: str = ""
    exchange_order_id: str = ""
    position_id: str = ""
    exit_order_id: str = ""
    history_ids: tuple[str, ...] = ()
    instrument_id: str = ""

    @classmethod
    def from_mapping(cls, row: Mapping[str, Any], *, source: str = "UNKNOWN") -> "LinkageRecord":
        raw_history = row.get("history_ids") or row.get("historyIds") or ()
        if isinstance(raw_history, str):
            history = tuple(h.strip() for h in raw_history.split(",") if h.strip())
        elif isinstance(raw_history, Sequence):
            history = tuple(str(h).strip() for h in raw_history if str(h or "").strip())
        else:
            history = ()
        single = _pick(row, "history_id")
        if single and single not in history:
            history = (*history, single)
        return cls(
            source=str(row.get("source") or source),
            history_ids=tuple(sorted(set(history))),
            instrument_id=_pick(row, "instrument_id"),
            **{name: _pick(row, name) for name in ID_FIELDS},
        )

    def present_ids(self) -> dict[str, str]:
        return {name: getattr(self, name) for name in ID_FIELDS if getattr(self, name)}


def linkage_idempotency_key(ids: Mapping[str, str]) -> str:
    """Deterministic key for one linked chain (or one exception's ID set)."""
    basis = json.dumps({k: ids[k] for k in sorted(ids) if ids[k]},
                       sort_keys=True, separators=(",", ":"))
    return "LINKAGE:" + hashlib.sha256(basis.encode("utf-8")).hexdigest()


@dataclass
class LinkageException:
    code: str
    detail: str
    ids: dict[str, Any]
    sources: list[str]
    idempotency_key: str
    action_required: bool = True

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MatchedLinkage:
    ids: dict[str, str]
    history_ids: list[str]
    instrument_id: str
    sources: list[str]
    idempotency_key: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ReconciliationResult:
    matched: list[MatchedLinkage] = field(default_factory=list)
    exceptions: list[LinkageException] = field(default_factory=list)
    record_count: int = 0

    @property
    def ok(self) -> bool:
        return not self.exceptions

    def summary(self) -> dict[str, Any]:
        by_code: dict[str, int] = {}
        for exc in self.exceptions:
            by_code[exc.code] = by_code.get(exc.code, 0) + 1
        return {"record_count": self.record_count,
                "matched_count": len(self.matched),
                "exception_count": len(self.exceptions),
                "exceptions_by_code": dict(sorted(by_code.items())),
                "ok": self.ok}

    def as_dict(self) -> dict[str, Any]:
        return {"summary": self.summary(),
                "matched": [m.as_dict() for m in self.matched],
                "exceptions": [e.as_dict() for e in self.exceptions]}


def _exception(code: str, detail: str, ids: dict[str, Any],
               sources: Iterable[str]) -> LinkageException:
    flat = {k: (",".join(v) if isinstance(v, (list, tuple)) else str(v))
            for k, v in ids.items() if v}
    key_basis = {"code": code, **flat}
    return LinkageException(
        code=code, detail=detail, ids=ids, sources=sorted(set(sources)),
        idempotency_key="LINKAGE-EXCEPTION:" + hashlib.sha256(
            json.dumps(key_basis, sort_keys=True, separators=(",", ":"))
            .encode("utf-8")).hexdigest())


def reconcile_linkages(
    records: Iterable[LinkageRecord | Mapping[str, Any]],
    *, required_fields: Sequence[str] = ID_FIELDS,
) -> ReconciliationResult:
    """Merge partial records by shared IDs; report non-clean chains.

    ``required_fields`` lets an in-flight position reconcile without an
    exit yet: pass ID_FIELDS without ``exit_order_id`` (and without
    ``position_id`` before the exchange link exists).  Conflicts are
    reported regardless of ``required_fields``.
    """
    required = tuple(required_fields)
    unknown = [f for f in required if f not in ID_FIELDS]
    if unknown:
        raise ValueError(f"unknown required_fields: {unknown}")
    rows = [r if isinstance(r, LinkageRecord) else LinkageRecord.from_mapping(r)
            for r in records]
    result = ReconciliationResult(record_count=len(rows))

    # Union-find over records sharing any (field, value) ID.
    parent = list(range(len(rows)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first_seen: dict[tuple[str, str], int] = {}
    for i, row in enumerate(rows):
        if not row.present_ids():
            result.exceptions.append(_exception(
                "EMPTY_RECORD", "record carries no linkage ID at all",
                {"instrument_id": row.instrument_id}, [row.source]))
            continue
        for name, value in row.present_ids().items():
            j = first_seen.setdefault((name, value), i)
            if find(i) != find(j):
                parent[find(i)] = find(j)

    components: dict[int, list[LinkageRecord]] = {}
    for i, row in enumerate(rows):
        if row.present_ids():
            components.setdefault(find(i), []).append(row)

    for component in components.values():
        sources = [r.source for r in component]
        values: dict[str, list[str]] = {
            name: sorted({getattr(r, name) for r in component if getattr(r, name)})
            for name in ID_FIELDS}
        instruments = sorted({r.instrument_id for r in component if r.instrument_id})
        history = sorted({h for r in component for h in r.history_ids})
        clean = True

        for name in ID_FIELDS:
            if len(values[name]) > 1:
                clean = False
                result.exceptions.append(_exception(
                    f"CONFLICTING_{name.upper()}",
                    f"one linked chain carries {len(values[name])} different "
                    f"{name} values; refusing to guess which is authoritative",
                    {k: v for k, v in values.items() if v}, sources))
        if len(instruments) > 1:
            clean = False
            result.exceptions.append(_exception(
                "CONFLICTING_INSTRUMENT_ID",
                "linked chain spans multiple instruments",
                {**{k: v for k, v in values.items() if v},
                 "instrument_id": instruments}, sources))
        for name in required:
            if not values[name]:
                clean = False
                # An exit/history with nothing upstream is an orphan close:
                # the GAP-01 case where PnL exists but no experience to label.
                orphan = bool(values["exit_order_id"] or history) and name in (
                    "experience_id", "signal_id", "client_order_id")
                result.exceptions.append(_exception(
                    f"ORPHAN_EXIT_MISSING_{name.upper()}" if orphan
                    else f"MISSING_{name.upper()}",
                    f"linked chain has no {name}"
                    + (" although an exit/history exists" if orphan else ""),
                    {k: v for k, v in values.items() if v}, sources))

        if clean:
            ids = {name: values[name][0] for name in ID_FIELDS if values[name]}
            result.matched.append(MatchedLinkage(
                ids=ids, history_ids=history,
                instrument_id=instruments[0] if instruments else "",
                sources=sorted(set(sources)),
                idempotency_key=linkage_idempotency_key(ids)))

    result.matched.sort(key=lambda m: m.idempotency_key)
    result.exceptions = dedupe_exceptions(result.exceptions)
    return result


def dedupe_exceptions(exceptions: Iterable[LinkageException]) -> list[LinkageException]:
    """Collapse repeats by idempotency key; deterministic order for alerts."""
    by_key: dict[str, LinkageException] = {}
    for exc in exceptions:
        by_key.setdefault(exc.idempotency_key, exc)
    return sorted(by_key.values(), key=lambda e: (e.code, e.idempotency_key))
