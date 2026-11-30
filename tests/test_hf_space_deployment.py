from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class HuggingFaceSpacePackagingTests(unittest.TestCase):
    def test_dockerfile_uses_hugging_face_port_and_read_only_server(self):
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("FROM python:3.12-slim", dockerfile)
        self.assertIn("PORT=7860", dockerfile)
        self.assertIn("HOST=0.0.0.0", dockerfile)
        self.assertIn("EXPOSE 7860", dockerfile)
        self.assertIn('["python", "-m", "crypto_super_radar.hf_dashboard_server"]', dockerfile)

    def test_readme_has_valid_docker_space_front_matter(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        lines = readme.splitlines()
        self.assertGreaterEqual(len(lines), 5)
        self.assertEqual(lines[0], "---")
        self.assertIn("sdk: docker", lines[1:5])
        self.assertIn("app_port: 7860", lines[1:5])
        self.assertEqual(lines[4], "---")

    def test_server_forces_both_trade_switches_off_and_rejects_writes(self):
        source = (ROOT / "crypto_super_radar" / "hf_dashboard_server.py").read_text(encoding="utf-8")
        self.assertIn('os.environ["CHALLENGE_1_V2_DEMO_AUTOPILOT_ENABLED"] = "false"', source)
        self.assertIn('os.environ["BLOFIN_DEMO_TRADING_ENABLED"] = "false"', source)
        self.assertIn("class ReadOnlyHandler(DashboardHandler)", source)
        self.assertIn("def do_POST(self)", source)
        self.assertIn("def do_PUT(self)", source)
        self.assertIn("self._send(405", source)
        self.assertIn('os.getenv("PORT", "7860")', source)
        self.assertIn('ThreadingHTTPServer((host, port), ReadOnlyHandler)', source)
        self.assertNotIn("_start_blofin_demo_autopilot()", source)
        self.assertNotIn("_start_blofin_demo_position_manager()", source)


if __name__ == "__main__":
    unittest.main()
