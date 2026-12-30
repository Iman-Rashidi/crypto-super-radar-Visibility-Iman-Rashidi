import unittest
from types import SimpleNamespace
from unittest.mock import patch

from crypto_super_radar.ai_supervisor import run_groq_position_exit_review, _run_groq_entry_review


class FakeResponse:
    status_code = 200
    def __init__(self, document, model="openai/gpt-oss-20b"):
        import json
        self.payload = {"model": model, "choices": [{"message": {"content": json.dumps(document)}}]}
    def json(self):
        return self.payload


class AlphaGroqAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.position = {"position_id": "pos-123", "instrument_id": "BTC-USDT",
                         "side": "LONG", "entry_price": "100", "initial_stop_loss": "98"}

    def _post(self, document, model="openai/gpt-oss-20b", status=200):
        def post(*_args, **_kwargs):
            response = FakeResponse(document, model)
            response.status_code = status
            return response
        return post

    def _entry_analysis(self, side="LONG"):
        wave = {"phase": "WAVE_3_CONFIRMED", "pattern": "BULLISH"}
        evidence = {"signal_id": "sig-1", "elliott_wave": wave}
        return SimpleNamespace(signal=side, metrics={"signal_id": "sig-1",
            "challenge1_v2_evidence": evidence, "confidence_score": 72})

    def _entry_document(self, decision="APPROVE"):
        return {"decision": decision, "expected_side": "LONG", "trader_proposal": "LONG",
            "signal_id": "sig-1", "elliott_wave_phase": "WAVE_3_CONFIRMED",
            "elliott_wave_direction": "BULLISH", "reason": "verified evidence"}

    def test_entry_requires_verified_exact_groq_approval(self):
        response = {"document": self._entry_document(), "model": "openai/gpt-oss-20b",
            "returned_model": "openai/gpt-oss-20b", "model_verified": True,
            "request_attempted": True, "response_source": "LIVE_API", "response_validated": True}
        with patch("crypto_super_radar.ai_supervisor._groq_json_review", return_value=response):
            review = _run_groq_entry_review(self._entry_analysis(), "BTC-USDT")
        self.assertEqual(review["status"], "APPROVED")
        self.assertTrue(review["paper_entry_eligible"])

    def test_entry_veto_blocks(self):
        response = {"document": self._entry_document("VETO"), "model": "openai/gpt-oss-20b",
            "returned_model": "openai/gpt-oss-20b", "model_verified": True,
            "request_attempted": True, "response_source": "LIVE_API", "response_validated": True}
        with patch("crypto_super_radar.ai_supervisor._groq_json_review", return_value=response):
            review = _run_groq_entry_review(self._entry_analysis(), "BTC-USDT")
        self.assertEqual(review["status"], "VETO")
        self.assertFalse(review["paper_entry_eligible"])

    def test_entry_provider_error_blocks(self):
        response = {"status": "ERROR", "error_type": "Timeout",
            "request_attempted": True, "response_source": "LIVE_API",
            "response_validated": False, "model_verified": False}
        with patch("crypto_super_radar.ai_supervisor._groq_json_review", return_value=response):
            review = _run_groq_entry_review(self._entry_analysis(), "BTC-USDT")
        self.assertEqual(review["status"], "ERROR")
        self.assertFalse(review["paper_entry_eligible"])

    def test_no_directional_signal_does_not_call_groq(self):
        with patch("crypto_super_radar.ai_supervisor._groq_json_review") as call:
            review = _run_groq_entry_review(self._entry_analysis("NO_TRADE"), "BTC-USDT")
        call.assert_not_called()
        self.assertEqual(review["status"], "SKIPPED")
        self.assertFalse(review["request_attempted"])

    def test_normal_exit_requires_exact_position_close_approval(self):
        with patch.dict("os.environ", {"GROQ_API_KEY": "gsk_test"}):
            result = run_groq_position_exit_review(self.position, http_post=self._post(
                {"decision": "CLOSE", "position_id": "pos-123", "side": "LONG", "reason": "momentum reversal"}))
        self.assertTrue(result["approved"])
        self.assertEqual(result["decision"], "CLOSE")

    def test_hold_blocks_normal_exit(self):
        with patch.dict("os.environ", {"GROQ_API_KEY": "gsk_test"}):
            result = run_groq_position_exit_review(self.position, http_post=self._post(
                {"decision": "HOLD", "position_id": "pos-123", "side": "LONG", "reason": "trend intact"}))
        self.assertFalse(result["approved"])
        self.assertEqual(result["decision"], "HOLD")

    def test_wrong_position_identity_blocks_close(self):
        with patch.dict("os.environ", {"GROQ_API_KEY": "gsk_test"}):
            result = run_groq_position_exit_review(self.position, http_post=self._post(
                {"decision": "CLOSE", "position_id": "another-position", "side": "LONG"}))
        self.assertFalse(result["approved"])

    def test_missing_groq_key_fails_closed(self):
        with patch.dict("os.environ", {}, clear=True):
            result = run_groq_position_exit_review(self.position)
        self.assertFalse(result["approved"])
        self.assertEqual(result["decision"], "HOLD")

    def test_wrong_model_identity_fails_closed(self):
        with patch.dict("os.environ", {"GROQ_API_KEY": "gsk_test"}):
            result = run_groq_position_exit_review(self.position, http_post=self._post(
                {"decision": "CLOSE", "position_id": "pos-123", "side": "LONG"}, model="unapproved/model"))
        self.assertFalse(result["approved"])

    def test_alpha_profile_name_and_floor(self):
        from crypto_super_radar.trader_personality_lab import PROFILE_ID, PROFILE_ENTRY_SCORE_FLOOR
        self.assertEqual(PROFILE_ID, "ALPHA")
        self.assertEqual(PROFILE_ENTRY_SCORE_FLOOR, 38.0)


if __name__ == "__main__":
    unittest.main()
