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
        workflow_path = ROOT / ".github" / "workflows" / "deploy-hf-space.yml"
        separate_path = ROOT / ".github" / "workflows" / "deploy-independent-radar.yml"
        if not workflow_path.exists() or not separate_path.exists():
            self.skipTest("GitHub workflow definitions are intentionally excluded from the extracted source bundle")
        workflow = workflow_path.read_text(encoding="utf-8")
        self.assertIn("independent-radar/2026-11-30", workflow)
        self.assertIn("independent_radar/**", workflow)
        self.assertIn('repo_id = "Iman121/crypto-super-radar-dashboard"', workflow)
        separate = separate_path.read_text(encoding="utf-8")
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

    def test_modern_dashboard_html_is_rtl_light_and_card_based(self):
        panels = app.render_panels({})
        rendered = app._render_dashboard(panels)
        self.assertIn('dir="rtl" lang="fa"', rendered)
        self.assertIn("#ffffff", rendered)
        self.assertIn("color-scheme:light", rendered)
        self.assertIn("grid-template-columns:repeat(5,minmax(0,1fr))", rendered)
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
        self.assertEqual(len(panels), 5)
        self.assertIn("آخرین زمان ثبت‌شده", panels[0])
        self.assertIn("معاملات بسته‌شده", panels[1])
        self.assertIn("BTC", panels[2])
        self.assertIn("TOKENX", panels[3])
        self.assertIn("نامشخص", panels[4])
        self.assertTrue(connection.closed)
        self.assertTrue(all(query.lstrip().lower().startswith("select") for query in connection.calls))

    def test_non_select_query_is_rejected(self):
        with self.assertRaises(ValueError):
            app._rows(FakeConnection(), "DELETE FROM demo_trades")

    def test_no_database_values_are_invented_when_empty(self):
        panels = app.render_panels({})
        self.assertIn("نامشخص", panels[0])
        self.assertIn("رکورد بسته‌شده BloFin Demo", panels[1])
        self.assertIn("موجود نیست", panels[2])
        self.assertIn("پیدا نشد", panels[3])


    def test_independent_radar_isolated_from_turso_and_uses_its_own_sqlite(self):
        package_files = sorted((ROOT / "independent_radar").rglob("*.py"))
        self.assertTrue(package_files)
        package_source = "\\n".join(path.read_text(encoding="utf-8") for path in package_files)
        self.assertNotIn("crypto_super_radar.database", package_source)
        self.assertNotIn("TURSO_DATABASE_URL", package_source)
        self.assertNotIn("TURSO_AUTH_TOKEN", package_source)
        engine_source = (ROOT / "independent_radar" / "engine.py").read_text(encoding="utf-8")
        self.assertIn("sqlite3", engine_source)
        self.assertIn("independent_radar.db", engine_source)
        self.assertIn("INDEPENDENT_RADAR_DB_PATH", engine_source)

    def test_root_app_mounts_three_tabs_in_one_blocks(self):
        source = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertIn("with gr.Blocks(", source)
        self.assertIn("with gr.Tabs():", source)
        self.assertIn('with gr.Tab("📊 داشبورد نظارتی · Turso"):', source)
        self.assertIn("from independent_radar.app import render_independent_radar_tab", source)
        self.assertIn("render_independent_radar_tab()", source)
        self.assertIn("from crypto_super_radar.dashboard_elliott import render_elliott_tab", source)
        self.assertIn("render_elliott_tab()", source)
        self.assertIn("پوزیشن‌های باز", source)
        self.assertIn("refresh_timer = gr.Timer(60)", source)
        self.assertIn("load_panels()", source)

    def test_all_three_official_dashboard_tabs_use_light_high_contrast_theme(self):
        root = (ROOT / "app.py").read_text(encoding="utf-8")
        radar = (ROOT / "independent_radar" / "app.py").read_text(encoding="utf-8")
        elliott = (ROOT / "crypto_super_radar" / "dashboard_elliott.py").read_text(encoding="utf-8")
        self.assertIn("body,.gradio-container{background:#ffffff!important;color:#0f172a!important", root)
        self.assertIn("body,.gradio-container{background:#ffffff!important;color:#0f172a!important", radar)
        self.assertIn("#ir-shell{background:#ffffff!important;color:#0f172a!important", radar)
        self.assertIn('paper_bgcolor="#ffffff"', elliott)
        self.assertIn('plot_bgcolor="#ffffff"', elliott)
        self.assertIn('font={"color": "#0f172a"}', elliott)

    def test_independent_tab_exposes_manual_search_scan_and_telegram_alert(self):
        source = (ROOT / "independent_radar" / "app.py").read_text(encoding="utf-8")
        self.assertIn("def render_independent_radar_tab():", source)
        self.assertIn('with gr.Tab("📡 Independent Radar · رادار مستقل"):', source)
        self.assertIn("جست‌وجوی رادار", source)
        self.assertIn("اسکن خودکار DexScreener", source)
        self.assertIn("ارسال گزارش یکپارچه تلگرام", source)
        self.assertIn("alert_btn.click(do_alerts", source)

if __name__ == "__main__":
    unittest.main()
