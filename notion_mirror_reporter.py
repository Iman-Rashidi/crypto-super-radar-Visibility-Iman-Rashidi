"""Fail-safe, idempotent Notion event reporter for PAPER_MIRROR.

Only simulated PAPER_MIRROR events are sent. Missing credentials or Notion
outages never stop the trading simulation; events remain in the SQLite outbox.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import requests

NOTION_PAGE_ID = "42a6c893-0218-8119-87e6-c6fd38e35ece"
NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_API_VERSION = "2022-06-28"


class NotionMirrorReporter:
    def __init__(self, token=None, page_id=None, session=None):
        self.token = (token or os.getenv("NOTION_TOKEN") or os.getenv("NOTION_API_KEY") or os.getenv("NOTION_API_TOKEN") or os.getenv("CSR_NOTION_TOKEN") or os.getenv("NOTION_INTEGRATION_TOKEN") or "").strip()
        self.page_id = (page_id or os.getenv("NOTION_PAPER_MIRROR_PAGE_ID") or NOTION_PAGE_ID).replace("-", "")
        self.session = session or requests.Session()

    @property
    def configured(self):
        return bool(self.token and self.page_id)

    def _headers(self):
        return {
            "Authorization": "Bearer " + self.token,
            "Notion-Version": NOTION_API_VERSION,
            "Content-Type": "application/json",
        }

    def _existing_event_ids(self):
        found = set()
        cursor = None
        while True:
            params = {"page_size": 100}
            if cursor:
                params["start_cursor"] = cursor
            response = self.session.get(
                f"{NOTION_API_BASE}/blocks/{self.page_id}/children",
                headers=self._headers(), params=params, timeout=15,
            )
            response.raise_for_status()
            body = response.json()
            for block in body.get("results", []):
                block_type = block.get("type")
                data = block.get(block_type, {}) if block_type else {}
                for item in data.get("rich_text", []):
                    text = item.get("plain_text") or (item.get("text") or {}).get("content", "")
                    marker = "[PAPER_EVENT_ID="
                    if marker in text:
                        found.add(text.split(marker, 1)[1].split("]", 1)[0])
            if not body.get("has_more"):
                break
            cursor = body.get("next_cursor")
            if not cursor:
                break
        return found

    @staticmethod
    def _render(payload):
        event_type = payload.get("event_type", "EVENT")
        labels = {
            "OPEN": "🟢 OPEN — معامله آزمایشی باز شد",
            "CLOSED": "🔴 CLOSED — معامله آزمایشی بسته شد",
            "FIRE_AT_2_LOSSES": "⛔ FIRE AT 2 L — تریدر پس از دو باخت اخراج شد",
        }
        stamp = payload.get("occurred_at") or datetime.now(timezone.utc).isoformat()
        fields = [
            labels.get(event_type, event_type),
            f"زمان UTC: {stamp}",
            f"تریدر: {payload.get('trader_name') or payload.get('trader_wallet') or '—'}",
            f"نماد: {payload.get('symbol') or payload.get('token') or '—'}",
            f"قیمت ورود: {payload.get('entry_price') if payload.get('entry_price') is not None else '—'}",
            f"قیمت خروج: {payload.get('exit_price') if payload.get('exit_price') is not None else '—'}",
            f"سود/زیان: {payload.get('return_pct') if payload.get('return_pct') is not None else '—'}%",
            f"علت خروج: {payload.get('exit_reason') or '—'}",
            f"موجودی کل شبیه‌سازی: {payload.get('total_equity_usd', '—')} USDT",
            f"شناسه رویداد: [PAPER_EVENT_ID={payload.get('event_id')}]",
        ]
        return "\n".join(fields)

    def publish(self, payload):
        if not self.configured:
            return "NOT_CONFIGURED"
        event_id = str(payload["event_id"])
        existing = self._existing_event_ids()
        if event_id in existing:
            return "ALREADY_PRESENT"
        text = self._render(payload)
        response = self.session.patch(
            f"{NOTION_API_BASE}/blocks/{self.page_id}/children",
            headers=self._headers(),
            json={"children": [{
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{
                    "type": "text",
                    "text": {"content": text[:1900]},
                }]},
            }]},
            timeout=20,
        )
        response.raise_for_status()
        return "PUBLISHED"


def flush_notion_mirror_outbox(engine, reporter=None, limit=25):
    """Best-effort delivery; pending events remain durable on any failure."""
    reporter = reporter or NotionMirrorReporter()
    if not reporter.configured:
        return {"status": "NOT_CONFIGURED", "published": 0, "pending": engine.pending_notion_events_count()}
    published = 0
    errors = 0
    batch = engine.pending_notion_events(limit=limit)
    already_present = 0
    for event in batch:
        try:
            result = reporter.publish(event["payload"])
            engine.mark_notion_event_delivered(event["event_id"])
            if result == "PUBLISHED":
                published += 1
            else:
                already_present += 1
        except Exception as exc:
            errors += 1
            engine.mark_notion_event_error(event["event_id"], type(exc).__name__)
    return {
        "status": "PARTIAL" if errors else "SUCCESS",
        "published": published,
        "already_present": already_present,
        "errors": errors,
        "pending": engine.pending_notion_events_count(),
    }
