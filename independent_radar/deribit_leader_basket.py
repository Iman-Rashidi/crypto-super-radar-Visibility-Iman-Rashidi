"""Independent five-leader Deribit netting ledger with transactional migration."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
import uuid
from independent_radar.deribit_journal import ensure_journal_tables, sanitize_error_text

ZERO = Decimal("0")
EPSILON = Decimal("0.00000001")
MAX_ORDER_USD = Decimal("50")
MAX_LEADERS = 5


def dec(value):
    try:
        result = Decimal(str(value if value is not None else "0"))
        return result if result.is_finite() else ZERO
    except Exception:
        return ZERO


def sign(value):
    return 1 if value > ZERO else (-1 if value < ZERO else 0)


class DeribitLeaderBasket:
    MIGRATION_KEY = "stage2_hl_deribit_allocations_v1"

    def __init__(self, mirror):
        self.mirror = mirror
        self.init_db()

    def init_db(self):
        # DDL, migration rows and marker commit or roll back as one transaction.
        with self.mirror.db() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS hl_deribit_leader_allocations(
                wallet TEXT NOT NULL, coin TEXT NOT NULL, instrument_name TEXT NOT NULL,
                side TEXT NOT NULL, target_amount TEXT NOT NULL,
                source_size TEXT NOT NULL DEFAULT '0', updated_at TEXT NOT NULL,
                PRIMARY KEY(wallet,coin,instrument_name))""")
            conn.execute("""CREATE INDEX IF NOT EXISTS idx_hl_deribit_allocations_instrument
                ON hl_deribit_leader_allocations(instrument_name)""")
            marker = conn.execute("SELECT value FROM hl_mirror_meta WHERE key=?",
                                  (self.MIGRATION_KEY,)).fetchone()
            if not marker:
                legacy = conn.execute("SELECT wallet,coin,instrument_name,side,target_amount,updated_at "
                                      "FROM hl_deribit_positions").fetchall()
                for row in legacy:
                    conn.execute("""INSERT OR IGNORE INTO hl_deribit_leader_allocations
                        (wallet,coin,instrument_name,side,target_amount,source_size,updated_at)
                        VALUES(?,?,?,?,?,'0',?)""",
                        (row["wallet"], row["coin"], row["instrument_name"],
                         row["side"], row["target_amount"], row["updated_at"]))
                conn.execute("""INSERT INTO hl_mirror_meta(key,value) VALUES(?,?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                    (self.MIGRATION_KEY, json.dumps({"status":"COMPLETED","rows":len(legacy)})))

    def allocations(self):
        with self.mirror.db() as conn:
            rows = conn.execute("SELECT * FROM hl_deribit_leader_allocations ORDER BY wallet,coin").fetchall()
        return [dict(row) for row in rows]

    def _init_execution_journal(self):
        with self.mirror.db() as conn:
            ensure_journal_tables(conn)
            conn.execute("""CREATE TABLE IF NOT EXISTS hl_deribit_execution_intents(
                intent_id TEXT PRIMARY KEY, status TEXT NOT NULL, plan_json TEXT NOT NULL,
                proposed_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                error_code TEXT NOT NULL DEFAULT '', error_detail TEXT NOT NULL DEFAULT '')""")
            conn.execute("""CREATE TABLE IF NOT EXISTS hl_deribit_execution_orders(
                intent_id TEXT NOT NULL, instrument_name TEXT NOT NULL, client_label TEXT NOT NULL,
                order_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, before_size TEXT NOT NULL,
                target_size TEXT NOT NULL, side TEXT NOT NULL, amount TEXT NOT NULL,
                reduce_only INTEGER NOT NULL, filled_amount TEXT NOT NULL DEFAULT '0',
                updated_at TEXT NOT NULL, PRIMARY KEY(intent_id,instrument_name))""")

    def _commit_proposed_json(self, proposed_json):
        rows = json.loads(proposed_json)
        stamp = datetime.now(timezone.utc).isoformat()
        with self.mirror.db() as conn:
            conn.execute("DELETE FROM hl_deribit_leader_allocations")
            conn.execute("DELETE FROM hl_deribit_positions")
            for row in rows:
                if abs(dec(row["signed_amount"])) <= EPSILON:
                    continue
                side = "LONG" if dec(row["signed_amount"]) > ZERO else "SHORT"
                amount = abs(dec(row["signed_amount"]))
                conn.execute("""INSERT INTO hl_deribit_leader_allocations
                    (wallet,coin,instrument_name,side,target_amount,source_size,updated_at)
                    VALUES(?,?,?,?,?,?,?)""",
                    (row["wallet"],row["coin"],row["instrument_name"],side,str(amount),
                     str(row.get("source_size") or "0"),stamp))
                conn.execute("""INSERT INTO hl_deribit_positions
                    (wallet,coin,instrument_name,side,target_amount,updated_at)
                    VALUES(?,?,?,?,?,?)""",
                    (row["wallet"],row["coin"],row["instrument_name"],side,str(amount),stamp))

    def recover_inflight(self):
        self._init_execution_journal()
        with self.mirror.db() as conn:
            intent = conn.execute("""SELECT * FROM hl_deribit_execution_intents
                WHERE status NOT IN ('COMPLETE','COMPLETE_RECOVERED','FAILED_NO_EXCHANGE_ORDER','SKIPPED_BELOW_MIN','UNSUPPORTED_AMOUNT_STEP')
                ORDER BY created_at DESC LIMIT 1""").fetchone()
        if not intent:
            return None
        plan = json.loads(intent["plan_json"])
        observed = []
        all_at_target = True
        try:
            for step in plan:
                actual = dec(self.mirror.executor.get_position(step["instrument_name"]).get("size"))
                observed.append({"instrument":step["instrument_name"],"actual":str(actual),
                                 "before":step["before_size"],"target":step["target_size"]})
                if abs(actual-dec(step["target_size"])) > EPSILON:
                    all_at_target = False
        except Exception as exc:
            return self.safe_hold("IN_FLIGHT_RECOVERY_EXCHANGE_UNAVAILABLE",
                                  intent_id=intent["intent_id"],error=type(exc).__name__)
        with self.mirror.db() as conn:
            journal_orders = [dict(x) for x in conn.execute(
                "SELECT instrument_name,order_id,status FROM hl_deribit_execution_orders WHERE intent_id=?",
                (intent["intent_id"],))]
        journal_complete = (len(journal_orders) == len(plan) and
            all(x.get("order_id") and x.get("status") == "FILLED" for x in journal_orders))
        if all_at_target and journal_complete:
            self._commit_proposed_json(intent["proposed_json"])
            with self.mirror.db() as conn:
                conn.execute("""UPDATE hl_deribit_execution_intents
                    SET status='COMPLETE_RECOVERED',updated_at=? WHERE intent_id=?""",
                    (datetime.now(timezone.utc).isoformat(),intent["intent_id"]))
            return {"status":"IN_FLIGHT_RECOVERED_COMMITTED","intent_id":intent["intent_id"],
                    "orders_submitted":0,"reconciliation":observed}
        with self.mirror.db() as conn:
            orders = [dict(x) for x in conn.execute(
                "SELECT instrument_name,order_id,status,filled_amount FROM hl_deribit_execution_orders WHERE intent_id=?",
                (intent["intent_id"],))]
            conn.execute("""UPDATE hl_deribit_execution_intents SET status='SAFE_HOLD',
                error_code='PARTIAL_OR_AMBIGUOUS_AFTER_RESTART',updated_at=? WHERE intent_id=?""",
                (datetime.now(timezone.utc).isoformat(),intent["intent_id"]))
        return self.safe_hold("IN_FLIGHT_PARTIAL_OR_AMBIGUOUS_REQUIRES_RECONCILIATION",
            intent_id=intent["intent_id"],orders_submitted=sum(1 for x in orders if x["order_id"]),
            orders=orders,reconciliation=observed)


    @staticmethod
    def signed(row):
        amount = abs(dec(row.get("target_amount")))
        return amount if str(row.get("side","")).upper() == "LONG" else -amount

    @staticmethod
    def rank_eligible(profiles, limit=MAX_LEADERS):
        ranked = sorted(profiles, key=lambda item: (
            -dec((item[1].get("profile") or {}).get("metrics",{}).get("score")),
            -dec((item[1].get("profile") or {}).get("metrics",{}).get("profitFactor")),
            dec((item[1].get("profile") or {}).get("metrics",{}).get("maxDd30dPct")),
            str(item[0].get("address") or "").lower()))
        return ranked[:max(1,min(int(limit),MAX_LEADERS))]

    def safe_hold(self, reason, **details):
        return {"status":"SAFE_HOLD","reason":reason,"orders_submitted":0,
                "execution_enabled":bool(self.mirror.execute_enabled),**details}

    def reconcile(self, updates=None, remove_wallets=None):
        pending = self.recover_inflight()
        if pending is not None:
            return pending
        updates = updates or {}
        removed = {str(w).lower() for w in (remove_wallets or [])}
        current_rows = self.allocations()
        current = {}
        for row in current_rows:
            key = (str(row["wallet"]).lower(),str(row["coin"]).upper())
            current[key] = {**row,"signed":self.signed(row)}
        proposed = {k:dict(v) for k,v in current.items()}

        for key,row in proposed.items():
            if key[0] in removed:
                row["signed"] = ZERO
        for key,value in updates.items():
            wallet,coin = str(key[0]).lower(),str(key[1]).upper()
            amount = dec(value.get("signed_amount"))
            if not value.get("instrument_name"):
                return self.safe_hold("INSTRUMENT_MAPPING_MISSING",wallet=wallet,coin=coin)
            proposed[(wallet,coin)] = {
                "wallet":wallet,"coin":coin,"instrument_name":str(value["instrument_name"]),
                "side":"LONG" if amount > ZERO else "SHORT",
                "target_amount":str(abs(amount)),"source_size":str(value.get("source_size","0")),
                "updated_at":"","signed":amount}

        # Validate each virtual target against Deribit's live minimum quantity.
        # The exchange documents min_trade_amount as the accepted minimum and
        # permits fractional contracts below contract_size; no lot-step rounding
        # is inferred. Preserve the exact Decimal quantity before journaling.
        normalizer = getattr(self.mirror.executor, "normalize_order_amount", None)
        if callable(normalizer):
            try:
                for row in proposed.values():
                    raw = abs(dec(row["signed"]))
                    if raw == ZERO:
                        continue
                    normalized = dec(normalizer(row["instrument_name"], raw))
                    if normalized <= ZERO or normalized != raw:
                        return self.safe_hold("CONTRACT_AMOUNT_NORMALIZATION_INVALID",
                                              instrument=row["instrument_name"])
                    row["signed"] = normalized if dec(row["signed"]) > ZERO else -normalized
                    row["target_amount"] = str(normalized)
            except Exception as exc:
                error_text = str(exc)
                if ("BELOW_MIN_TRADE_AMOUNT" in error_text
                        or "UNSUPPORTED_AMOUNT_STEP" in error_text):
                    below_min = "BELOW_MIN_TRADE_AMOUNT" in error_text
                    status = "SKIPPED_BELOW_MIN" if below_min else "UNSUPPORTED_AMOUNT_STEP"
                    error_code = "BELOW_MIN_TRADE_AMOUNT" if below_min else "UNSUPPORTED_AMOUNT_STEP"
                    stamp = datetime.now(timezone.utc).isoformat()
                    detail = error_text[:500]
                    instrument = str(row.get("instrument_name") or "")
                    requested = str(raw)
                    intent_id = hashlib.sha256(
                        (stamp + "|" + instrument + "|" + requested + "|" + detail).encode()
                    ).hexdigest()
                    self._init_execution_journal()
                    with self.mirror.db() as conn:
                        conn.execute("""INSERT INTO hl_deribit_execution_intents
                            (intent_id,status,plan_json,proposed_json,created_at,updated_at,
                             error_code,error_detail)
                            VALUES(?, ?, '[]', ?, ?, ?, ?, ?)""",
                            (intent_id, status, json.dumps([{
                                "instrument_name": instrument,
                                "requested_amount": requested,
                            }], sort_keys=True), stamp, stamp, error_code, detail))
                    return {
                        "status": status,
                        "reason": error_code,
                        "intent_id": intent_id,
                        "instrument": instrument,
                        "requested_amount": requested,
                        "orders_submitted": 0,
                        "execution_enabled": bool(self.mirror.execute_enabled),
                    }
                return self.safe_hold("CONTRACT_AMOUNT_METADATA_OR_MINIMUM_INVALID",
                                      error_type=type(exc).__name__)

        instruments = sorted({r["instrument_name"] for r in list(current.values())+list(proposed.values())})
        old_net, new_net = {}, {}
        for instrument in instruments:
            old_net[instrument] = sum((r["signed"] for r in current.values()
                                       if r["instrument_name"] == instrument),ZERO)
            new_net[instrument] = sum((r["signed"] for r in proposed.values()
                                       if r["instrument_name"] == instrument),ZERO)
            for key,old in current.items():
                if old["instrument_name"] != instrument:
                    continue
                new = proposed.get(key)
                new_signed = new["signed"] if new else ZERO
                old_signed = old["signed"]
                if abs(new_signed) < abs(old_signed) or sign(new_signed) != sign(old_signed):
                    after = old_net[instrument] - old_signed + new_signed
                    if abs(after) > abs(old_net[instrument]) + EPSILON:
                        return self.safe_hold("DIRECTION_CONFLICT_NET_EXPOSURE_WOULD_INCREASE",
                            instrument=instrument,wallet=key[0],net_before=str(old_net[instrument]),
                            net_after=str(after))
                    if new_signed and sign(new_signed) != sign(old_signed):
                        return self.safe_hold("VIRTUAL_ALLOCATION_DIRECTION_FLIP",instrument=instrument)
            if old_net[instrument] and new_net[instrument] and sign(old_net[instrument]) != sign(new_net[instrument]):
                return self.safe_hold("NET_DIRECTION_FLIP_REQUIRES_MANUAL_RECONCILIATION",
                                      instrument=instrument)

        if not self.mirror.execute_enabled:
            return {"status":"READ_ONLY_CHANGE_DETECTED","orders_submitted":0,
                    "proposed_allocations":len(proposed),"execution_enabled":False}

        try:
            for instrument in instruments:
                actual = dec(self.mirror.executor.get_position(instrument).get("size"))
                if abs(actual-old_net[instrument]) > EPSILON:
                    return self.safe_hold("EXCHANGE_POSITION_MISMATCH",instrument=instrument,
                                          expected=str(old_net[instrument]),actual=str(actual))
        except Exception as exc:
            return self.safe_hold("EXCHANGE_POSITION_UNAVAILABLE",error=type(exc).__name__)


        stamp = datetime.now(timezone.utc).isoformat()
        plan, proposed_rows = [], []
        for key,row in proposed.items():
            proposed_rows.append({"wallet":key[0],"coin":key[1],
                "instrument_name":row["instrument_name"],"signed_amount":str(row["signed"]),
                "source_size":str(row.get("source_size") or "0")})
        for instrument in instruments:
            before,after = old_net[instrument],new_net[instrument]
            delta = after-before
            if abs(delta) <= EPSILON:
                continue
            reduce_only = (before != ZERO and sign(before)==sign(after) and abs(after)<abs(before)) or after==ZERO
            side = ("sell" if before>ZERO else "buy") if reduce_only else ("buy" if delta>ZERO else "sell")
            material = "basket|"+instrument+"|"+str(before)+"|"+str(after)
            plan.append({"instrument_name":instrument,"before_size":str(before),
                "target_size":str(after),"side":side,"amount":str(abs(delta)),
                "reduce_only":bool(reduce_only),
                "client_label":"hl-basket-"+hashlib.sha256(material.encode()).hexdigest()[:20]})
        if not plan:
            self._commit_proposed_json(json.dumps(proposed_rows))
            return {"status":"MIRROR_CYCLE_COMPLETE","orders_submitted":0,
                    "allocations":sum(1 for r in proposed.values() if abs(r["signed"])>EPSILON),
                    "net_positions":{k:str(v) for k,v in new_net.items()},
                    "execution_enabled":True,"position_changes":[]}
        intent_id = hashlib.sha256((stamp+json.dumps(plan,sort_keys=True)).encode()).hexdigest()
        self._init_execution_journal()
        with self.mirror.db() as conn:
            conn.execute("""INSERT INTO hl_deribit_execution_intents
                (intent_id,status,plan_json,proposed_json,created_at,updated_at,error_code)
                VALUES(?,?,?,?,?,?, '')""",
                (intent_id,"IN_FLIGHT",json.dumps(plan,sort_keys=True),
                 json.dumps(proposed_rows,sort_keys=True),stamp,stamp))
            for step in plan:
                conn.execute("""INSERT INTO hl_deribit_execution_orders
                    (intent_id,instrument_name,client_label,status,before_size,target_size,
                     side,amount,reduce_only,updated_at)
                    VALUES(?,?,?,'NOT_SUBMITTED',?,?,?,?,?,?)""",
                    (intent_id,step["instrument_name"],step["client_label"],step["before_size"],
                     step["target_size"],step["side"],step["amount"],int(step["reduce_only"]),stamp))
        submitted, position_changes = 0, []
        for step in plan:
            instrument, after = step["instrument_name"], dec(step["target_size"])
            with self.mirror.db() as conn:
                conn.execute("""UPDATE hl_deribit_execution_orders SET status='SUBMITTING',updated_at=?
                    WHERE intent_id=? AND instrument_name=?""",
                    (datetime.now(timezone.utc).isoformat(),intent_id,instrument))
            try:
                if hasattr(self.mirror.executor,"order_notional_usd"):
                    notional = dec(self.mirror.executor.order_notional_usd(instrument,dec(step["amount"])))
                    if notional > MAX_ORDER_USD:
                        raise RuntimeError("ORDER_USD_CAP_EXCEEDED")
                if not step["reduce_only"] and hasattr(self.mirror.executor,"_enforce_effective_leverage_cap"):
                    self.mirror.executor._enforce_effective_leverage_cap(instrument,dec(step["amount"]))
                result = self.mirror._place(instrument,step["side"],dec(step["amount"]),
                    reduce_only=step["reduce_only"],label=step["client_label"],
                    wallet="stage2-basket",coin=instrument)
                order_id = str(result.get("order_id") or "")
                filled = str(result.get("filled_amount") or "0")
                state = "FILLED" if result.get("status") == "FILLED" else "PARTIAL_OR_UNCONFIRMED"
                with self.mirror.db() as conn:
                    conn.execute("""UPDATE hl_deribit_execution_orders SET order_id=?,status=?,
                        filled_amount=?,updated_at=? WHERE intent_id=? AND instrument_name=?""",
                        (order_id,state,filled,datetime.now(timezone.utc).isoformat(),intent_id,instrument))
                if state != "FILLED":
                    with self.mirror.db() as conn:
                        conn.execute("""UPDATE hl_deribit_execution_intents SET status='SAFE_HOLD',
                            error_code='PARTIAL_OR_UNCONFIRMED_FILL',updated_at=? WHERE intent_id=?""",
                            (datetime.now(timezone.utc).isoformat(),intent_id))
                    return self.safe_hold("PARTIAL_OR_UNCONFIRMED_FILL",intent_id=intent_id,
                        instrument=instrument,order_result=result,orders_submitted=submitted)
                actual_after = dec(self.mirror.executor.get_position(instrument).get("size"))
                if abs(actual_after-after) > EPSILON:
                    with self.mirror.db() as conn:
                        conn.execute("""UPDATE hl_deribit_execution_intents SET status='SAFE_HOLD',
                            error_code='POST_FILL_POSITION_MISMATCH',updated_at=? WHERE intent_id=?""",
                            (datetime.now(timezone.utc).isoformat(),intent_id))
                    return self.safe_hold("POST_FILL_POSITION_MISMATCH",intent_id=intent_id,
                        instrument=instrument,expected=str(after),actual=str(actual_after),
                        orders_submitted=submitted+1)
                submitted += 1
                position_changes.append({"instrument":instrument,"status":"SYNCED",
                    "target_size":str(after),"reduce_only":step["reduce_only"],"order_id":order_id})
            except Exception as exc:
                # Preserve the actionable, sanitized validation/API error instead of
                # collapsing every failure into the generic RuntimeError class.
                detail = sanitize_error_text(str(exc).strip() or type(exc).__name__, limit=500)
                if detail.startswith("DERIBIT_API_REJECTED_") and ":" in detail:
                    error_code, error_detail = detail.split(":", 1)
                    error_code = error_code.replace("DERIBIT_API_REJECTED_", "", 1)
                else:
                    error_code, error_detail = type(exc).__name__, detail
                with self.mirror.db() as conn:
                    conn.execute("""UPDATE hl_deribit_execution_intents SET status='SAFE_HOLD',
                        error_code=?,error_detail=?,updated_at=? WHERE intent_id=?""",
                        (error_code,error_detail,datetime.now(timezone.utc).isoformat(),intent_id))
                normalized_detail = detail.upper()
                if ("DERIBIT_EFFECTIVE_LEVERAGE_LIMIT_EXCEEDED" in normalized_detail
                        or "EFFECTIVE LEVERAGE EXCEEDS" in normalized_detail):
                    reason = "LEVERAGE_LIMIT_EXCEEDED"
                elif ("DERIBIT_AVAILABLE_MARGIN_INSUFFICIENT" in normalized_detail
                        or "INSUFFICIENT AVAILABLE MARGIN" in normalized_detail):
                    reason = "INSUFFICIENT_MARGIN"
                elif ("DERIBIT_ORDER_USD_CAP_EXCEEDED" in normalized_detail
                        or "USD 50 ORDER CAP" in normalized_detail):
                    reason = "ORDER_USD_CAP_EXCEEDED"
                elif "DERIBIT_API_REJECTED_" in normalized_detail:
                    reason = "EXCHANGE_ORDER_REJECTED"
                else:
                    reason = "ORDER_VALIDATION_FAILED"
                return self.safe_hold(reason,intent_id=intent_id,
                    instrument=instrument,error_type=type(exc).__name__,error_code=error_code,
                    error_detail=error_detail,orders_submitted=submitted)
        self._commit_proposed_json(json.dumps(proposed_rows,sort_keys=True))
        with self.mirror.db() as conn:
            conn.execute("""UPDATE hl_deribit_execution_intents SET status='COMPLETE',
                updated_at=? WHERE intent_id=?""",(datetime.now(timezone.utc).isoformat(),intent_id))
        return {"status":"MIRROR_CYCLE_COMPLETE","orders_submitted":submitted,
                "allocations":sum(1 for r in proposed.values() if abs(r["signed"])>EPSILON),
                "net_positions":{k:str(v) for k,v in new_net.items()},
                "execution_enabled":True,"position_changes":position_changes,
                "intent_id":intent_id}
    def cycle(self):
        try:
            leaders = self.mirror.leaderboard()
            profiles, decisions = [], []
            for row in leaders[:10]:
                wallet = str(row.get("address") or "").lower()
                if not wallet:
                    decisions.append({"wallet":"","decision":"REJECTED_WALLET_MISSING"})
                    continue
                data = self.mirror.official_trader_profile(wallet,row)
                if not isinstance(data,dict) or (data.get("live") or {}).get("degraded") is True:
                    return self.safe_hold("LEADER_PROFILE_UNAVAILABLE",wallet=wallet)
                self.mirror._upsert_leader(wallet,data)
                fill_result = self.mirror._record_fills(wallet,(data.get("live") or {}).get("fills") or [])
                reason = self.mirror._eligibility_reason(row,data)
                if (self.mirror._leader_state(wallet) or {}).get("status") == "FIRED":
                    reason = "REJECTED_FIRED_AFTER_TWO_CONSECUTIVE_LOSSES"
                decisions.append({"wallet":wallet,"name":(data.get("profile") or {}).get("displayName",wallet),
                                  "decision":reason,"source":"HYPERLIQUID_OFFICIAL_INFO"})
                if reason == "ELIGIBLE":
                    profiles.append((row,data,fill_result))

            selected = self.rank_eligible(profiles,MAX_LEADERS)
            selected_wallets = {str(x[0].get("address") or "").lower() for x in selected}
            existing = self.allocations()
            remove_wallets = {str(x["wallet"]).lower() for x in existing} - selected_wallets
            live_by_wallet = {
                str(row.get("address") or "").lower(): self.mirror._profile_positions(data)
                for row,data,_ in selected
            }
            source_updates, updates, baselined = [], {}, []
            with self.mirror.db() as conn:
                armed_row = conn.execute("SELECT value FROM hl_mirror_meta WHERE key='stage2_basket_armed'").fetchone()
            basket_armed = bool(armed_row and armed_row["value"] == "1")

            # No eligible candidates and no prior allocations means there is nothing to exit.
            if not selected and not existing:
                self.mirror._save_leader_decisions(decisions)
                return {"status":"NO_ELIGIBLE_HYPERLIQUID_TRADER_EXIT","leaders_seen":len(leaders),
                        "eligible_leaders":0,"selected_wallets":[],"selected_wallet":"",
                        "leader_decisions":decisions,"orders_submitted":0}
            if not selected and existing and not basket_armed:
                return self.safe_hold("BASKET_NOT_ARMED_WITH_EXISTING_ALLOCATIONS")

            # On every lock-to-armed transition, snapshot all selected source positions.
            # Existing positions are never chased just because execution was enabled.
            if not self.mirror.execute_enabled:
                for wallet,positions in live_by_wallet.items():
                    with self.mirror.db() as conn:
                        initialized = conn.execute("SELECT 1 FROM hl_mirror_meta WHERE key=? AND value='1'",
                                                   (f"baseline:{wallet}",)).fetchone()
                    if not initialized:
                        self.mirror._baseline_positions(wallet,positions)
                        baselined.append(wallet)
                with self.mirror.db() as conn:
                    conn.execute("""INSERT INTO hl_mirror_meta(key,value) VALUES('stage2_basket_armed','0')
                        ON CONFLICT(key) DO UPDATE SET value='0'""")
                self.mirror._set_mirror_armed_wallet("")
                self.mirror._save_leader_decisions(decisions)
                return {"status":"BASELINE_RECORDED_NO_CHASE" if baselined else "READ_ONLY_CHANGE_DETECTED",
                        "leaders_seen":len(leaders),"eligible_leaders":len(profiles),
                        "selected_wallets":sorted(selected_wallets),
                        "selected_wallet":next(iter(selected_wallets)) if len(selected_wallets)==1 else "",
                        "leader_decisions":decisions,"baselined_wallets":baselined,
                        "source_positions":sum(len(x) for x in live_by_wallet.values()),
                        "position_changes":[],"orders_submitted":0,"execution_enabled":False}

            if not basket_armed:
                had_prior_baseline = False
                for wallet,positions in live_by_wallet.items():
                    with self.mirror.db() as conn:
                        prior_baseline = conn.execute("SELECT 1 FROM hl_source_positions WHERE wallet=? LIMIT 1",
                                                      (wallet,)).fetchone()
                    had_prior_baseline = had_prior_baseline or bool(prior_baseline)
                    self.mirror._baseline_positions(wallet,positions)
                    baselined.append(wallet)
                with self.mirror.db() as conn:
                    conn.execute("""INSERT INTO hl_mirror_meta(key,value) VALUES('stage2_basket_armed','1')
                        ON CONFLICT(key) DO UPDATE SET value='1'""")
                self.mirror._save_leader_decisions(decisions)
                self.mirror._set_active_wallet(",".join(sorted(selected_wallets)))
                self.mirror._set_mirror_armed_wallet(next(iter(selected_wallets)) if len(selected_wallets)==1 else ",".join(sorted(selected_wallets)))
                return {"status":"MIRROR_ARMED_BASELINE_RECORDED_NO_CHASE" if had_prior_baseline else "BASELINE_RECORDED_NO_CHASE",
                        "leaders_seen":len(leaders),
                        "eligible_leaders":len(profiles),"selected_wallets":sorted(selected_wallets),
                        "selected_wallet":next(iter(selected_wallets)) if len(selected_wallets)==1 else "",
                        "leader_decisions":decisions,"baselined_wallets":baselined,
                        "source_positions":sum(len(x) for x in live_by_wallet.values()),
                        "position_changes":[],"orders_submitted":0,"execution_enabled":True}

            for row,data,_fill_result in selected:
                wallet = str(row.get("address") or "").lower()
                live_positions = live_by_wallet[wallet]
                with self.mirror.db() as conn:
                    old_rows = [dict(x) for x in conn.execute(
                        "SELECT * FROM hl_source_positions WHERE wallet=?",(wallet,))]
                old = {str(x["coin"]).upper():x for x in old_rows}
                for coin in sorted(set(old)|set(live_positions)):
                    prior = old.get(coin) or {}
                    now = live_positions.get(coin)
                    new_size = dec(now.get("size")) if now else ZERO
                    old_size = dec(prior.get("source_size"))
                    armed = bool(prior.get("mirror_armed")) or new_size != old_size
                    source_updates.append((wallet,coin,now,armed))
                    if not armed:
                        continue
                    instrument = self.mirror._instrument(coin)
                    if not instrument:
                        # A source coin without an active supported Deribit future
                        # is not copied. Preserve any pre-existing allocation's
                        # explicit instrument mapping for later safe reductions.
                        prior_allocation = next((x for x in existing
                            if str(x.get("wallet","")).lower() == wallet
                            and str(x.get("coin","")).upper() == coin), None)
                        instrument = prior_allocation.get("instrument_name") if prior_allocation else None
                    if not instrument:
                        continue
                    amount = self.mirror._target_amount(coin,now) if now else ZERO
                    signed_amount = amount if new_size>ZERO else (-amount if new_size<ZERO else ZERO)
                    updates[(wallet,coin)] = {"instrument_name":instrument,
                        "signed_amount":signed_amount,"source_size":str(new_size)}

            self.mirror._save_leader_decisions(decisions)
            if not selected and not existing:
                return {"status":"NO_ELIGIBLE_HYPERLIQUID_TRADER_EXIT","leaders_seen":len(leaders),
                        "eligible_leaders":0,"selected_wallets":[],"selected_wallet":"",
                        "leader_decisions":decisions,"orders_submitted":0}
            result = self.reconcile(updates,remove_wallets)
            if result.get("status") != "MIRROR_CYCLE_COMPLETE":
                return {**result,"leaders_seen":len(leaders),"eligible_leaders":len(profiles),
                        "selected_wallets":sorted(selected_wallets),
                        "selected_wallet":next(iter(selected_wallets)) if len(selected_wallets)==1 else "",
                        "leader_decisions":decisions,"baselined_wallets":baselined,
                        "source_positions":sum(len(x) for x in live_by_wallet.values())}
            stamp = datetime.now(timezone.utc).isoformat()
            with self.mirror.db() as conn:
                for wallet,coin,now,armed in source_updates:
                    conn.execute("""INSERT INTO hl_source_positions
                        (wallet,coin,source_size,source_value_usd,dex,mirror_armed,updated_at)
                        VALUES(?,?,?,?,?,?,?) ON CONFLICT(wallet,coin) DO UPDATE SET
                        source_size=excluded.source_size,source_value_usd=excluded.source_value_usd,
                        dex=excluded.dex,mirror_armed=excluded.mirror_armed,updated_at=excluded.updated_at""",
                        (wallet,coin,str(now["size"] if now else ZERO),
                         str(now["value_usd"] if now else ZERO),str(now["dex"] if now else ""),
                         int(armed),stamp))
            self.mirror._set_active_wallet(",".join(sorted(selected_wallets)))
            if not selected:
                result["status"] = "NO_ELIGIBLE_HYPERLIQUID_TRADER_EXIT"
            return {**result,"leaders_seen":len(leaders),"eligible_leaders":len(profiles),
                    "selected_wallets":sorted(selected_wallets),
                    "selected_wallet":next(iter(selected_wallets)) if len(selected_wallets)==1 else "",
                    "leader_decisions":decisions,"baselined_wallets":baselined,
                    "source_positions":sum(len(x) for x in live_by_wallet.values())}
        except Exception as exc:
            result = self.safe_hold("CYCLE_DATA_OR_NETWORK_ERROR",error=type(exc).__name__)
            result["status"] = "SAFE_HOLD_ON_DATA_ERROR"
            try:
                result["selected_wallet"] = self.mirror._active_wallet()
            except Exception:
                result["selected_wallet"] = ""
            return result
