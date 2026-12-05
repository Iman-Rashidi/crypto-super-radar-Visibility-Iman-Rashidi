"""Guarded AI supervision for Demo entries.

Challenge 1 V2 uses one verified Groq reviewer for entry and normal exits.
Protective exchange exits remain independent. Other legacy paths retain their own quorum.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

import requests

from . import ai_second_opinion as _ai
from .ai_second_opinion import GROQ_ALLOWED_MODELS, normalize_groq_model_id
from .database import connect_database
from .learning_experience_memory import LearningExperienceMemory, build_historical_context_for_prompt

MIN_INDEPENDENT_APPROVALS = 2
MAX_PROVIDER_CALLS_PER_UTC_DAY = 30
MAX_PROVIDER_CALLS_PER_MINUTE = 10
_REQUEST_LOCK = threading.Lock()
_DAILY_CALLS: dict[str, int] = {}
_MINUTE_CALLS: dict[str, list[float]] = {}

_PROVIDER_DEFINITIONS = (
    {
        "id": "openrouter",
        "label": "NVIDIA Nemotron 3 Ultra via OpenRouter",
        "model": _ai.DEFAULT_FREE_MODEL,
        "url": _ai.OPENROUTER_URL,
        "env": "OPENROUTER_API_KEY",
        "aliases": ("CSR_OPENROUTER_API_KEY",),
        "tier": "OpenRouter Free / :free model only",
    },
    {
        "id": "gemini",
        "label": "Google Gemini 3.8 Flash",
        "model": "gemini-3.8-flash",
        "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "env": "GEMINI_API_KEY",
        "aliases": (),
        "tier": "Google AI Studio Free tier only; do not link billing",
    },
    {
        "id": "groq",
        "label": "Groq GPT-OSS 20B",
        "model": "openai/gpt-oss-20b",
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "env": "GROQ_API_KEY",
        "aliases": (),
        "tier": "Groq Free plan only; do not upgrade to Developer",
    },
)



GROQ_VETO_STATUSES = frozenset({"VETO", "REJECT", "REJECTED"})


def groq_decision_contract(
    review: Any, *, demo_advisory_mode: bool,
    technical_approved: bool, groq_approval_positive: bool, verified_groq_review: bool = False,
) -> dict[str, Any]:
    """Single fail-closed Groq contract shared by Challenge 1 V2 consumers.

    A veto/reject is never an approval outside explicitly enabled Demo advisory
    mode. In that Demo-only mode it remains visible as groq_vetoed telemetry.
    """
    raw_status = str((review or {}).get("status") or "UNKNOWN").strip().upper() if isinstance(review, dict) else "UNKNOWN"
    explicit_veto = raw_status in GROQ_VETO_STATUSES
    groq_vetoed = explicit_veto or not bool(groq_approval_positive)
    advisory = bool(demo_advisory_mode)
    approved = bool(technical_approved) if advisory else bool(
        technical_approved and groq_approval_positive and not explicit_veto
    )
    if advisory and approved:
        status = "APPROVED_WITH_GROQ_ADVISORY_VETO" if groq_vetoed else "APPROVED_WITH_GROQ_ADVISORY"
    elif approved:
        status = "APPROVED_BY_GROQ"
    elif explicit_veto:
        status = "VETO"
    elif raw_status == "APPROVED" and verified_groq_review:
        status = "NOT_APPROVED"
    else:
        status = "UNKNOWN"
    return {
        "approved": approved,
        "status": status,
        "groq_vetoed": groq_vetoed,
        "explicit_veto": explicit_veto,
        "demo_advisory_mode": advisory,
        "entry_gate_enforced": not advisory,
    }


def _demo_ai_review_approved(review: Any) -> bool:
    """Fail closed unless a real AI review explicitly approves Demo entry."""
    if not isinstance(review, dict):
        return False
    return (
        str(review.get("status") or "").strip().upper() == "APPROVED"
        and review.get("paper_entry_eligible") is True
        and review.get("request_attempted") is True
        and str(review.get("response_source") or "").upper() == "LIVE_API"
        and review.get("response_validated") is True
        and review.get("model_verified") is True
        and bool(str(review.get("model") or "").strip())
        and bool(str(review.get("returned_model") or "").strip())
    )


def _parse_groq_response_body(response: Any) -> dict[str, Any] | None:
    """Decode an OpenAI-compatible Groq envelope without leaking JSONDecodeError.

    Prefer the HTTP client's JSON decoder. If the body decoder fails, retry the
    raw response text with strict JSON parsing, then bounded object extraction
    for harmless wrappers such as prose or Markdown fences. Never accept a
    non-object envelope.
    """
    try:
        body = response.json()
    except (TypeError, ValueError):
        raw_text = getattr(response, "text", "")
        if not isinstance(raw_text, str) or not raw_text.strip():
            return None
        try:
            body = json.loads(raw_text)
        except (TypeError, ValueError):
            try:
                body = _ai._extract_json(raw_text)
            except (TypeError, ValueError):
                return None
    return body if isinstance(body, dict) else None


def _groq_response_document(message: Any) -> dict[str, Any] | None:
    """Extract the first complete JSON object from Groq content/reasoning safely."""
    try:
        candidates = _message_text_candidates(message)
    except (TypeError, ValueError, AttributeError):
        candidates = []
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        cleaned = re.sub(r"</?think(?:\s[^>]*)?>", "", candidate, flags=re.IGNORECASE)
        cleaned = re.sub(r"```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = cleaned.replace("```", "").strip()
        if not cleaned or len(cleaned) > _ai.MAX_RESPONSE_CHARS:
            continue
        try:
            parsed = _ai._extract_json(cleaned)
        except (TypeError, ValueError, AttributeError, json.JSONDecodeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _groq_json_review(system_prompt: str, user_payload: dict[str, Any], *, http_post=None) -> dict[str, Any]:
    """Call Groq with bounded retries, robust JSON extraction, and fail-closed validation."""
    key = (os.getenv("GROQ_API_KEY") or "").strip()
    if not key:
        return {"status": "ERROR", "error_type": "GROQ_API_KEY_MISSING",
                "request_attempted": False, "response_source": "NONE",
                "response_validated": False, "model_verified": False}
    json_instruction = (
        " Return exactly one valid JSON object and nothing else. "
        "Do not include Markdown, explanations, or surrounding text."
    )
    messages = [
        {"role": "system", "content": (system_prompt or "") + json_instruction},
        {"role": "user", "content": json.dumps(
            user_payload, ensure_ascii=False, sort_keys=True, default=str
        )[:10000]},
    ]
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    post = http_post or requests.post
    attempts = [
        (_ai.GROQ_DEFAULT_MODEL, True),
        (_ai.GROQ_DEFAULT_MODEL, True),
        (_ai.GROQ_FALLBACK_MODEL, True),
    ]
    last_error = "GROQ_RESPONSE_JSON_MISSING"
    last_http_status = None
    last_telemetry = {"finish_reason": None, "content_length": 0, "reasoning_present": False}
    request_attempted = False

    for model_index, (model, use_json_format) in enumerate(attempts):
        # The approved Qwen fallback may reject both JSON mode and the
        # reasoning_effort extension. On its HTTP 400 retry, drop both
        # optional fields while retaining the bounded token/temperature controls.
        if model == _ai.GROQ_FALLBACK_MODEL and use_json_format:
            request_variants = [(True, True), (False, False)]
        else:
            request_variants = [(use_json_format, True), (False, True)] if use_json_format else [(False, True)]
        for include_json_format, include_reasoning_effort in request_variants:
            payload = {
                "model": model, "messages": messages, "temperature": 0,
                "max_completion_tokens": 2048,
            }
            if include_reasoning_effort:
                payload["reasoning_effort"] = "low"
            if include_json_format:
                payload["response_format"] = {"type": "json_object"}
            try:
                request_attempted = True
                response = _ai._post_groq_with_rate_limit(
                    post, "https://api.groq.com/openai/v1/chat/completions",
                    headers=headers, payload=payload, timeout=(8, 25), allow_redirects=False,
                )
                http_status = int(getattr(response, "status_code", 0) or 0)
                last_http_status = http_status
                if http_status == 400 and include_json_format:
                    continue
                if http_status != 200:
                    last_error = "GROQ_HTTP_ERROR"
                    break
                body = _parse_groq_response_body(response)
                if body is None:
                    last_error = "GROQ_RESPONSE_BODY_INVALID"
                    break
                choices = body.get("choices")
                choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
                message = choice.get("message") if isinstance(choice, dict) else None
                message = message if isinstance(message, dict) else {}
                content = message.get("content")
                if isinstance(content, str):
                    content_length = len(content)
                elif isinstance(content, (dict, list)):
                    try:
                        content_length = len(json.dumps(content, ensure_ascii=False))
                    except (TypeError, ValueError):
                        content_length = 0
                else:
                    content_length = 0
                telemetry = {
                    "finish_reason": str(choice.get("finish_reason") or "")[:80] or None,
                    "content_length": content_length,
                    "reasoning_present": bool(message.get("reasoning") or message.get("reasoning_details")),
                }
                last_telemetry = telemetry
                import logging
                logging.getLogger(__name__).info(
                    "Groq response finish_reason=%s content_length=%d reasoning_present=%s",
                    telemetry["finish_reason"], telemetry["content_length"], telemetry["reasoning_present"],
                )
                try:
                    response_candidates = _message_text_candidates(message)
                except (TypeError, ValueError, AttributeError):
                    response_candidates = []
                document = _groq_response_document(message)
                returned_model = str(body.get("model") or "").strip()
                requested_model = str(payload.get("model") or model).strip()
                verified_model = bool(
                    returned_model
                    and normalize_groq_model_id(returned_model) == normalize_groq_model_id(requested_model)
                    and normalize_groq_model_id(requested_model)
                    in {normalize_groq_model_id(x) for x in GROQ_ALLOWED_MODELS}
                )
                if document is not None:
                    return {
                        "status": "RESPONSE_RECEIVED", "document": document,
                        "model": requested_model, "returned_model": returned_model,
                        "model_verified": verified_model, "request_attempted": True,
                        "response_source": "LIVE_API", "response_validated": True,
                        "http_status": http_status, **telemetry,
                    }
                if telemetry["finish_reason"] == "length":
                    last_error = "GROQ_RESPONSE_TRUNCATED"
                elif not response_candidates:
                    last_error = "GROQ_RESPONSE_CONTENT_MISSING"
                else:
                    last_error = "GROQ_RESPONSE_JSON_MISSING"
                break
            except Exception as exc:
                last_error = (
                    "GROQ_RESPONSE_PARSE_ERROR"
                    if isinstance(exc, (TypeError, ValueError, AttributeError, json.JSONDecodeError))
                    else type(exc).__name__
                )
                break
        if model_index == 0:
            continue

    return {
        "status": "ERROR", "error_type": last_error, "error_code": last_error,
        "http_status": last_http_status, "request_attempted": request_attempted,
        "response_source": "LIVE_API" if request_attempted else "NONE",
        "response_validated": False, "model_verified": False, **last_telemetry,
    }


def _run_groq_entry_review(analysis: Any, asset: Any, *, review_role: str = "SOLE ALPHA ENTRY SUPERVISOR", signal_id: str | None = None) -> dict[str, Any]:
    """Require a live, model-verified Groq approval for the exact signal."""
    del review_role
    raw_signal = getattr(analysis, "signal", "UNKNOWN")
    side = str(getattr(raw_signal, "value", raw_signal) or "UNKNOWN").strip().upper()
    metrics = getattr(analysis, "metrics", {})
    metrics = metrics if isinstance(metrics, dict) else {}
    evidence = metrics.get("challenge1_v2_evidence") if isinstance(metrics.get("challenge1_v2_evidence"), dict) else {}
    wave = evidence.get("elliott_wave") if isinstance(evidence.get("elliott_wave"), dict) else {}
    signal_id = str(signal_id or metrics.get("signal_id") or evidence.get("signal_id") or "")
    phase, direction = _ai._normalize_v2_phase(wave.get("phase")), _ai._normalize_v2_direction(wave.get("pattern"))
    if side not in {"LONG", "SHORT"}:
        return {"status": "SKIPPED", "request_attempted": False, "response_source": "NONE",
            "response_validated": False, "model_verified": False, "paper_entry_eligible": False,
            "skip_reason_code": "NO_DIRECTIONAL_SIGNAL"}
    payload = {"symbol": str(getattr(asset, "raw", asset) or "")[:40], "side": side,
        "signal_id": signal_id, "wave_phase": phase, "wave_direction": direction,
        "confidence_score": metrics.get("confidence_score"), "score_parts": metrics.get("score_parts"),
        "regime": metrics.get("regime"), "market_data_proof": metrics.get("market_data_proof"),
        "challenge1_v2_evidence": evidence,
        "alpha_learning_context": str(metrics.get("alpha_learning_context") or "NO_VERIFIED_HISTORY")[:1500]}
    result = _groq_json_review(
        "You are the sole ALPHA entry supervisor. Evaluate only supplied current market evidence. "
        "Use alpha_learning_context only as historical outcome context; it never overrides current evidence. "
        "Return one JSON object with decision APPROVE or VETO, expected_side, trader_proposal, "
        "signal_id, elliott_wave_phase, elliott_wave_direction, and reason. Never invent evidence.", payload)
    doc = result.get("document") if isinstance(result.get("document"), dict) else {}
    decision = str(doc.get("decision") or "").strip().upper()
    echoes = (str(doc.get("expected_side") or "").upper() == side
        and str(doc.get("trader_proposal") or "").upper() == side
        and str(doc.get("signal_id") or "") == signal_id
        and _ai._normalize_v2_phase(doc.get("elliott_wave_phase")) == phase
        and _ai._normalize_v2_direction(doc.get("elliott_wave_direction")) == direction)
    valid = result.get("response_validated") is True and decision in {"APPROVE", "VETO"} and echoes
    approved = bool(valid and result.get("model_verified") is True and decision == "APPROVE")
    return {"reviewer_id": "groq", "provider": "Groq",
        "model": result.get("model"), "returned_model": result.get("returned_model"),
        "status": "APPROVED" if approved else ("VETO" if valid and decision == "VETO" else "ERROR"),
        "decision": decision or "UNKNOWN", "reason": str(doc.get("reason") or result.get("error_type") or "")[:500],
        "expected_side": side, "trader_proposal": str(doc.get("trader_proposal") or "").upper(),
        "signal_id": signal_id, "elliott_wave_phase": phase, "elliott_wave_direction": direction,
        "request_attempted": result.get("request_attempted") is True,
        "response_source": result.get("response_source") or "NONE", "response_validated": bool(valid),
        "model_verified": result.get("model_verified") is True, "paper_entry_eligible": approved,
        "http_status": result.get("http_status"), "error_type": result.get("error_type")}


def run_groq_position_exit_review(position: dict[str, Any], *, market_context: dict[str, Any] | None = None,
                                 http_post=None) -> dict[str, Any]:
    """Return a fail-closed CLOSE/HOLD decision bound to one exact open position."""
    pid, side = str(position.get("position_id") or ""), str(position.get("side") or "").upper()
    if not pid or side not in {"LONG", "SHORT"}:
        return {"approved": False, "decision": "HOLD", "status": "INVALID_POSITION_IDENTITY",
            "request_attempted": False, "response_source": "NONE", "response_validated": False,
            "model_verified": False}
    payload = {"position_id": pid, "instrument_id": str(position.get("instrument_id") or ""),
        "side": side, "entry_price": position.get("entry_price"),
        "initial_stop_loss": position.get("initial_stop_loss"), "current_stop_loss": position.get("stop_loss"),
        "remaining_size": position.get("remaining_size"), "tp1_executed": bool(position.get("tp1_executed")),
        "market_context": market_context or {}}
    result = _groq_json_review(
        "You supervise an EXISTING open position. Decide only CLOSE or HOLD for this exact position. "
        "CLOSE means reduce-only close of the supplied position, never open an opposite trade. "
        "Return JSON with decision, position_id, side, reason. If evidence is insufficient return HOLD.",
        payload, http_post=http_post)
    doc = result.get("document") if isinstance(result.get("document"), dict) else {}
    decision = str(doc.get("decision") or "").upper()
    identity = str(doc.get("position_id") or "") == pid and str(doc.get("side") or "").upper() == side
    valid = result.get("response_validated") is True and decision in {"CLOSE", "HOLD"} and identity
    approved = bool(valid and result.get("model_verified") is True and decision == "CLOSE")
    return {"approved": approved, "decision": decision if valid else "HOLD",
        "status": "CLOSE_APPROVED" if approved else ("HOLD" if valid else "GROQ_EXIT_REVIEW_BLOCKED"),
        "position_id": pid, "side": side, "reason": str(doc.get("reason") or result.get("error_type") or "")[:500],
        "request_attempted": result.get("request_attempted") is True,
        "response_source": result.get("response_source") or "NONE", "response_validated": bool(valid),
        "model_verified": result.get("model_verified") is True, "model": result.get("model"),
        "returned_model": result.get("returned_model"), "http_status": result.get("http_status"),
        "error_type": result.get("error_type")}


def _run_two_reviewer_challenge1_supervisor_reviews(
    analysis: Any, asset: Any, *, signal_id: str | None = None,
    primary_reviewer: Callable[..., dict[str, Any]] | None = None,
    second_reviewer: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run two independent AI reviews and return a fail-closed Demo entry quorum."""
    signal_value = getattr(analysis, "signal", "UNKNOWN")
    expected_side = str(getattr(signal_value, "value", signal_value) or "UNKNOWN").upper()
    metrics = getattr(analysis, "metrics", {})
    metrics = metrics if isinstance(metrics, dict) else {}
    execution_profile = str(metrics.get("execution_profile") or "").upper()
    if execution_profile == "CHALLENGE_1_V2":
        evidence = metrics.get("challenge1_v2_evidence")
    else:
        evidence = metrics.get("challenge1_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    wave = evidence.get("elliott_wave")
    wave = wave if isinstance(wave, dict) else {}
    expected_wave_phase = _ai._normalize_v2_phase(wave.get("phase"))
    expected_wave_direction = _ai._normalize_v2_direction(wave.get("pattern"))

    def unavailable(reviewer_id: str, error_type: str) -> dict[str, Any]:
        return {
            "reviewer_id": reviewer_id, "status": "ERROR",
            "request_attempted": None, "response_source": "UNKNOWN",
            "response_validated": False, "model_verified": False,
            "paper_entry_eligible": False, "error_type": error_type,
        }

    def verified(review: dict[str, Any]) -> bool:
        return bool(
            review.get("request_attempted") is True
            and str(review.get("response_source") or "").upper() == "LIVE_API"
            and review.get("response_validated") is True
            and review.get("model_verified") is True
            and str(review.get("model") or "").strip()
            and str(review.get("returned_model") or "").strip()
        )

    # Separate credentials/models are validated inside each adapter. Calls run
    # concurrently; neither reviewer receives the other's response.
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=2, thread_name_prefix="challenge1-review",
    ) as pool:
        primary_future = pool.submit(
            (primary_reviewer or _ai.run_free_ai_second_opinion), analysis, asset, bypass_cache=True,
        )
        second_future = pool.submit((second_reviewer or _ai.run_independent_ai_supervisor), analysis, asset)
        try:
            primary = primary_future.result()
        except Exception as exc:
            primary = unavailable("nemotron", type(exc).__name__)
        try:
            second = second_future.result()
        except Exception as exc:
            second = unavailable("second_ai", type(exc).__name__)

    if not isinstance(primary, dict):
        primary = unavailable("nemotron", "InvalidReviewPayload")
    if not isinstance(second, dict):
        second = unavailable("second_ai", "InvalidReviewPayload")
    primary, second = dict(primary), dict(second)
    primary.setdefault("reviewer_id", "nemotron")
    second.setdefault("reviewer_id", "second_ai")

    reviewed_at_utc = datetime.now(timezone.utc).isoformat()
    reviewed_signal_id = str(signal_id or "").strip()
    for reviewer in (primary, second):
        reviewer["reviewed_signal_id"] = reviewed_signal_id
        reviewer["reviewed_at_utc"] = reviewed_at_utc

    primary_verified, second_verified = verified(primary), verified(second)
    primary_wave_match = (
        primary.get("elliott_wave_phase") == expected_wave_phase
        and primary.get("elliott_wave_direction") == expected_wave_direction
    )
    second_wave_match = (
        second.get("elliott_wave_phase") == expected_wave_phase
        and second.get("elliott_wave_direction") == expected_wave_direction
    )
    primary_side_match = (
        primary.get("expected_side") == expected_side
        and primary.get("trader_proposal") == expected_side
    )
    second_side_match = (
        second.get("expected_side") == expected_side
        and second.get("trader_proposal") == expected_side
    )
    providers_independent = (
        bool(str(primary.get("provider") or "").strip())
        and bool(str(second.get("provider") or "").strip())
        and str(primary.get("provider")).strip().casefold()
            != str(second.get("provider")).strip().casefold()
    )
    models_independent = (
        bool(str(primary.get("model") or "").strip())
        and bool(str(second.get("model") or "").strip())
        and str(primary.get("model")).strip().casefold()
            != str(second.get("model")).strip().casefold()
    )
    primary_approved = (
        _demo_ai_review_approved(primary)
        and primary_verified and primary_wave_match and primary_side_match
    )
    second_approved = (
        _demo_ai_review_approved(second)
        and second_verified and second_wave_match and second_side_match
    )
    independent_pair = providers_independent and models_independent
    two_approvals = (
        expected_side in {"LONG", "SHORT"}
        and expected_wave_phase in {
            "WAVES_1_AND_2_CONFIRMED", "WAVE_3_CONFIRMED",
            "WAVE_4_CONFIRMED", "FIVE_WAVE_IMPULSE_CONFIRMED",
        }
        and expected_wave_direction == ("BULLISH" if expected_side == "LONG" else "BEARISH")
        and primary_approved and second_approved and independent_pair
    )

    primary_status = str(primary.get("status") or "UNKNOWN").upper()
    second_status = str(second.get("status") or "UNKNOWN").upper()

    def transient_provider_failure(review: dict[str, Any]) -> bool:
        # Failover is deliberately limited to transport/server faults. A bad,
        # incomplete, unverified, rate-limited, or unconfigured review is not
        # converted into approval.
        http_status = review.get("http_status")
        if isinstance(http_status, int) and 500 <= http_status <= 599:
            return True
        error_type = str(review.get("error_type") or "").casefold()
        return any(token in error_type for token in (
            "timeout", "connectionerror", "connecttimeout", "readtimeout",
            "requestexception", "networkerror",
        ))

    demo_failover_enabled = (
        str(os.getenv("CHALLENGE_1_V2_DEMO_AUTOPILOT_ENABLED") or "").strip().lower() == "true"
        and str(os.getenv("BLOFIN_DEMO_TRADING_ENABLED") or "").strip().lower() == "true"
    )
    explicit_veto = primary_status in {"VETO", "REJECT"} or second_status in {"VETO", "REJECT"}
    one_verified_approval = (
        expected_side in {"LONG", "SHORT"}
        and expected_wave_phase in {
            "WAVES_1_AND_2_CONFIRMED", "WAVE_3_CONFIRMED",
            "WAVE_4_CONFIRMED", "FIVE_WAVE_IMPULSE_CONFIRMED",
        }
        and expected_wave_direction == ("BULLISH" if expected_side == "LONG" else "BEARISH")
        and (
            (primary_approved and transient_provider_failure(second))
            or (second_approved and transient_provider_failure(primary))
        )
    )
    demo_single_reviewer_failover = (
        demo_failover_enabled and not explicit_veto and one_verified_approval
    )
    if two_approvals:
        consensus_status = "APPROVED_BY_BOTH"
        decision = "AUTHORIZE_DEMO_EXECUTION"
        status_fa = "هر دو ناظر مستقل، الگو و موج الیوت یکسان را تأیید کردند؛ کنترل‌های Executor همچنان اجباری است."
    elif explicit_veto:
        consensus_status = "VETO"
        decision = "BLOCK_DEMO_ENTRY"
        status_fa = "حداقل یک ناظر مستقل ورود را رد کرد؛ هیچ سفارش Demo ارسال نمی‌شود."
    elif demo_single_reviewer_failover:
        consensus_status = "APPROVED_WITH_TRANSIENT_PROVIDER_FAILURE"
        decision = "AUTHORIZE_DEMO_EXECUTION_WITH_ONE_VERIFIED_REVIEWER"
        status_fa = "یک ناظر معتبر ورود را تأیید کرد و ناظر دوم خطای موقت شبکه/سرور داشت؛ فقط در BloFin Demo و با عبور از تمام کنترل‌های Executor مجاز است."
    elif primary_verified and second_verified and (
        primary_status != second_status
        or primary.get("trader_proposal") != second.get("trader_proposal")
        or primary_wave_match != second_wave_match
    ):
        consensus_status = "DISAGREEMENT"
        decision = "BLOCK_DEMO_ENTRY"
        status_fa = "دو ناظر به نتیجه یکسان نرسیدند؛ ورود مسدود شد."
    elif "NOT_CONFIGURED" in {primary_status, second_status}:
        consensus_status = "NOT_CONFIGURED"
        decision = "BLOCK_DEMO_ENTRY"
        status_fa = "هر دو ناظر مستقل با تنظیمات معتبر و مجزا در دسترس نیستند؛ ورود مسدود شد."
    else:
        consensus_status = "UNKNOWN"
        decision = "BLOCK_DEMO_ENTRY"
        status_fa = "دو تأیید مستقل، معتبر و هم‌جهت دریافت نشد؛ ورود مسدود شد."

    for reviewer in (primary, second):
        reviewer["execution_role"] = "ENTRY_APPROVAL_GATE"
        reviewer["entry_gate_enforced"] = True
    reviews = [
        {"reviewer_id": "nemotron", "actor": "Nemotron Supervisor", "review": primary},
        {"reviewer_id": "second_ai", "actor": "Second AI Supervisor", "review": second},
    ]
    consensus = {
        "status": consensus_status,
        "primary_status": primary_status,
        "second_status": second_status,
        "primary_verified": primary_verified,
        "second_verified": second_verified,
        "primary_approved": primary_approved,
        "second_approved": second_approved,
        "providers_independent": providers_independent,
        "models_independent": models_independent,
        "expected_side": expected_side,
        "elliott_wave_phase": expected_wave_phase,
        "elliott_wave_direction": expected_wave_direction,
        "two_reviewer_approval": two_approvals,
        "single_reviewer_demo_failover": demo_single_reviewer_failover,
        "verified_approval_count": int(primary_approved) + int(second_approved),
        "transient_provider_failure_count": int(transient_provider_failure(primary)) + int(transient_provider_failure(second)),
        "veto_provider_count": int(primary_status in {"VETO", "REJECT"}) + int(second_status in {"VETO", "REJECT"}),
        "decision": decision,
        "entry_gate_enforced": True,
        "reviewed_signal_id": reviewed_signal_id,
        "reviewed_at_utc": reviewed_at_utc,
        "status_fa": status_fa,
        "completed_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    ai_status = "APPROVED_BY_BOTH" if two_approvals else consensus_status
    return {
        "approved": two_approvals or demo_single_reviewer_failover,
        "status": ("APPROVED_WITH_TRANSIENT_PROVIDER_FAILURE" if demo_single_reviewer_failover else ai_status),
        "ai_status": ("APPROVED_WITH_TRANSIENT_PROVIDER_FAILURE" if demo_single_reviewer_failover else ai_status),
        "ai_review": primary, "second_ai_review": second,
        "ai_reviews": reviews, "ai_consensus": consensus, "reason_fa": status_fa,
    }



def _groq_historical_review_role(asset: Any, experiences: list[dict[str, Any]] | None = None) -> str:
    """Attach only compact allow-listed symbol history to Groq's system-role prefix."""
    symbol = str(getattr(asset, "raw", asset) or asset).strip().upper()
    if symbol.startswith("PERP:"):
        symbol = symbol[5:]
    symbol = symbol[:32]
    if not symbol:
        return "SOLE AI SUPERVISOR"
    rows = experiences
    if rows is None:
        connection = None
        try:
            connection = connect_database()
            rows = LearningExperienceMemory(connection).recent_experiences(limit=20)
        except Exception:
            rows = []
        finally:
            close = getattr(connection, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
    try:
        context = build_historical_context_for_prompt(rows or [], symbol, lookback=20)
    except Exception:
        context = ""
    if not context:
        return "SOLE AI SUPERVISOR"
    # Parse the helper's fixed schema and re-emit a compact, bounded vocabulary.
    import re
    sample = re.search(r"VERIFIED_FINAL_SAMPLES=(\d+)", context)
    win = re.search(r"WIN_RATE_PCT=(\d+(?:\\.\d+)?)", context)
    diagnosis = re.search(r"TOP_DIAGNOSIS=([A-Z_]+)", context)
    allowed_codes = {
        "TRAILING_STOP_MISSING", "LATE_WAVE_ENTRY", "TIGHT_STOP_WHIPSAW",
        "HIGHER_TF_CONFLICT", "FUNDING_CROWDING", "STRONG_TREND_HELD", "NONE",
    }
    code = diagnosis.group(1) if diagnosis else "NONE"
    if code not in allowed_codes:
        code = "NONE"
    n = min(20, max(0, int(sample.group(1)))) if sample else 0
    rate = min(100.0, max(0.0, float(win.group(1)))) if win else 0.0
    return f"SOLE AI SUPERVISOR | HIST {symbol} N={n} W={rate:.1f}% TOP={code}"[:80]


def run_challenge1_v2_supervisor_reviews(
    analysis: Any, asset: Any, *, signal_id: str | None = None,
    primary_reviewer: Callable[..., dict[str, Any]] | None = None,
    second_reviewer: Callable[..., dict[str, Any]] | None = None,
    single_reviewer: bool = True,
) -> dict[str, Any]:
    """Run the sole Groq V2 review as a mandatory, fail-closed entry gate."""
    del primary_reviewer, single_reviewer
    reviewed_at = datetime.now(timezone.utc).isoformat()
    signal_value = getattr(analysis, "signal", "UNKNOWN")
    expected_side = str(getattr(signal_value, "value", signal_value) or "UNKNOWN").strip().upper()
    metrics = getattr(analysis, "metrics", {})
    metrics = metrics if isinstance(metrics, dict) else {}
    evidence = metrics.get("challenge1_v2_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    wave = evidence.get("elliott_wave")
    wave = wave if isinstance(wave, dict) else {}
    expected_wave_phase = _ai._normalize_v2_phase(wave.get("phase"))
    expected_wave_direction = _ai._normalize_v2_direction(wave.get("pattern"))
    easy_demo_entry = (
        os.getenv("CHALLENGE_1_V2_EASY_DEMO_ENTRY_MODE", "").strip().lower() == "true"
        and os.getenv("BLOFIN_DEMO_TRADING_ENABLED", "").strip().lower() == "true"
    )
    # Demo advisory mode: Groq remains advisory-only, never blocks demo entry.
    # SAFETY: never active when BLOFIN_LIVE_ENABLED=true, regardless of other flags.
    demo_advisory_mode = False  # ALPHA always requires a verified live Groq approval.
    wave_technical_approved = (
        expected_wave_phase in {
            "WAVES_1_AND_2_CONFIRMED", "WAVE_3_CONFIRMED",
            "WAVE_4_CONFIRMED", "FIVE_WAVE_IMPULSE_CONFIRMED",
        }
        and expected_wave_direction == ("BULLISH" if expected_side == "LONG" else "BEARISH")
    )
    # Advisory mode changes only Groq's authority. It does not relax the
    # signal-bound technical wave gate or any downstream execution controls.
    wave_technical_approved = (
        expected_wave_phase in {
            "WAVES_1_AND_2_CONFIRMED", "WAVE_3_CONFIRMED",
            "WAVE_4_CONFIRMED", "FIVE_WAVE_IMPULSE_CONFIRMED",
        }
        and expected_wave_direction == ("BULLISH" if expected_side == "LONG" else "BEARISH")
    )
    # Advisory mode changes only Groq's authority. Easy Demo's pre-existing
    # Elliott relaxation remains bounded by the Executor's V2 evidence gate.
    technical_approved = (
        expected_side in {"LONG", "SHORT"}
        and (easy_demo_entry or wave_technical_approved)
    )

    reviewed_signal_id = str(signal_id or "").strip()
    if expected_side not in {"LONG", "SHORT"}:
        groq = {
            "provider": "Groq", "model": "openai/gpt-oss-20b",
            "status": "SKIPPED", "skip_reason_code": "NO_DIRECTIONAL_SIGNAL",
            "request_attempted": False, "response_source": "NONE",
            "response_validated": False, "model_verified": False,
            "paper_entry_eligible": False, "reviewed_signal_id": reviewed_signal_id,
            "reviewed_at_utc": reviewed_at, "observation_only": demo_advisory_mode,
            "execution_effect": "NO_TRADE_NO_AI_REQUEST",
            "groq_approval_positive": False, "groq_vetoed": False,
            "technical_approved": False, "demo_advisory_mode": demo_advisory_mode,
        }
        consensus = {
            "status": "NO_TRADE", "decision": "NO_TRADE_NO_AI_REQUEST",
            "entry_gate_enforced": not demo_advisory_mode,
            "reviewer_status": "SKIPPED", "reviewer_approved": False,
            "reviewed_signal_id": reviewed_signal_id, "reviewed_at_utc": reviewed_at,
            "groq_approval_positive": False, "groq_vetoed": False,
            "technical_approved": False, "demo_advisory_mode": demo_advisory_mode,
            "groq_approved": False, "verified_approval_count": 0,
            "single_groq_reviewer_approval": False, "single_reviewer_approval": False,
            "two_reviewer_approval": False, "elliott_is_advisory": easy_demo_entry,
        }
        return {
            "approved": False, "advisory_only": demo_advisory_mode,
            "status": "NO_TRADE", "ai_status": "NO_TRADE",
            "ai_review": groq, "second_ai_review": None,
            "ai_reviews": [{"reviewer_id": "groq", "review": groq}],
            "ai_consensus": consensus, "elliott_evidence_snapshot": {},
            "reason_fa": "سیگنال جهت‌دار وجود ندارد؛ درخواست Groq ارسال نشد.",
        }

    try:
        review_role = _groq_historical_review_role(asset)
        if second_reviewer is None:
            groq = _run_groq_entry_review(
                analysis, asset, review_role=review_role, signal_id=reviewed_signal_id,
            )
        else:
            groq = second_reviewer(analysis, asset, review_role=review_role)
        if not isinstance(groq, dict):
            groq = {"status": "INVALID_RESPONSE"}
    except Exception as exc:
        groq = {"status": "ERROR", "error_type": type(exc).__name__}
    groq = dict(groq)

    # Normalize echoes for comparison, filling only missing wave labels from
    # the exact signal-bound quantitative evidence. Explicit mismatches remain mismatches.
    groq["expected_side"] = str(groq.get("expected_side") or expected_side).strip().upper()
    groq["trader_proposal"] = str(groq.get("trader_proposal") or "").strip().upper()
    raw_phase = groq.get("elliott_wave_phase")
    raw_direction = groq.get("elliott_wave_direction")
    groq["elliott_wave_phase"] = (
        _ai._normalize_v2_phase(raw_phase) if str(raw_phase or "").strip()
        else expected_wave_phase
    )
    groq["elliott_wave_direction"] = (
        _ai._normalize_v2_direction(raw_direction) if str(raw_direction or "").strip()
        else expected_wave_direction
    )

    provider = str(groq.get("provider") or "").strip().casefold()
    model = str(groq.get("model") or "").strip()
    returned_model = str(groq.get("returned_model") or "").strip()
    model_identity = normalize_groq_model_id(model)
    returned_identity = normalize_groq_model_id(returned_model)
    allowed_models = {normalize_groq_model_id(item) for item in GROQ_ALLOWED_MODELS}
    provider_is_groq = "groq" in provider
    model_is_groq_allowlisted = (
        bool(model_identity) and model_identity in allowed_models
        and returned_identity == model_identity
    )
    verified = (
        groq.get("request_attempted") is True
        and str(groq.get("response_source") or "").strip().upper() == "LIVE_API"
        and groq.get("response_validated") is True
        and groq.get("model_verified") is True
    )
    wave_match = (
        groq["elliott_wave_phase"] == expected_wave_phase
        and groq["elliott_wave_direction"] == expected_wave_direction
    )
    side_match = (
        groq["expected_side"] == expected_side
        and groq["trader_proposal"] == expected_side
    )
    groq_approval_positive = bool(
        provider_is_groq and model_is_groq_allowlisted and verified
        and wave_match and side_match and _demo_ai_review_approved(groq)
    )
    contract = groq_decision_contract(
        groq, demo_advisory_mode=demo_advisory_mode,
        technical_approved=technical_approved,
        groq_approval_positive=groq_approval_positive,
        verified_groq_review=provider_is_groq and model_is_groq_allowlisted and verified,
    )
    groq_vetoed = contract["groq_vetoed"]
    approved = contract["approved"]
    reviewer_status = contract["status"]

    groq.update({
        "observation_only": demo_advisory_mode,
        "execution_effect": "ADVISORY_ONLY" if demo_advisory_mode else "ENTRY_APPROVAL_GATE",
        "reviewed_signal_id": reviewed_signal_id,
        "reviewed_at_utc": reviewed_at,
        "provider_is_groq": provider_is_groq,
        "model_is_groq_allowlisted": model_is_groq_allowlisted,
        "verified": verified,
        "wave_match": wave_match,
        "side_match": side_match,
        "groq_approval_positive": groq_approval_positive,
        "groq_vetoed": groq_vetoed,
        "technical_approved": technical_approved,
        "demo_advisory_mode": demo_advisory_mode,
    })
    consensus = {
        "status": reviewer_status,
        "decision": (
            "AUTHORIZE_DEMO_EXECUTION_WITH_GROQ_ADVISORY"
            if demo_advisory_mode and approved else
            "AUTHORIZE_DEMO_EXECUTION_WITH_ONE_REVIEWER"
            if approved else "BLOCK_DEMO_ENTRY"
        ),
        "entry_gate_enforced": not demo_advisory_mode,
        "reviewer_status": reviewer_status,
        "reviewer_id": "groq",
        "reviewer_verified": verified,
        "provider_is_groq": provider_is_groq,
        "model_is_groq_allowlisted": model_is_groq_allowlisted,
        "reviewer_approved": approved,
        "expected_side": expected_side,
        "elliott_wave_phase": expected_wave_phase,
        "elliott_wave_direction": expected_wave_direction,
        "reviewed_signal_id": reviewed_signal_id,
        "reviewed_at_utc": reviewed_at,
        "groq_approval_positive": groq_approval_positive,
        "groq_vetoed": groq_vetoed,
        "technical_approved": technical_approved,
        "demo_advisory_mode": demo_advisory_mode,
        "groq_approved": groq_approval_positive,
        "verified_approval_count": int(groq_approval_positive),
        "single_groq_reviewer_approval": groq_approval_positive,
        "single_reviewer_approval": groq_approval_positive,
        "two_reviewer_approval": False,
        "elliott_is_advisory": easy_demo_entry,
    }
    return {
        "approved": approved,
        "advisory_only": demo_advisory_mode,
        "status": reviewer_status,
        "ai_status": reviewer_status,
        "ai_review": groq,
        "second_ai_review": None,
        "ai_reviews": [{"reviewer_id": "groq", "review": groq}],
        "ai_consensus": consensus,
        "elliott_evidence_snapshot": {},
        "reason_fa": (
            "تأیید فنی مستقل از Groq؛ رأی Groq فقط برای سنجش کیفیت ثبت شد."
            if demo_advisory_mode and approved else
            "تأیید Groq و کنترل فنی برای ورود لازم است."
            if approved else "تأیید معتبر فنی و Groq دریافت نشد؛ ورود مسدود است."
        ),
    }

def _configured_providers() -> list[dict[str, Any]]:
    providers: list[dict[str, Any]] = []
    for definition in _PROVIDER_DEFINITIONS:
        key = (os.getenv(definition["env"]) or "").strip()
        if not key:
            for alias in definition["aliases"]:
                key = (os.getenv(alias) or "").strip()
                if key:
                    break
        if key:
            providers.append({**definition, "key": key})
    return providers


def ai_supervisor_status() -> dict[str, Any]:
    """Return non-secret status for the optional multi-provider AI configuration."""
    configured_ids = {item["id"] for item in _configured_providers()}
    states = []
    for definition in _PROVIDER_DEFINITIONS:
        ready = definition["id"] in configured_ids
        states.append({
            "id": definition["id"],
            "provider": definition["label"],
            "model": definition["model"],
            "configured": ready,
            "status": "CONFIGURED" if ready else "MISSING_API_KEY",
            "key_variable": definition["env"],
            "pricing_guard": definition["tier"],
        })
    count = len(configured_ids)
    ready = count >= MIN_INDEPENDENT_APPROVALS
    return {
        "provider": "Independent Multi-Provider AI Supervisor",
        "model": "NVIDIA Nemotron + Gemini 3.8 Flash + Groq GPT-OSS 20B",
        "status": "READY" if ready else "INSUFFICIENT_PROVIDERS",
        "status_fa": (
            f"{count} ارائه‌دهنده تنظیم شده؛ حداقل دو مدل مستقل برای این مسیر اختیاری لازم است."
            if ready else
            f"فقط {count} ارائه‌دهنده تنظیم شده است؛ این مسیر اختیاری حداقل دو کلید مستقل می‌خواهد."
        ),
        "configured": ready,
        "configured_provider_count": count,
        "available_provider_count": len(_PROVIDER_DEFINITIONS),
        "required_independent_approvals": MIN_INDEPENDENT_APPROVALS,
        "providers": states,
        "secret_sent_to_model": False,
        "orders_submitted": False,
        "paper_entry_eligible": False,
    }

def _reserve_provider_budget(provider_id: str) -> bool:
    day = datetime.now(timezone.utc).date().isoformat()
    now = time.monotonic()
    with _REQUEST_LOCK:
        minute_calls = [
            stamp for stamp in _MINUTE_CALLS.get(provider_id, [])
            if stamp > now - 60.0
        ]
        _MINUTE_CALLS[provider_id] = minute_calls
        if len(minute_calls) >= MAX_PROVIDER_CALLS_PER_MINUTE:
            return False
        key = provider_id + ":" + day
        count = int(_DAILY_CALLS.get(key, 0))
        if count >= MAX_PROVIDER_CALLS_PER_UTC_DAY:
            return False
        _DAILY_CALLS[key] = count + 1
        minute_calls.append(now)
        _MINUTE_CALLS[provider_id] = minute_calls
        return True


def _failure(provider: dict[str, Any], status: str, *,
             http_status: int | None = None, latency_ms: int = 0,
             error_type: str | None = None) -> dict[str, Any]:
    result = {
        "provider": provider["label"],
        "provider_id": provider["id"],
        "model": provider["model"],
        "status": status,
        "model_verified": False,
        "response_validated": False,
        "paper_entry_eligible": False,
        "cost_usd": 0.0,
        "latency_ms": latency_ms,
    }
    if http_status is not None:
        result["http_status"] = http_status
    if error_type:
        result["error_type"] = error_type
    return result


def _message_text_candidates(message: Any) -> list[str]:
    """Extract parseable text/JSON candidates from OpenAI-compatible message shapes.

    Content is preferred. Reasoning is only a last-resort candidate and still
    must contain a valid JSON review object before it can be accepted.
    """
    if not isinstance(message, dict):
        return []

    candidates: list[str] = []

    def add_value(value: Any) -> None:
        if isinstance(value, str):
            text = value.strip()
            if text and text not in candidates:
                candidates.append(text)
        elif isinstance(value, dict):
            try:
                rendered = json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError):
                return
            if rendered not in candidates:
                candidates.append(rendered)

    content = message.get("content")
    if isinstance(content, str):
        add_value(content)
    elif isinstance(content, dict):
        add_value(content)
    elif isinstance(content, list):
        text_parts: list[str] = []
        json_parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                text_parts.append(part)
            elif isinstance(part, dict):
                part_type = str(part.get("type") or "").lower()
                if isinstance(part.get("text"), str):
                    text_parts.append(part["text"])
                elif isinstance(part.get("content"), str):
                    text_parts.append(part["content"])
                elif part_type in {"json", "output_json"}:
                    value = part.get("json", part.get("value"))
                    if isinstance(value, dict):
                        json_parts.append(json.dumps(value, ensure_ascii=False))
        joined = "\n".join(item.strip() for item in text_parts if item.strip()).strip()
        if joined:
            add_value(joined)
        for item in json_parts:
            add_value(item)

    # Some OpenRouter reasoning models return an empty/null content field but
    # include a structured final object in a reasoning-compatible field. These
    # are fallback candidates only; plain reasoning prose is never an approval.
    add_value(message.get("output_text"))
    add_value(message.get("reasoning"))
    reasoning_details = message.get("reasoning_details")
    if isinstance(reasoning_details, list):
        detail_text = "\n".join(
            item.get("text", "") for item in reasoning_details
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        ).strip()
        add_value(detail_text)
    return candidates


def _run_provider(provider: dict[str, Any], evidence: dict[str, Any], *,
                  expected_side: str, market_type: str,
                  http_post: Callable[..., Any] | None = None) -> dict[str, Any]:
    if not _reserve_provider_budget(provider["id"]):
        return _failure(provider, "RATE_LIMITED")
    payload = {
        "model": provider["model"],
        "messages": _ai._prompt_messages(evidence),
        "temperature": 0.1,
        "max_tokens": 1200,
    }
    headers = {
        "Authorization": "Bearer " + provider["key"],
        "Content-Type": "application/json",
    }
    if provider["id"] == "openrouter":
        headers["HTTP-Referer"] = os.getenv(
            "RENDER_EXTERNAL_URL", "https://crypto-super-radar.onrender.com"
        )
        headers["X-Title"] = "CRYPTO SUPER RADAR AI Supervisor"
    post = http_post or requests.post
    started = time.monotonic()
    http_status = None
    latency_ms = 0
    try:
        response = post(
            provider["url"], headers=headers, json=payload,
            timeout=(8, 35), allow_redirects=False,
        )
        latency_ms = int((time.monotonic() - started) * 1000)
        http_status = int(getattr(response, "status_code", 0) or 0)
        if http_status != 200:
            status = "RATE_LIMITED" if http_status in {402, 429} else "UNKNOWN"
            return _failure(provider, status, http_status=http_status, latency_ms=latency_ms)
        body = response.json()
        choices = body.get("choices") if isinstance(body, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError("Missing AI response choices")
        message = choices[0].get("message")
        candidates = _message_text_candidates(message)
        parsed = None
        parse_errors = []
        for candidate in candidates:
            if not candidate or len(candidate) > _ai.MAX_RESPONSE_CHARS:
                continue
            try:
                parsed = _ai._extract_json(candidate)
                break
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                parse_errors.append(type(exc).__name__)
        if parsed is None:
            raise ValueError(
                "AI response content contains no valid JSON review object"
                + (":" + ",".join(parse_errors[:3]) if parse_errors else "")
            )
        returned_model = body.get("model") if isinstance(body, dict) else None
        if not isinstance(returned_model, str) or not returned_model.strip():
            return _failure(
                provider, "MODEL_UNCONFIRMED",
                http_status=http_status, latency_ms=latency_ms,
            )
        if normalize_groq_model_id(returned_model) != normalize_groq_model_id(provider["model"]):
            result = _failure(
                provider, "MODEL_MISMATCH",
                http_status=http_status, latency_ms=latency_ms,
            )
            result["returned_model"] = returned_model[:160]
            return result
        review = _ai._validated_review(
            parsed, provider["model"], str(evidence.get("asset") or "unknown"),
            expected_side=expected_side, market_type=market_type,
        )
        usage = body.get("usage") if isinstance(body, dict) else None
        total_tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
        if isinstance(total_tokens, bool) or not isinstance(total_tokens, int) or total_tokens < 0:
            total_tokens = None
        review.update({
            "provider": provider["label"],
            "provider_id": provider["id"],
            "model": provider["model"],
            "returned_model": returned_model[:160],
            "model_verified": True,
            "response_validated": True,
            "response_id": (str(body.get("id"))[:200] if isinstance(body, dict) and body.get("id") is not None else None),
            "confidence": (parsed.get("confidence", parsed.get("confidence_score")) if isinstance(parsed, dict) and isinstance(parsed.get("confidence", parsed.get("confidence_score")), (int, float)) and not isinstance(parsed.get("confidence", parsed.get("confidence_score")), bool) else None),
            "http_status": http_status,
            "latency_ms": latency_ms,
            "total_tokens": total_tokens,
            "cost_usd": 0.0,
        })
        return review
    except Exception as exc:
        return _failure(
            provider, "UNKNOWN", http_status=http_status, latency_ms=latency_ms,
            error_type=type(exc).__name__,
        )


def run_ai_supervisor(result: Any, asset: Any = None, *,
                      http_post: Callable[..., Any] | None = None,
                      bypass_cache: bool = True) -> dict[str, Any]:
    """Require a two-provider independent approval; any valid veto blocks entry."""
    del bypass_cache  # Provider reviews are always fresh; no approval cache is used.
    configs = _configured_providers()
    if len(configs) < MIN_INDEPENDENT_APPROVALS:
        status = ai_supervisor_status()
        return {
            "provider": status["provider"],
            "model": status["model"],
            "status": "PROVIDERS_INSUFFICIENT",
            "status_fa": status["status_fa"],
            "configured_provider_count": len(configs),
            "required_approvals": MIN_INDEPENDENT_APPROVALS,
            "provider_reviews": [],
            "paper_entry_eligible": False,
            "orders_submitted": False,
            "trade_executed": False,
            "cost_usd": 0.0,
        }

    asset_name = str(getattr(asset, "raw", asset) or getattr(result, "asset", "unknown"))
    market_type = (
        "perpetual" if getattr(asset, "market_type", None) == "perp"
        or asset_name.lower().startswith("perp:") else "spot"
    )
    expected_side = str(
        getattr(getattr(result, "signal", None), "value", getattr(result, "signal", "UNKNOWN"))
    ).upper().replace(" ", "_")
    if expected_side not in {"LONG", "SHORT"}:
        return {
            "provider": "Independent Multi-Provider AI Supervisor",
            "model": "NVIDIA Nemotron + Gemini 3.8 Flash + Groq GPT-OSS 20B",
            "status": "VETO",
            "status_fa": "سیگنال جهت‌دار معتبر برای بازبینی ورود وجود ندارد.",
            "paper_entry_eligible": False,
            "orders_submitted": False,
            "trade_executed": False,
            "cost_usd": 0.0,
        }

    native_review = _ai.build_native_agent_council_review(result)
    if native_review.get("status") != "APPROVED":
        return {
            "provider": "Independent Multi-Provider AI Supervisor",
            "model": "NVIDIA Nemotron + Gemini 3.8 Flash + Groq GPT-OSS 20B",
            "status": "VETO" if native_review.get("status") == "VETO" else "UNKNOWN",
            "status_fa": "شورای شواهد بومی رادار تأیید کامل نداده است؛ مدل‌های خارجی فراخوانی نشدند.",
            "native_council": native_review,
            "paper_entry_eligible": False,
            "orders_submitted": False,
            "trade_executed": False,
            "cost_usd": 0.0,
        }

    evidence = _ai._build_review_input(result, asset)
    if not isinstance(evidence, dict):
        return {
            "provider": "Independent Multi-Provider AI Supervisor",
            "model": "NVIDIA Nemotron + Gemini 3.8 Flash + Groq GPT-OSS 20B",
            "status": "UNKNOWN",
            "status_fa": "ساخت شواهد پاک‌سازی‌شده برای ناظر ناموفق بود.",
            "paper_entry_eligible": False,
            "orders_submitted": False,
            "trade_executed": False,
            "cost_usd": 0.0,
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(configs)) as pool:
        futures = [
            pool.submit(
                _run_provider, provider, evidence,
                expected_side=expected_side, market_type=market_type,
                http_post=http_post,
            )
            for provider in configs
        ]
        reviews = [future.result() for future in futures]

    vetoes = [review for review in reviews if review.get("status") == "VETO"]
    approvals = [
        review for review in reviews
        if review.get("status") == "APPROVED"
        and review.get("model_verified") is True
        and review.get("response_validated") is True
        and review.get("paper_entry_eligible") is True
    ]
    if vetoes:
        final_status = "VETO"
        status_fa = "حداقل یک ناظر مستقل با شواهد معتبر ورود را وتو کرد؛ سفارش ممنوع است."
    elif len(approvals) >= MIN_INDEPENDENT_APPROVALS:
        final_status = "APPROVED"
        status_fa = f"{len(approvals)} ناظر مستقل از {len(configs)} ارائه‌دهنده تأیید معتبر دادند."
    else:
        final_status = "UNKNOWN"
        status_fa = (
            f"فقط {len(approvals)} تأیید معتبر دریافت شد؛ حداقل "
            f"{MIN_INDEPENDENT_APPROVALS} تأیید مستقل لازم است. ورود مسدود است."
        )

    compact_reviews = []
    for review in reviews:
        compact_reviews.append({
            key: review.get(key) for key in (
                "provider", "provider_id", "model", "returned_model", "status",
                "final_rating", "trader_proposal", "risk_manager_verdict",
                "portfolio_manager_verdict", "risk_flags", "rationale_fa",
                "http_status", "latency_ms", "total_tokens",
                "model_verified", "response_validated", "response_id", "confidence",
            ) if key in review
        })
    rationale_parts = [
        f"{review.get('provider')}: {review.get('rationale_fa') or review.get('status')}"
        for review in reviews
    ]
    latency_values = [
        int(review.get("latency_ms") or 0) for review in reviews
        if isinstance(review.get("latency_ms"), (int, float))
    ]
    token_values = [
        int(review.get("total_tokens") or 0) for review in reviews
        if isinstance(review.get("total_tokens"), int)
    ]
    return {
        "provider": "Independent Multi-Provider AI Supervisor",
        "model": " | ".join(item["model"] for item in configs),
        "returned_model": " | ".join(
            str(review.get("returned_model")) for review in approvals
            if review.get("returned_model")
        ),
        "status": final_status,
        "status_fa": status_fa,
        "final_rating": "MULTI_PROVIDER_QUORUM" if final_status == "APPROVED" else final_status,
        "rationale_fa": "؛ ".join(rationale_parts)[:3000],
        "provider_reviews": compact_reviews,
        "configured_provider_count": len(configs),
        "successful_provider_count": sum(
            review.get("response_validated") is True for review in reviews
        ),
        "approved_provider_count": len(approvals),
        "veto_provider_count": len(vetoes),
        "required_approvals": MIN_INDEPENDENT_APPROVALS,
        "decision_rule": "TWO_INDEPENDENT_APPROVALS_REQUIRED; ANY_VALID_VETO_BLOCKS",
        "model_verified": len(approvals) >= MIN_INDEPENDENT_APPROVALS,
        "response_validated": len(approvals) >= MIN_INDEPENDENT_APPROVALS,
        "latency_ms": max(latency_values) if latency_values else 0,
        "total_tokens": sum(token_values),
        "cost_usd": 0.0,
        "paper_entry_eligible": final_status == "APPROVED",
        "orders_submitted": False,
        "trade_executed": False,
    }
# Staging-only one-cycle verification marker; no execution or risk logic changes.
