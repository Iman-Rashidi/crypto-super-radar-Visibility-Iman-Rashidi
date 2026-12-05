from __future__ import annotations

import json
import os
import threading
import unittest
from unittest.mock import patch

from crypto_super_radar.ai_supervisor import (
    _groq_json_review, _message_text_candidates, ai_supervisor_status, run_ai_supervisor,
)
from crypto_super_radar.ai_second_opinion import DEFAULT_FREE_MODEL
from test_ai_second_opinion import valid_result, valid_document


class MultiProviderAIApproval:
    def __init__(self, provider_model: str, document: dict, status_code: int = 200):
        self.status_code = status_code
        self.provider_model = provider_model
        self.document = document

    def json(self):
        return {
            "model": self.provider_model,
            "usage": {"total_tokens": 75},
            "choices": [{"message": {"content": json.dumps(self.document, ensure_ascii=False)}}],
        }


class GroqStructuredResponseParsingTests(unittest.TestCase):
    def _response(self, message):
        return type("Response", (), {
            "status_code": 200,
            "json": lambda _self: {
                "model": "openai/gpt-oss-20b",
                "choices": [{"message": message}],
            },
        })()

    def test_groq_uses_structured_text_parts_when_content_is_not_a_string(self):
        document = {
            "decision": "APPROVE", "expected_side": "LONG", "trader_proposal": "LONG",
            "signal_id": "test-signal", "elliott_wave_phase": "WAVE_3_CONFIRMED",
            "elliott_wave_direction": "BULLISH", "reason": "Evidence validated",
        }
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}, clear=True), patch(
            "crypto_super_radar.ai_supervisor._ai._post_groq_with_rate_limit",
            return_value=self._response({"content": [
                {"type": "text", "text": "Decision follows: "},
                {"type": "text", "text": json.dumps(document)},
            ]}),
        ):
            result = _groq_json_review("system", {"signal_id": "test-signal"})
        self.assertTrue(result["response_validated"])
        self.assertTrue(result["model_verified"])
        self.assertEqual(result["document"], document)

    def test_groq_uses_reasoning_json_only_when_final_content_is_empty(self):
        document = {
            "decision": "VETO", "expected_side": "SHORT", "trader_proposal": "SHORT",
            "signal_id": "test-signal", "elliott_wave_phase": "WAVE_3_CONFIRMED",
            "elliott_wave_direction": "BEARISH", "reason": "Insufficient evidence",
        }
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}, clear=True), patch(
            "crypto_super_radar.ai_supervisor._ai._post_groq_with_rate_limit",
            return_value=self._response({"content": None, "reasoning": json.dumps(document)}),
        ):
            result = _groq_json_review("system", {"signal_id": "test-signal"})
        self.assertTrue(result["response_validated"])
        self.assertEqual(result["document"], document)

    def test_groq_recovers_valid_raw_json_when_response_json_decoder_raises(self):
        document = {
            "decision": "APPROVE", "expected_side": "LONG", "trader_proposal": "LONG",
            "signal_id": "test-signal", "elliott_wave_phase": "WAVE_3_CONFIRMED",
            "elliott_wave_direction": "BULLISH", "reason": "Recovered from raw body",
        }
        envelope = json.dumps({
            "model": "openai/gpt-oss-20b",
            "choices": [{"message": {"content": json.dumps(document)}}],
        })
        def broken_json(_self):
            raise ValueError("simulated JSON decoder failure")
        response = type("RawResponse", (), {
            "status_code": 200, "text": envelope, "json": broken_json,
        })()
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}, clear=True), patch(
            "crypto_super_radar.ai_supervisor._ai._post_groq_with_rate_limit",
            return_value=response,
        ):
            result = _groq_json_review("system", {"signal_id": "test-signal"})
        self.assertTrue(result["response_validated"])
        self.assertTrue(result["model_verified"])
        self.assertEqual(result["document"], document)

    def test_groq_recovers_wrapped_raw_json_after_strict_decode_failure(self):
        document = {"decision": "VETO", "signal_id": "test-signal"}
        envelope = (
            "Provider response envelope follows:\\n"
            "```json\\n"
            + json.dumps({"model": "openai/gpt-oss-20b",
                "choices": [{"message": {"content": json.dumps(document)}}]})
            + "\\n```"
        )
        def broken_json(_self):
            raise ValueError("simulated JSON decoder failure")
        response = type("WrappedRawResponse", (), {
            "status_code": 200, "text": envelope, "json": broken_json,
        })()
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}, clear=True), patch(
            "crypto_super_radar.ai_supervisor._ai._post_groq_with_rate_limit",
            return_value=response,
        ):
            result = _groq_json_review("system", {"signal_id": "test-signal"})
        self.assertTrue(result["response_validated"])
        self.assertEqual(result["document"], document)

    def test_groq_unrecoverable_raw_body_returns_bounded_error_not_value_error(self):
        def broken_json(_self):
            raise ValueError("simulated JSON decoder failure")
        response = type("InvalidRawResponse", (), {
            "status_code": 200, "text": "not a JSON response", "json": broken_json,
        })()
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}, clear=True), patch(
            "crypto_super_radar.ai_supervisor._ai._post_groq_with_rate_limit",
            return_value=response,
        ):
            result = _groq_json_review("system", {"signal_id": "test-signal"})
        self.assertFalse(result["response_validated"])
        self.assertEqual(result["error_type"], "GROQ_RESPONSE_BODY_INVALID")
        self.assertEqual(result["http_status"], 200)

    def test_groq_invalid_response_fails_closed_with_safe_diagnostic(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}, clear=True), patch(
            "crypto_super_radar.ai_supervisor._ai._post_groq_with_rate_limit",
            return_value=self._response({"content": "No structured decision"}),
        ):
            result = _groq_json_review("system", {"signal_id": "test-signal"})
        self.assertFalse(result["response_validated"])
        self.assertEqual(result["http_status"], 200)
        self.assertEqual(result["error_code"], "GROQ_RESPONSE_JSON_MISSING")


class MultiProviderSupervisorTests(unittest.TestCase):
    def setUp(self):
        from crypto_super_radar import ai_supervisor
        with ai_supervisor._REQUEST_LOCK:
            ai_supervisor._DAILY_CALLS.clear()
            ai_supervisor._MINUTE_CALLS.clear()

    def test_extracts_json_split_across_structured_content_text_parts(self):
        document = valid_document()
        serialized = json.dumps(document, ensure_ascii=False)
        split_at = serialized.index('"final_rating"')
        candidates = _message_text_candidates({
            "content": [
                {"type": "text", "text": serialized[:split_at]},
                {"type": "text", "text": serialized[split_at:]},
                {"type": "image", "image_url": {"url": "ignored"}},
            ],
            "reasoning": "This must not replace valid final content.",
        })
        self.assertTrue(candidates)
        from crypto_super_radar.ai_second_opinion import _extract_json
        self.assertEqual(_extract_json(candidates[0]), document)

    def test_uses_reasoning_json_only_when_final_content_is_empty(self):
        document = valid_document()
        candidates = _message_text_candidates({
            "content": None,
            "reasoning": json.dumps(document, ensure_ascii=False),
        })
        self.assertTrue(candidates)
        from crypto_super_radar.ai_second_opinion import _extract_json
        self.assertEqual(_extract_json(candidates[0]), document)

    def test_ignores_non_text_content_parts_and_plain_reasoning(self):
        candidates = _message_text_candidates({
            "content": [{"type": "image", "image_url": {"url": "ignored"}}],
            "reasoning": "I considered the market but have no final JSON.",
        })
        from crypto_super_radar.ai_second_opinion import _extract_json
        self.assertTrue(candidates)
        with self.assertRaises(ValueError):
            _extract_json(candidates[-1])

    def test_status_counts_configured_providers_without_exposing_secrets(self):
        with patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "openrouter-secret",
            "GEMINI_API_KEY": "gemini-secret",
        }, clear=True):
            status = ai_supervisor_status()
        self.assertEqual(status["configured_provider_count"], 2)
        self.assertTrue(status["configured"])
        self.assertEqual(status["status"], "READY")
        rendered = json.dumps(status)
        self.assertNotIn("openrouter-secret", rendered)
        self.assertNotIn("gemini-secret", rendered)

    def test_one_provider_never_has_authority_to_approve(self):
        calls = []
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "one-secret"}, clear=True):
            result = run_ai_supervisor(
                valid_result(), "perp:BTCUSDT",
                http_post=lambda *args, **kwargs: calls.append(args) or None,
            )
        self.assertEqual(result["status"], "PROVIDERS_INSUFFICIENT")
        self.assertFalse(result["paper_entry_eligible"])
        self.assertEqual(calls, [])

    def test_two_independent_model_approvals_authorize_only_the_ai_gate(self):
        captured = []
        lock = threading.Lock()

        def fake_post(url, headers, json, timeout, allow_redirects=False):
            with lock:
                captured.append((url, headers, json))
            if "openrouter.ai" in url:
                model = DEFAULT_FREE_MODEL
            elif "googleapis.com" in url:
                model = "gemini-3.8-flash"
            else:
                model = "openai/gpt-oss-20b"
            return MultiProviderAIApproval(model, valid_document())

        with patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "openrouter-secret",
            "GEMINI_API_KEY": "gemini-secret",
        }, clear=True):
            result = run_ai_supervisor(valid_result(), "perp:BTCUSDT", http_post=fake_post)

        self.assertEqual(result["status"], "APPROVED")
        self.assertTrue(result["paper_entry_eligible"])
        self.assertEqual(result["approved_provider_count"], 2)
        self.assertFalse(result["orders_submitted"])
        self.assertFalse(result["trade_executed"])
        self.assertEqual(len(captured), 2)
        body = json.dumps(result)
        self.assertNotIn("openrouter-secret", body)
        self.assertNotIn("gemini-secret", body)
        for url, headers, payload in captured:
            serialized = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn("private_key", serialized)
            self.assertNotIn("wallet_address", serialized)
            self.assertTrue(headers["Authorization"].startswith("Bearer "))

    def test_any_valid_veto_overrides_another_provider_approval(self):
        def fake_post(url, headers, json, timeout, allow_redirects=False):
            model = DEFAULT_FREE_MODEL if "openrouter.ai" in url else "gemini-3.8-flash"
            document = valid_document()
            if "googleapis.com" in url:
                document = valid_document(rating="Hold", proposal="NO_TRADE")
            return MultiProviderAIApproval(model, document)

        with patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "openrouter-secret",
            "GEMINI_API_KEY": "gemini-secret",
        }, clear=True):
            result = run_ai_supervisor(valid_result(), "perp:BTCUSDT", http_post=fake_post)

        self.assertEqual(result["status"], "VETO")
        self.assertFalse(result["paper_entry_eligible"])
        self.assertEqual(result["veto_provider_count"], 1)

    def test_one_approval_plus_one_provider_failure_is_not_enough(self):
        def fake_post(url, headers, json, timeout, allow_redirects=False):
            if "openrouter.ai" in url:
                return MultiProviderAIApproval(DEFAULT_FREE_MODEL, valid_document())
            return MultiProviderAIApproval("gemini-3.8-flash", {}, status_code=429)

        with patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "openrouter-secret",
            "GEMINI_API_KEY": "gemini-secret",
        }, clear=True):
            result = run_ai_supervisor(valid_result(), "perp:BTCUSDT", http_post=fake_post)

        self.assertEqual(result["status"], "UNKNOWN")
        self.assertFalse(result["paper_entry_eligible"])
        self.assertEqual(result["approved_provider_count"], 1)

    def test_native_council_veto_prevents_all_external_provider_calls(self):
        candidate = valid_result()
        candidate.gates[0].status = "UNKNOWN"
        calls = []
        with patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "openrouter-secret",
            "GEMINI_API_KEY": "gemini-secret",
        }, clear=True):
            result = run_ai_supervisor(
                candidate, "perp:BTCUSDT",
                http_post=lambda *args, **kwargs: calls.append(args),
            )
        self.assertIn(result["status"], {"VETO", "UNKNOWN"})
        self.assertFalse(result["paper_entry_eligible"])
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()


class Challenge1V2EasyDemoGroqApprovalTests(unittest.TestCase):
    def test_single_verified_groq_can_approve_with_elliott_as_advisory_context(self):
        from types import SimpleNamespace
        from crypto_super_radar.ai_supervisor import run_challenge1_v2_supervisor_reviews

        review = {
            "provider": "Groq",
            "model": "openai/gpt-oss-20b",
            "returned_model": "openai/gpt-oss-20b",
            "status": "APPROVED",
            "paper_entry_eligible": True,
            "request_attempted": True,
            "response_source": "LIVE_API",
            "response_validated": True,
            "model_verified": True,
            "expected_side": "LONG",
            "trader_proposal": "LONG",
            "elliott_wave_phase": "NO_RULE_VALID_IMPULSE",
            "elliott_wave_direction": "AMBIGUOUS",
        }
        analysis = SimpleNamespace(
            signal="LONG",
            metrics={
                "execution_profile": "CHALLENGE_1_V2",
                "challenge1_v2_evidence": {
                    "elliott_wave": {
                        "phase": "NO_RULE_VALID_IMPULSE",
                        "pattern": "AMBIGUOUS",
                        "wave_alignment": "UNCONFIRMED",
                    }
                },
            },
        )
        with patch.dict(os.environ, {
            "CHALLENGE_1_V2_EASY_DEMO_ENTRY_MODE": "true",
            "BLOFIN_DEMO_TRADING_ENABLED": "true",
        }), patch("crypto_super_radar.ai_supervisor._ai.run_independent_ai_supervisor",
                  return_value=review):
            result = run_challenge1_v2_supervisor_reviews(
                analysis, "perp:BTCUSDT", signal_id="easy-demo-test"
            )
        self.assertTrue(result["approved"])
        self.assertEqual(result["ai_consensus"]["status"], "APPROVED_WITH_GROQ_ADVISORY")
        self.assertTrue(result["ai_consensus"]["reviewer_approved"])
        self.assertTrue(result["ai_consensus"]["technical_approved"])
        self.assertTrue(result["ai_consensus"]["demo_advisory_mode"])
        self.assertTrue(result["ai_consensus"]["groq_approval_positive"])
        self.assertTrue(result["ai_consensus"]["single_reviewer_approval"])
        self.assertTrue(result["ai_consensus"]["elliott_is_advisory"])


class GroqParserFallbackRegressionTests(unittest.TestCase):
    def _call(self, message):
        response = type("Response", (), {
            "status_code": 200,
            "json": lambda _self: {
                "model": "openai/gpt-oss-20b",
                "choices": [{"message": message}],
            },
        })()
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}, clear=True), patch(
            "crypto_super_radar.ai_supervisor._ai._post_groq_with_rate_limit",
            return_value=response,
        ):
            return _groq_json_review("system", {"signal_id": "test-signal"})

    def test_missing_content_returns_stable_error_code_not_value_error(self):
        result = self._call({"content": None})
        self.assertFalse(result["response_validated"])
        self.assertEqual(result["error_type"], "GROQ_RESPONSE_CONTENT_MISSING")
        self.assertNotEqual(result["error_type"], "ValueError")

    def test_non_json_content_returns_stable_error_code_not_value_error(self):
        result = self._call({"content": "The answer is unavailable."})
        self.assertFalse(result["response_validated"])
        self.assertEqual(result["error_type"], "GROQ_RESPONSE_JSON_MISSING")

    def test_json_object_in_markdown_fence_is_recovered(self):
        document = {"decision": "VETO", "signal_id": "test-signal"}
        result = self._call({"content": "```json\n" + json.dumps(document) + "\n```"})
        self.assertTrue(result["response_validated"])
        self.assertEqual(result["document"], document)

    def test_structured_json_content_part_is_recovered(self):
        document = {"decision": "VETO", "signal_id": "test-signal"}
        result = self._call({"content": [{"type": "json", "json": document}]})
        self.assertTrue(result["response_validated"])
        self.assertEqual(result["document"], document)


class GroqJsonHardeningEightTests(unittest.TestCase):
    def _response(self, message, *, model="openai/gpt-oss-20b", finish_reason="stop", status=200):
        return type("Response", (), {
            "status_code": status,
            "json": lambda _self: {
                "model": model,
                "choices": [{"finish_reason": finish_reason, "message": message}],
            },
        })()

    def _run(self, responses, *, capture=None):
        queue = list(responses)
        def fake_post(*args, **kwargs):
            if capture is not None:
                capture.append(dict(kwargs["payload"]))
            return queue.pop(0)
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}, clear=True), patch(
            "crypto_super_radar.ai_supervisor._ai._post_groq_with_rate_limit",
            side_effect=fake_post,
        ):
            return _groq_json_review("Return the review", {"signal_id": "test-signal"})

    def test_01_clean_json_in_content_and_required_request_controls(self):
        doc = {"decision": "APPROVE", "signal_id": "test-signal"}
        captures = []
        result = self._run([self._response({"content": json.dumps(doc)})], capture=captures)
        self.assertTrue(result["response_validated"])
        self.assertEqual(result["document"], doc)
        request = captures[0]
        self.assertEqual(request["response_format"], {"type": "json_object"})
        self.assertEqual(request["reasoning_effort"], "low")
        self.assertEqual(request["max_completion_tokens"], 2048)
        self.assertEqual(request["temperature"], 0)

    def test_02_json_inside_markdown_code_fence(self):
        doc = {"decision": "VETO", "signal_id": "test-signal"}
        fence = chr(96) * 3
        result = self._run([self._response({"content": fence + "json\\n" + json.dumps(doc) + "\\n" + fence})])
        self.assertTrue(result["response_validated"])
        self.assertEqual(result["document"], doc)

    def test_03_think_tags_are_removed_before_json_extraction(self):
        doc = {"decision": "APPROVE", "signal_id": "test-signal"}
        content = "<think>internal reasoning with braces {not json}</think>\\n" + json.dumps(doc)
        result = self._run([self._response({"content": content})])
        self.assertTrue(result["response_validated"])
        self.assertEqual(result["document"], doc)

    def test_04_empty_content_uses_json_from_reasoning(self):
        doc = {"decision": "VETO", "signal_id": "test-signal"}
        result = self._run([self._response({"content": "", "reasoning": "<think>" + json.dumps(doc) + "</think>"})])
        self.assertTrue(result["response_validated"])
        self.assertEqual(result["document"], doc)
        self.assertTrue(result["reasoning_present"])

    def test_05_finish_reason_length_is_reported_and_fails_closed(self):
        partial = '{"decision":"APPROVE","signal_id":'
        result = self._run([
            self._response({"content": partial}, finish_reason="length"),
            self._response({"content": partial}, finish_reason="length"),
            self._response({"content": partial}, model="qwen/qwen3.8-27b", finish_reason="length"),
        ])
        self.assertFalse(result["response_validated"])
        self.assertEqual(result["error_type"], "GROQ_RESPONSE_TRUNCATED")
        self.assertEqual(result["finish_reason"], "length")

    def test_06_retries_primary_once_then_uses_approved_fallback(self):
        doc = {"decision": "APPROVE", "signal_id": "test-signal"}
        captures = []
        result = self._run([
            self._response({"content": "not json"}),
            self._response({"content": "still not json"}),
            self._response({"content": json.dumps(doc)}, model="qwen/qwen3.8-27b"),
        ], capture=captures)
        self.assertTrue(result["response_validated"])
        self.assertEqual([x["model"] for x in captures], [
            "openai/gpt-oss-20b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"
        ])

    def test_07_no_json_after_all_attempts_remains_fail_closed(self):
        result = self._run([
            self._response({"content": "no json"}),
            self._response({"content": "still no json"}),
            self._response({"content": "also no json"}, model="qwen/qwen3.8-27b"),
        ])
        self.assertFalse(result["response_validated"])
        self.assertFalse(result["model_verified"])
        self.assertEqual(result["error_type"], "GROQ_RESPONSE_JSON_MISSING")

    def test_08_http_400_json_mode_retries_same_model_without_response_format(self):
        doc = {"decision": "VETO", "signal_id": "test-signal"}
        captures = []
        result = self._run([
            self._response({"content": "unsupported"}, status=400),
            self._response({"content": json.dumps(doc)}),
        ], capture=captures)
        self.assertTrue(result["response_validated"])
        self.assertIn("response_format", captures[0])
        self.assertNotIn("response_format", captures[1])
        self.assertEqual(captures[1]["model"], "openai/gpt-oss-20b")

    def test_09_qwen_http_400_retry_drops_json_mode_and_reasoning_effort(self):
        doc = {"decision": "VETO", "signal_id": "test-signal"}
        captures = []
        result = self._run([
            self._response({"content": "not json"}),
            self._response({"content": "still not json"}),
            self._response({"content": "unsupported"}, model="qwen/qwen3.8-27b", status=400),
            self._response({"content": json.dumps(doc)}, model="qwen/qwen3.8-27b"),
        ], capture=captures)
        self.assertTrue(result["response_validated"])
        self.assertEqual(result["document"], doc)
        self.assertEqual(captures[2]["model"], "qwen/qwen3.8-27b")
        self.assertIn("response_format", captures[2])
        self.assertEqual(captures[2]["reasoning_effort"], "low")
        self.assertEqual(captures[3]["model"], "qwen/qwen3.8-27b")
        self.assertNotIn("response_format", captures[3])
        self.assertNotIn("reasoning_effort", captures[3])
        self.assertEqual(captures[3]["max_completion_tokens"], 2048)
        self.assertEqual(captures[3]["temperature"], 0)
