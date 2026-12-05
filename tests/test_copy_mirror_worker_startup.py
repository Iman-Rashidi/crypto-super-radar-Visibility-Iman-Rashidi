"""Regression tests for the Hyperliquid copy worker startup wiring."""
import ast
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

from independent_radar.worker_lifecycle import start_thread_once


class CopyMirrorWorkerStartupTests(unittest.TestCase):
    def test_worker_starts_only_once_under_lock(self):
        lock = threading.Lock()
        state = {"started": False}
        worker = Mock()
        factory = Mock(return_value=worker)

        def is_started():
            return state["started"]

        def set_started(value):
            state["started"] = value

        results = [
            start_thread_once(lock, is_started, set_started, factory,
                              target=lambda: None, name="copy-mirror-test")
            for _ in range(5)
        ]

        self.assertEqual(results, [True, False, False, False, False])
        factory.assert_called_once_with(
            target=factory.call_args.kwargs["target"],
            name="copy-mirror-test",
            daemon=True,
        )
        worker.start.assert_called_once_with()

    def test_dashboard_tab_starts_copy_worker(self):
        source = (Path(__file__).resolve().parents[1] /
                  "independent_radar" / "app.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        render = next(node for node in tree.body
                      if isinstance(node, ast.FunctionDef)
                      and node.name == "render_independent_radar_tab")
        calls = [
            node for node in ast.walk(render)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "start_background_copy_mirror"
        ]
        self.assertEqual(len(calls), 1)

    def test_dashboard_updates_hide_progress_and_never_dim_html(self):
        source = (Path(__file__).resolve().parents[1] /
                  "independent_radar" / "app.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        render = next(node for node in tree.body
                      if isinstance(node, ast.FunctionDef)
                      and node.name == "render_independent_radar_tab")
        events = [node for node in ast.walk(render)
                  if isinstance(node, ast.Call)
                  and isinstance(node.func, ast.Attribute)
                  and node.func.attr in {"click", "tick"}]
        self.assertGreaterEqual(len(events), 10)
        for event in events:
            self.assertTrue(any(keyword.arg == "show_progress"
                                and isinstance(keyword.value, ast.Constant)
                                and keyword.value.value == "hidden"
                                for keyword in event.keywords),
                            ast.get_source_segment(source, event))
        self.assertIn("opacity:1 !important", source)
        self.assertIn("filter:none !important", source)
        self.assertIn("#ir-dashboard.pending", source)
        self.assertIn("#ir-dashboard.generating", source)
        self.assertIn(".gradio-container .wrap", source)
        self.assertIn(".gradio-container .wrap.default", source)
        self.assertIn(".gradio-container .pending", source)
        self.assertIn('[class*="wrap"]', source)
        self.assertIn("backdrop-filter:none !important", source)
        self.assertIn("background-color:transparent !important", source)

    def test_worker_heartbeat_is_persisted_and_cycle_is_60_seconds(self):
        source = (Path(__file__).resolve().parents[1] /
                  "independent_radar" / "app.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        worker = next(node for node in tree.body
                      if isinstance(node, ast.FunctionDef)
                      and node.name == "_background_copy_mirror_loop")
        worker_source = ast.get_source_segment(source, worker)
        self.assertIn("HYPERLIQUID_DERIBIT_MIRROR.cycle()", worker_source)
        self.assertIn("_persist_copy_mirror_worker_state", worker_source)
        self.assertIn("time.sleep", worker_source)
        self.assertIn("60", worker_source)


if __name__ == "__main__":
    unittest.main()
