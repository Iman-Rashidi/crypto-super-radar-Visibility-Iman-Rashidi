from datetime import datetime, timezone
from pathlib import Path
import unittest
from unittest.mock import patch

import app

ROOT = Path(__file__).resolve().parents[1]


class FakeCursor:
    def __init__(self, names, rows):
        self.description = [(name,) for name in names]
        self._rows = rows

    def fetchall(self):
        return self._rows


class FakeConnection:
    def __init__(self):
        self.calls = []
        self.closed = False

    def execute(self, sql, parameters=()):
        self.calls.append(sql)
        if not sql.lstrip().lower().startswith("select"):
            raise AssertionError("non-SELECT statement attempted")
        if "sqlite_master" in sql:
            return FakeCursor(["name"], [("cycle_runs",), ("csr_notion_event_outbox",), ("market_signals",), ("gem_hunter_watchlist",)])
        if '"cycle_runs"' in sql:
            return FakeCursor(["completed_at", "status"], [("2026-11-30T00:00:00+00:00", "success")])
        if '"csr_notion_event_outbox"' in sql:
            payload = '{"actor":"BloFin Demo","event_type":"POSITION_CLOSED","details":{"realizedPnl":12.5}}'
            return FakeCursor(["payload_json"], [(payload,)])
        if '"market_signals"' in sql:
            return FakeCursor(["symbol", "decision", "reason"], [("BTCUSDT", "NO_TRADE", "risk gate")])
        if '"gem_hunter_watchlist"' in sql:
            return FakeCursor(["symbol", "score", "status", "budget_eur"], [("TOKENX", 81, "WATCH", 100)])
        return FakeCursor([], [])

    def close(self):
        self.closed = True


class GradioReadOnlyDashboardTests(unittest.TestCase):
    def test_readme_uses_gradio_sdk_without_docker_metadata(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        header = readme.split("---", 2)[1]
        self.assertIn("sdk: gradio", header)
        self.assertIn("app_file: app.py", header)
        self.assertNotIn("sdk: docker", header)
        self.assertNotIn("app_port:", header)

    def test_existing_space_deploy_includes_independent_radar_package(self):
        workflow = (ROOT / ".github" / "workflows" / "deploy-hf-space.yml").read_text(encoding="utf-8")
        self.assertIn("independent-radar/2026-11-30", workflow)
        self.assertIn("independent_radar/**", workflow)
        self.assertIn('repo_id = "Iman121/crypto-super-radar-dashboard"', workflow)
        separate = (ROOT / ".github" / "workflows" / "deploy-independent-radar.yml").read_text(encoding="utf-8")
        self.assertIn("if: false", separate)
        self.assertNotIn("branches:", separate)

    def test_dashboard_polling_uses_timer_not_load_every_argument(self):
        source = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertIn("refresh_timer = gr.Timer(60)", source)
        self.assertIn("refresh_timer.tick(refresh_view", source)
        self.assertNotIn("demo.load(refresh_view, outputs=[status, cycle, trades, markets, gems], every=60)", source)

    def test_zerogpu_probe_is_registered_as_hidden_gradio_handler(self):
        source = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertIn("try:\n    import spaces", source)
        self.assertIn("@spaces.GPU(duration=1)", source)
        self.assertIn('zerogpu_probe_button = gr.Button("ZeroGPU probe", visible=False)', source)
        self.assertIn("zerogpu_probe_button.click(fn=_zerogpu_probe, inputs=None, outputs=None)", source)
        self.assertIn('except ImportError', source)

    def test_modern_dashboard_html_is_rtl_dark_and_card_based(self):
        panels = app.render_panels({})
        rendered = app._render_dashboard(panels)
        self.assertIn('dir="rtl" lang="fa"', rendered)
        self.assertIn("#0b1120", rendered)
        self.assertIn("grid-template-columns:repeat(4,minmax(0,1fr))", rendered)
        self.assertIn("Win Rate", rendered)
        self.assertIn("Net PnL", rendered)
        self.assertIn("Gem Hunter", rendered)
        source = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertIn("ARCHIVED", source)
        self.assertIn("تغییر قیمت", source)
        self.assertIn("direction:rtl!important", source)
        self.assertIn('dir="ltr"><bdi>__COUNT__', source)

    def test_mocked_turso_snapshot_is_read_only_and_renders_four_panels(self):
        connection = FakeConnection()
        panels = app.load_panels(lambda: connection)
        self.assertEqual(len(panels), 4)
        self.assertIn("آخرین زمان ثبت‌شده", panels[0])
        self.assertIn("معاملات بسته‌شده", panels[1])
        self.assertIn("BTC", panels[2])
        self.assertIn("TOKENX", panels[3])
        self.assertTrue(connection.closed)
        self.assertTrue(all(query.lstrip().lower().startswith("select") for query in connection.calls))

    def test_non_select_query_is_rejected(self):
        with self.assertRaises(ValueError):
            app._rows(FakeConnection(), "DELETE FROM demo_trades")

    def test_no_database_values_are_invented_when_empty(self):
        panels = app.render_panels({})
        self.assertIn("نامشخص", panels[0])
        self.assertIn("رکورد POSITION_CLOSED", panels[1])
        self.assertIn("موجود نیست", panels[2])
        self.assertIn("پیدا نشد", panels[3])


if __name__ == "__main__":
    unittest.main()
