from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from independent_radar.app import _digest_is_due, _mark_digest_sent


class IndependentRadarDigestScheduleTests(unittest.TestCase):
    def test_digest_is_due_before_first_successful_send(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "independent_radar.db"
            now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
            self.assertTrue(_digest_is_due(now, db))

    def test_five_hour_throttle_persists_across_connections(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "independent_radar.db"
            sent_at = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
            _mark_digest_sent(sent_at, db)
            self.assertFalse(_digest_is_due(sent_at + timedelta(hours=4, minutes=59), db))
            self.assertTrue(_digest_is_due(sent_at + timedelta(hours=5), db))

    def test_clock_rollback_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "independent_radar.db"
            sent_at = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
            _mark_digest_sent(sent_at, db)
            self.assertFalse(_digest_is_due(sent_at - timedelta(minutes=1), db))


if __name__ == "__main__":
    unittest.main()
