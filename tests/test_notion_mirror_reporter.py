import os
import tempfile
import unittest

from notion_mirror_reporter import NotionMirrorReporter, flush_notion_mirror_outbox
from paper_mirror_engine import PaperMirrorEngine


class FakeResponse:
    def __init__(self, body=None):
        self.body = body or {}
    def raise_for_status(self):
        return None
    def json(self):
        return self.body


class FakeNotionSession:
    def __init__(self):
        self.blocks = []
        self.patch_calls = 0
    def get(self, url, headers=None, params=None, timeout=None):
        return FakeResponse({"results": list(self.blocks), "has_more": False})
    def patch(self, url, headers=None, json=None, timeout=None):
        self.patch_calls += 1
        self.blocks.extend(json["children"])
        return FakeResponse({"results": json["children"]})


class NotionMirrorReporterTests(unittest.TestCase):
    def event(self):
        return {
            "event_id": "paper:position-123:OPEN",
            "event_type": "OPEN",
            "occurred_at": "2026-12-02T00:00:00+00:00",
            "trader_name": "Test Trader",
            "trader_wallet": "wallet-1",
            "symbol": "TOK",
            "entry_price": 1.25,
            "exit_price": None,
            "return_pct": None,
            "exit_reason": "OPENED",
            "total_equity_usd": 1000.0,
        }

    def test_publish_is_idempotent_after_successful_append(self):
        session = FakeNotionSession()
        reporter = NotionMirrorReporter(token="test-token", page_id="page-id", session=session)
        self.assertEqual(reporter.publish(self.event()), "PUBLISHED")
        self.assertEqual(reporter.publish(self.event()), "ALREADY_PRESENT")
        self.assertEqual(session.patch_calls, 1)

    def test_missing_token_is_fail_safe(self):
        reporter = NotionMirrorReporter(token="", page_id="page-id", session=FakeNotionSession())
        self.assertFalse(reporter.configured)
        self.assertEqual(reporter.publish(self.event()), "NOT_CONFIGURED")

    def test_notion_api_token_alias_is_supported(self):
        previous = os.environ.get("NOTION_API_TOKEN")
        os.environ["NOTION_API_TOKEN"] = "alias-token"
        try:
            reporter = NotionMirrorReporter(token="", page_id="page-id", session=FakeNotionSession())
            self.assertTrue(reporter.configured)
            self.assertEqual(reporter.token, "alias-token")
        finally:
            if previous is None:
                os.environ.pop("NOTION_API_TOKEN", None)
            else:
                os.environ["NOTION_API_TOKEN"] = previous

    def test_csr_notion_token_alias_is_supported(self):
        previous = os.environ.get("CSR_NOTION_TOKEN")
        os.environ["CSR_NOTION_TOKEN"] = "csr-token"
        try:
            reporter = NotionMirrorReporter(token="", page_id="page-id", session=FakeNotionSession())
            self.assertTrue(reporter.configured)
            self.assertEqual(reporter.token, "csr-token")
        finally:
            if previous is None:
                os.environ.pop("CSR_NOTION_TOKEN", None)
            else:
                os.environ["CSR_NOTION_TOKEN"] = previous

    def test_outbox_flush_marks_published_event_delivered(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = PaperMirrorEngine(os.path.join(tmp, "mirror.sqlite3"), copytop=object())
            with engine.db() as conn:
                engine._enqueue_notion_event(conn, self.event()["event_id"], "OPEN", self.event())
            session = FakeNotionSession()
            reporter = NotionMirrorReporter(token="test-token", page_id="page-id", session=session)
            first = flush_notion_mirror_outbox(engine, reporter)
            second = flush_notion_mirror_outbox(engine, reporter)
            self.assertEqual(first["published"], 1)
            self.assertEqual(first["pending"], 0)
            self.assertEqual(second["published"], 0)
            self.assertEqual(session.patch_calls, 1)


if __name__ == "__main__":
    unittest.main()
