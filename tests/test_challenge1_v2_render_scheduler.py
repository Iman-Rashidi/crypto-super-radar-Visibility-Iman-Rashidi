from __future__ import annotations

import pathlib
import unittest

from crypto_super_radar.challenge1_v2 import (
    MIN_ADX_1H, MIN_ENTRY_SCORE, adx_meets_entry_threshold,
    entry_score_meets_threshold, MAX_STOP_DISTANCE_PCT,
)
from crypto_super_radar import web_app

ROOT = pathlib.Path(__file__).resolve().parents[1]


class GitHubActionsSchedulerBoundaryTests(unittest.TestCase):
    def test_existing_v2_entry_thresholds_are_preserved(self):
        self.assertEqual(MIN_ADX_1H, 18.0)
        self.assertEqual(MIN_ENTRY_SCORE, 55.0)
        self.assertTrue(adx_meets_entry_threshold(18.0))
        self.assertFalse(adx_meets_entry_threshold(17.999))
        self.assertTrue(entry_score_meets_threshold(55.0))
        self.assertFalse(entry_score_meets_threshold(54.999))
        self.assertEqual(MAX_STOP_DISTANCE_PCT, 0.035)

    def test_legacy_web_runtime_cannot_start_a_second_scheduler(self):
        with self.assertRaisesRegex(RuntimeError, "Legacy Render web runtime is retired"):
            web_app.main()
        source = (ROOT / "crypto_super_radar" / "web_app.py").read_text(encoding="utf-8")
        self.assertNotIn("challenge1_v2_render_scheduler", source)
        self.assertNotIn("RENDER_EXTERNAL_URL", source)
        self.assertNotIn("RENDER_GIT_COMMIT", source)

    def test_active_workflows_have_no_render_service_urls(self):
        workflows = ROOT / ".github" / "workflows"
        offenders = []
        for path in workflows.glob("*.y*ml"):
            if "onrender.com" in path.read_text(encoding="utf-8").lower():
                offenders.append(path.name)
        self.assertEqual(offenders, [])

    def test_hourly_dispatcher_is_the_single_automatic_challenge1_v2_scheduler(self):
        path = ROOT / ".github" / "workflows" / "trigger-v2-staging-autopilot.yml"
        content = path.read_text(encoding="utf-8")
        self.assertIn("cron: '15 * * * *'", content)
        self.assertIn("challenge1-v2-demo-autopilot.yml/dispatches", content)
        self.assertIn("staging/challenge1-integration-2026-11-16", content)


if __name__ == "__main__":
    unittest.main()
