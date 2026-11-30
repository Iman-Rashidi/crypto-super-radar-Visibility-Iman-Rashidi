"""Hugging Face Space entry point: strictly read-only dashboard HTTP server."""
from __future__ import annotations

import json
import os
from http.server import ThreadingHTTPServer

# Fail closed even if Space variables are accidentally changed later.
os.environ["CHALLENGE_1_V2_DEMO_AUTOPILOT_ENABLED"] = "false"
os.environ["BLOFIN_DEMO_TRADING_ENABLED"] = "false"
os.environ["BLOFIN_DEMO_AUTOPILOT_ENABLED"] = "false"
os.environ["BLOFIN_DEMO_SMOKE_TEST_ENABLED"] = "false"
os.environ["BLOFIN_DEMO_AUTOPILOT_ROLE"] = "READ_ONLY"

# The read-only Demo performance endpoint uses the dashboard bearer token.
# CSR_ADMIN_TOKEN is stored as a Space secret and is never sent to the browser
# automatically; the user enters it into the existing dashboard token field.
if os.getenv("CSR_ADMIN_TOKEN", "").strip():
    os.environ.setdefault("BLOFIN_DASHBOARD_TOKEN", os.environ["CSR_ADMIN_TOKEN"])

from .web_app import Handler as DashboardHandler  # noqa: E402


class ReadOnlyHandler(DashboardHandler):
    """Preserve GET dashboard routes while rejecting every HTTP write verb."""

    def _reject_write(self) -> None:
        body = json.dumps(
            {
                "status": "READ_ONLY",
                "message_fa": "این Space فقط‌خواندنی است؛ عملیات تغییردهنده غیرفعال است.",
                "orders_submitted": False,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        self._send(405, body, "application/json; charset=utf-8")

    def do_POST(self) -> None:
        self._reject_write()

    def do_PUT(self) -> None:
        self._reject_write()

    def do_PATCH(self) -> None:
        self._reject_write()

    def do_DELETE(self) -> None:
        self._reject_write()


def main() -> None:
    host = "0.0.0.0"
    port = int(os.getenv("PORT", "7860"))
    server = ThreadingHTTPServer((host, port), ReadOnlyHandler)
    server.daemon_threads = True
    print(
        f"CRYPTO SUPER RADAR read-only dashboard listening on {host}:{port}; "
        "V2 autopilot and Demo trading are forced OFF.",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
