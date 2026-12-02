from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from crypto_super_radar.ai_supervisor import GROQ_ALLOWED_MODELS, run_challenge1_v2_supervisor_reviews
from crypto_super_radar.blofin_demo_executor import GROQ_ALLOWED_MODELS as EXECUTOR_GROQ_ALLOWED_MODELS


def valid_approval():
    return {
        "status": "APPROVED",
        "paper_entry_eligible": True,
        "request_attempted": True,
        "response_source": "LIVE_API",
        "response_validated": True,
        "model_verified": True,
        "model": "openai/gpt-oss-20b",
        "returned_model": "openai/gpt-oss-20b",
        "provider": "Groq",
        "expected_side": "LONG",
        "trader_proposal": "LONG",
        "elliott_wave_phase": "WAVE_3_CONFIRMED",
        "elliott_wave_direction": "BULLISH",
    }


def analysis():
    return SimpleNamespace(
        signal=SimpleNamespace(value="LONG"),
        metrics={
            "execution_profile": "CHALLENGE_1_V2",
            "challenge1_v2_evidence": {
                "elliott_wave": {
                    "phase": "WAVE_3_CONFIRMED",
                    "pattern": "BULLISH",
                }
            },
        },
    )


class Challenge1V2SingleGroqReviewerTests(unittest.TestCase):
    def invoke(self, groq_review):
        primary_calls = []
        with patch.dict(os.environ, {}, clear=True):
            result = run_challenge1_v2_supervisor_reviews(
                analysis(), "perp:BTCUSDT",
                primary_reviewer=lambda *_args, **_kwargs: primary_calls.append("nemotron"),
                second_reviewer=lambda *_args, **_kwargs: groq_review,
            )
        self.assertEqual(primary_calls, [])
        return result

    def test_groq_alone_can_approve_only_after_live_model_and_wave_validation(self):
        result = self.invoke(valid_approval())
        self.assertTrue(result["approved"])
        self.assertEqual(result["status"], "APPROVED_BY_GROQ")
        self.assertEqual(
            result["ai_consensus"]["decision"],
            "AUTHORIZE_DEMO_EXECUTION_WITH_ONE_REVIEWER",
        )
        self.assertTrue(result["ai_consensus"]["single_reviewer_approval"])
        self.assertFalse(result["ai_consensus"]["two_reviewer_approval"])
        self.assertEqual(result["ai_consensus"]["verified_approval_count"], 1)
        self.assertEqual(len(result["ai_reviews"]), 1)
        self.assertEqual(result["ai_reviews"][0]["reviewer_id"], "groq")

    def test_non_groq_provider_or_unapproved_model_cannot_authorize(self):
        for changes in (
            {"provider": "OpenRouter"},
            {"model": "nvidia/nemotron-3-ultra-550b-a55b:free",
             "returned_model": "nvidia/nemotron-3-ultra-550b-a55b:free"},
        ):
            with self.subTest(changes=changes):
                result = self.invoke({**valid_approval(), **changes})
                self.assertFalse(result["approved"])
                self.assertEqual(result["ai_consensus"]["status"], "UNKNOWN")

    def test_groq_veto_or_rate_limit_always_blocks(self):
        veto = {**valid_approval(), "status": "VETO", "paper_entry_eligible": False}
        limited = {
            "provider": "Groq", "model": "openai/gpt-oss-20b",
            "returned_model": "openai/gpt-oss-20b", "status": "UNKNOWN",
            "http_status": 429, "request_attempted": True,
            "response_source": "LIVE_API", "response_validated": False,
            "model_verified": False, "paper_entry_eligible": False,
        }
        for review in (veto, limited):
            with self.subTest(status=review.get("status"), http=review.get("http_status")):
                result = self.invoke(review)
                self.assertFalse(result["approved"])
                self.assertNotEqual(result["ai_consensus"]["status"], "APPROVED_BY_GROQ")

    def test_no_trade_skips_the_reviewer_and_uses_the_same_allowlist_as_executor(self):
        no_trade = SimpleNamespace(
            signal=SimpleNamespace(value="NO_TRADE"),
            metrics={"execution_profile": "CHALLENGE_1_V2"},
        )

        def must_not_call(*_args, **_kwargs):
            self.fail("NO_TRADE must not invoke a Groq reviewer")

        with patch.dict(os.environ, {}, clear=True):
            result = run_challenge1_v2_supervisor_reviews(
                no_trade, "perp:BTCUSDT", second_reviewer=must_not_call,
            )
        self.assertEqual(result["status"], "NO_TRADE")
        self.assertEqual(result["ai_review"]["skip_reason_code"], "NO_DIRECTIONAL_SIGNAL")
        self.assertFalse(result["ai_review"]["request_attempted"])
        self.assertEqual(result["ai_consensus"]["decision"], "NO_TRADE_NO_AI_REQUEST")
        expected = frozenset({"openai/gpt-oss-20b", "qwen/qwen3.8-27b"})
        self.assertEqual(GROQ_ALLOWED_MODELS, expected)
        self.assertEqual(GROQ_ALLOWED_MODELS, EXECUTOR_GROQ_ALLOWED_MODELS)

    def test_missing_or_mismatched_wave_evidence_blocks_groq_approval(self):
        review = {**valid_approval(), "elliott_wave_direction": "BEARISH"}
        result = self.invoke(review)
        self.assertFalse(result["approved"])
        self.assertEqual(result["ai_consensus"]["status"], "NOT_APPROVED")


class OpenRouterFreeFallbackChainTests(unittest.TestCase):
    def test_chain_contains_only_free_models_and_keeps_primary_first(self):
        from crypto_super_radar.ai_second_opinion import (
            DEFAULT_FREE_MODEL, _openrouter_free_model_chain,
        )
        chain = _openrouter_free_model_chain()
        self.assertEqual(chain[0], DEFAULT_FREE_MODEL)
        self.assertGreaterEqual(len(chain), 3)
        self.assertEqual(len(chain), len(set(chain)))
        self.assertTrue(all(model.endswith(":free") for model in chain))

    def test_rate_limit_moves_to_next_free_model(self):
        from crypto_super_radar.ai_second_opinion import (
            DEFAULT_FREE_MODEL, _post_openrouter_with_fallback,
        )
        calls = []
        class Response:
            def __init__(self, status):
                self.status_code = status
        def post(_url, *, headers, json, timeout, allow_redirects):
            calls.append(json["model"])
            return Response(429 if len(calls) == 1 else 200)
        result = _post_openrouter_with_fallback(
            post, "https://openrouter.ai/api/v1/chat/completions",
            headers={}, payload={"model": DEFAULT_FREE_MODEL},
            timeout=(8, 35), allow_redirects=False,
        )
        self.assertEqual(result.status_code, 200)
        self.assertEqual(calls[0], DEFAULT_FREE_MODEL)
        self.assertEqual(calls[1], "nvidia/nemotron-3.5-lightning:free")

    def test_timeout_moves_to_next_free_model(self):
        import requests
        from crypto_super_radar.ai_second_opinion import (
            DEFAULT_FREE_MODEL, _post_openrouter_with_fallback,
        )
        calls = []
        class Response:
            status_code = 200
        def post(_url, *, headers, json, timeout, allow_redirects):
            calls.append(json["model"])
            if len(calls) == 1:
                raise requests.Timeout("test timeout")
            return Response()
        result = _post_openrouter_with_fallback(
            post, "https://openrouter.ai/api/v1/chat/completions",
            headers={}, payload={"model": DEFAULT_FREE_MODEL},
            timeout=(8, 35), allow_redirects=False,
        )
        self.assertEqual(result.status_code, 200)
        self.assertEqual(len(calls), 2)



from crypto_super_radar import ai_second_opinion as _ai_second_opinion


@unittest.skipUnless(
    hasattr(_ai_second_opinion, "_normalize_specialist_views"),
    "V2 specialist normalization implementation is being pushed in the paired commit",
)
class Challenge1V2SpecialistNormalizationTests(unittest.TestCase):
    def valid_v2_document(self):
        document = valid_approval()
        document.update({
            "specialist_views": {
                "market_regime": {"view": "BEARISH", "reason_fa": "رژیم نزولی است."},
                "technical": {"view": "BEARISH", "reason_fa": "ساختار نزولی است."},
                "news_sentiment": {"view": "NEUTRAL", "reason_fa": "داده احساسات خنثی است."},
                "bull_researcher": {"view": "OPPOSE", "reason_fa": "سناریوی صعودی رد شد."},
                "bear_researcher": {"view": "SUPPORT", "reason_fa": "سناریوی نزولی پشتیبانی می‌شود."},
                "trader": {"proposal": "SHORT", "reason_fa": "پیشنهاد فروش."},
                "risk_manager": {"verdict": "APPROVE", "reason_fa": "ریسک کنترل شده است."},
                "portfolio_manager": {"verdict": "APPROVE", "reason_fa": "حد پرتفوی رعایت شده است."},
            },
            "final_rating": "Sell",
            "risk_flags": [],
            "rationale_fa": "تحلیل مستقل مبتنی بر شواهد.",
            "wave_analyst": {
                "verdict": "SUPPORT", "phase": "WAVE_4_CONFIRMED",
                "direction": "BEARISH", "reason_fa": "موج با شواهد هم‌خوان است.",
            },
            # Keep inherited generic approval echoes consistent with this SHORT fixture.
            "expected_side": "SHORT",
            "trader_proposal": "SHORT",
            "elliott_wave_phase": "WAVE_4_CONFIRMED",
            "elliott_wave_direction": "BEARISH",
        })
        return document

    def validate(self, document):
        from crypto_super_radar.ai_second_opinion import _validated_v2_review
        return _validated_v2_review(
            document, "test-free-model", "perp:BTCUSDT",
            expected_side="SHORT",
            evidence={"elliott_wave": {"phase": "WAVE_4_CONFIRMED", "pattern": "BEARISH"}},
        )

    def test_v2_canonical_schema_is_accepted(self):
        result = self.validate(self.valid_v2_document())
        self.assertEqual(result["status"], "APPROVED")
        self.assertTrue(result["paper_entry_eligible"])

    def test_v2_specialist_analysis_aliases_and_abbreviated_roles_normalize(self):
        source = self.valid_v2_document()
        original = source.pop("specialist_views")
        source["specialist_analysis"] = {
            "regime": {"view": "BEAR", "reason": original["market_regime"]["reason_fa"]},
            "tech": {"verdict": "BEARISH", "analysis": original["technical"]["reason_fa"]},
            "sentiment": {"view": "NEUTRAL", "why": original["news_sentiment"]["reason_fa"]},
            "bull": {"stance": "OPPOSE", "rationale": original["bull_researcher"]["reason_fa"]},
            "bear_case": {"view": "SUPPORT", "reason_fa": original["bear_researcher"]["reason_fa"]},
            "trade": {"direction": "SHORT", "reason": original["trader"]["reason_fa"]},
            "risk": {"decision": "APPROVED", "analysis": original["risk_manager"]["reason_fa"]},
            "portfolio": {"status": "APPROVE", "explanation": original["portfolio_manager"]["reason_fa"]},
        }
        source["decision"] = "APPROVE"
        source["direction"] = "BEARISH"
        result = self.validate(source)
        self.assertEqual(result["status"], "APPROVED")
        self.assertEqual(result["trader_proposal"], "SHORT")
        self.assertEqual(result["risk_manager_verdict"], "APPROVE")
        self.assertEqual(result["portfolio_manager_verdict"], "APPROVE")
        self.assertEqual(result["declared_direction"], "SHORT")

    def test_v2_views_alias_is_accepted_but_missing_role_is_not_fabricated(self):
        source = self.valid_v2_document()
        source["views"] = source.pop("specialist_views")
        self.assertEqual(self.validate(source)["status"], "APPROVED")
        del source["views"]["bear_researcher"]
        with self.assertRaisesRegex(ValueError, "Required specialist views are missing"):
            self.validate(source)

    def test_v2_conflicting_alias_or_direction_fails_closed(self):
        source = self.valid_v2_document()
        source["specialist_analysis"] = dict(source["specialist_views"])
        source["specialist_analysis"]["trader"] = {"proposal": "LONG", "reason_fa": "جهت متناقض"}
        with self.assertRaisesRegex(ValueError, "Conflicting specialist view containers"):
            self.validate(source)
        source = self.valid_v2_document()
        source["direction"] = "LONG"
        with self.assertRaisesRegex(ValueError, "AI direction conflicts"):
            self.validate(source)

    def test_v2_declared_approval_cannot_override_risk_veto(self):
        source = self.valid_v2_document()
        source["specialist_views"]["risk_manager"]["verdict"] = "REJECT"
        source["decision"] = "APPROVE"
        with self.assertRaisesRegex(ValueError, "approval conflicts"):
            self.validate(source)
        source["decision"] = "VETO"
        result = self.validate(source)
        self.assertEqual(result["status"], "VETO")
        self.assertFalse(result["paper_entry_eligible"])

    def test_v2_prompt_contains_all_mandatory_specialist_keys(self):
        from crypto_super_radar.ai_second_opinion import _prompt_messages
        prompt = _prompt_messages({
            "execution_profile": "CHALLENGE_1_V2",
            "review_mode": "CHALLENGE_1_V2_MULTI_TIMEFRAME_REVIEW",
            "expected_side": "SHORT",
            "elliott_wave": {"phase": "WAVE_4_CONFIRMED", "pattern": "BEARISH"},
        })[0]["content"]
        for key in (
            '"specialist_views"', '"market_regime"', '"technical"',
            '"news_sentiment"', '"bull_researcher"', '"bear_researcher"',
            '"trader"', '"risk_manager"', '"portfolio_manager"',
            '"wave_analyst"', '"final_rating"', '"risk_flags"', '"rationale_fa"',
        ):
            self.assertIn(key, prompt)


if __name__ == "__main__":
    unittest.main()


class Challenge1V2SupervisorEchoNormalizationTests(unittest.TestCase):
    def test_approved_groq_echoes_are_normalized_and_missing_wave_labels_use_evidence(self):
        candidate = SimpleNamespace(
            signal=SimpleNamespace(value="SHORT"),
            metrics={
                "execution_profile": "CHALLENGE_1_V2",
                "challenge1_v2_evidence": {
                    "elliott_wave": {
                        "phase": "WAVE_4_CONFIRMED",
                        "pattern": "BEARISH",
                    }
                },
            },
        )
        review = valid_approval()
        review.update({
            "status": "APPROVED",
            "paper_entry_eligible": True,
            "expected_side": "short",
            "trader_proposal": "short",
            "elliott_wave_phase": "Wave 4 Confirmed",
            "elliott_wave_direction": "downtrend",
        })
        with patch.dict(os.environ, {}, clear=True):
            result = run_challenge1_v2_supervisor_reviews(
                candidate, "perp:BTCUSDT", second_reviewer=lambda *_a, **_k: review,
            )
        self.assertTrue(result["approved"])
        self.assertEqual(result["ai_review"]["expected_side"], "SHORT")
        self.assertEqual(result["ai_review"]["trader_proposal"], "SHORT")
        self.assertEqual(result["ai_review"]["elliott_wave_phase"], "WAVE_4_CONFIRMED")
        self.assertEqual(result["ai_review"]["elliott_wave_direction"], "BEARISH")

    def test_approved_groq_review_fills_only_missing_wave_echo_from_evidence(self):
        candidate = SimpleNamespace(
            signal=SimpleNamespace(value="LONG"),
            metrics={
                "execution_profile": "CHALLENGE_1_V2",
                "challenge1_v2_evidence": {
                    "elliott_wave": {
                        "phase": "WAVE_3_CONFIRMED",
                        "pattern": "BULLISH",
                    }
                },
            },
        )
        review = valid_approval()
        review.pop("elliott_wave_phase")
        review.pop("elliott_wave_direction")
        with patch.dict(os.environ, {}, clear=True):
            result = run_challenge1_v2_supervisor_reviews(
                candidate, "perp:BTCUSDT", second_reviewer=lambda *_a, **_k: review,
            )
        self.assertTrue(result["approved"])
        self.assertEqual(result["ai_review"]["elliott_wave_phase"], "WAVE_3_CONFIRMED")
        self.assertEqual(result["ai_review"]["elliott_wave_direction"], "BULLISH")

class GroqResponseParsingRegressionTests(unittest.TestCase):
    def _review(self, message):
        from crypto_super_radar.ai_supervisor import _groq_json_review
        body = {"model": "openai/gpt-oss-20b", "choices": [{"message": message}]}
        response = SimpleNamespace(status_code=200, json=lambda: body)
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-key"}), patch(
            "crypto_super_radar.ai_supervisor._ai._post_groq_with_rate_limit",
            return_value=response,
        ):
            return _groq_json_review("system", {"symbol": "BTC-USDT"})

    def test_reasoning_content_json_is_parsed_when_content_is_empty(self):
        document = {"decision": "APPROVE", "expected_side": "LONG"}
        result = self._review({
            "content": None,
            "reasoning_content": "Analysis complete. " + __import__("json").dumps(document),
        })
        self.assertEqual(result["status"], "RESPONSE_RECEIVED")
        self.assertEqual(result["document"], document)
        self.assertTrue(result["model_verified"])
        self.assertTrue(result["response_validated"])

    def test_structured_content_parts_are_parsed(self):
        document = {"decision": "VETO", "reason": "risk"}
        result = self._review({
            "content": [{"type": "text", "text": __import__("json").dumps(document)}],
        })
        self.assertEqual(result["status"], "RESPONSE_RECEIVED")
        self.assertEqual(result["document"], document)

    def test_missing_and_invalid_json_return_specific_safe_error_codes(self):
        missing = self._review({"content": None})
        invalid = self._review({"content": "not a JSON response"})
        self.assertEqual(missing["error_type"], "GROQ_RESPONSE_CONTENT_MISSING")
        self.assertEqual(invalid["error_type"], "GROQ_RESPONSE_JSON_MISSING")
        self.assertFalse(missing["response_validated"])
        self.assertFalse(invalid["response_validated"])

