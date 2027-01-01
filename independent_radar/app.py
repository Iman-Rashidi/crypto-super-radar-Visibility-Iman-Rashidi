"""Hugging Face Gradio dashboard for the independent, research-only radar."""
from __future__ import annotations
import html, json, os, threading, time, logging
from datetime import datetime, timezone
import gradio as gr
from independent_radar.engine import MARKET_IDS, RadarEngine
from independent_radar.market_intelligence import MarketIntelligence
from independent_radar.signal_validation import SignalValidator
from independent_radar.smart_wallet_mirror import SmartWalletMirror
from independent_radar.copytop_fifo import CopyTopFIFO
from paper_mirror_engine import PaperMirrorEngine
from copytop_hyperliquid_mirror import CopyTopHyperliquidMirror
from notion_mirror_reporter import flush_notion_mirror_outbox
from independent_radar.telegram_digest import send_cycle_digest
from independent_radar.x_viral_radar import XViralRadar
from independent_radar.worker_lifecycle import start_thread_once

ENGINE=RadarEngine()
INTELLIGENCE=MarketIntelligence(session=ENGINE.session)
SIGNAL_VALIDATOR=SignalValidator(ENGINE.db_path)
MIRROR=SmartWalletMirror(require_turso=True)
COPYTOP_FIFO=CopyTopFIFO(MIRROR.path)
PAPER_MIRROR=PaperMirrorEngine(MIRROR.path,copytop=COPYTOP_FIFO)
HYPERLIQUID_DERIBIT_MIRROR=CopyTopHyperliquidMirror(MIRROR.path,require_durable_storage=True)
# Execution is armed only by both explicit Deribit Testnet environment gates.
# CopyTopHyperliquidMirror and DeribitTestnetExecutor read these flags at init;
# durable Turso storage and the executor's Testnet-only endpoint remain mandatory.
# If either environment gate is absent, constructor-level fail-closed behavior applies.
X_VIRAL_RADAR=XViralRadar()
_SCANNER_STARTED=False
_SCANNER_LOCK=threading.Lock()
_BACKGROUND_START_SCHEDULED=False
_BACKGROUND_START_LOCK=threading.Lock()
_COPY_MIRROR_STARTED=False
_COPY_MIRROR_START_LOCK=threading.Lock()
_COPY_MIRROR_LOCK=threading.Lock()
_LAST_COPY_MIRROR_STATUS="هنوز چرخه Hyperliquid ثبت نشده است."
_LAST_COPY_MIRROR_HEARTBEAT_AT=""
_LAST_COPY_MIRROR_WORKER_STATUS="NOT_STARTED"
_LAST_SCAN_STATUS="هنوز اسکن خودکار ثبت نشده است."
_LOGGER=logging.getLogger("independent_radar.background")

def capture_validation_snapshots(rows):
    """Record discovery prices and refresh assets with still-open validation horizons."""
    batch = list(rows or [])
    seen = {
        (str(row.get("chain_id") or "").lower(), str(row.get("token_address") or "").strip())
        for row in batch
    }
    for asset in SIGNAL_VALIDATOR.get_pending_assets(limit=40):
        key = (asset["chain_id"], asset["token_address"])
        if key in seen:
            continue
        try:
            snapshot = ENGINE.fetch_validation_snapshot(*key)
        except Exception as exc:
            _LOGGER.warning("Signal validation price refresh failed for %s: %s", key[0], type(exc).__name__)
            continue
        if snapshot:
            batch.append(snapshot)
            seen.add(key)
    return SIGNAL_VALIDATOR.record_discoveries(batch)


def _deliver_cycle_digest(discovery, news_result):
    token=os.getenv("INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN","").strip()
    chat=os.getenv("INDEPENDENT_RADAR_TELEGRAM_CHAT_ID","").strip()
    if not token or not chat: return {"status":"NOT_CONFIGURED"}
    pending=[x for x in ENGINE.news.get_pending_digest_analysis(20)
             if x.get("priority") in {"CRITICAL","HIGH","MEDIUM"}]
    pending=sorted(pending,key=lambda x:({"CRITICAL":4,"HIGH":3,"MEDIUM":2}.get(x.get("priority"),0),
        int(x.get("impact_score") or 0),int(x.get("confidence_score") or 0)),reverse=True)
    # Include contracts discovered from the actual news narrative, not just the general token feed.
    token_candidates=[]
    for item in news_result.get("analyzed",[]):
        for candidate in item.get("news_token_candidates",[]):
            token_candidates.append({
                "token_symbol":candidate.get("symbol"),"token_name":candidate.get("name"),
                "chain_id":candidate.get("chain"),"token_address":candidate.get("contract"),
                "score":candidate.get("score"),"status":candidate.get("status"),
                "price_usd":None,"liquidity_usd":candidate.get("liquidity_usd"),
                "volume_24h_usd":candidate.get("volume_24h_usd"),"pair_url":candidate.get("url"),
                "source":"NEWS_TOKEN_HUNT"
            })
    now=datetime.now(timezone.utc)
    fresh_tokens=[]
    for row in ENGINE.get_discoveries(limit=40):
        stamp=row.get("first_seen_at")
        try:
            dt=datetime.fromisoformat(str(stamp).replace("Z","+00:00"))
            if dt.tzinfo is None: dt=dt.replace(tzinfo=timezone.utc)
            if 0 <= (now-dt.astimezone(timezone.utc)).total_seconds() <= 900:
                fresh_tokens.append(row)
        except (TypeError,ValueError):
            continue
    merged={}
    for row in fresh_tokens+token_candidates:
        key=(str(row.get("chain_id") or "").lower(),str(row.get("token_address") or "").lower())
        if key[0] and key[1]: merged[key]=row
    fresh_tokens=sorted(merged.values(),key=lambda x:int(x.get("score") or 0),reverse=True)
    # Avoid repeating the same dashboard snapshot every ten-minute polling cycle.
    if not pending and not fresh_tokens: return {"status":"SKIPPED_NO_NEW_ITEMS"}
    fresh_tokens=fresh_tokens[:4]
    wallet_report=None
    solana_candidate=next((row for row in fresh_tokens if row.get("chain_id")=="solana" and row.get("token_address")),None)
    if solana_candidate:
        try:
            wallet_report=INTELLIGENCE._solana_holders(solana_candidate["token_address"],sample_limit=5,tx_limit=3)
        except Exception as exc:
            wallet_report={"status":"UNAVAILABLE","wallet_activity":[],"reason":type(exc).__name__}
    pending=pending[:4]
    result=send_cycle_digest(ENGINE.session,token,chat,pending,fresh_tokens,wallet_report,stats=discovery)
    if result.get("status")=="SENT":
        ENGINE.news.mark_digest_alerted([item.get("guid") for item in pending])
    return result

def _background_scan_loop():
    global _LAST_SCAN_STATUS
    next_run = time.monotonic()
    while True:
        try:
            with _SCANNER_LOCK:
                discovery=ENGINE.scan_latest(send_alerts=False)
                capture_validation_snapshots(discovery.get("items",[]))
                news=ENGINE.news.scan_and_notify(send_alerts=False)
                digest=_deliver_cycle_digest(discovery,news)
                try:
                    viral_items=X_VIRAL_RADAR.scan()
                    viral_telegram=X_VIRAL_RADAR.send_telegram_alerts(viral_items, os.getenv("INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN", "").strip(), os.getenv("INDEPENDENT_RADAR_TELEGRAM_CHAT_ID", "").strip())
                except Exception as viral_exc:
                    # The optional social radar must never block PAPER_MIRROR or the main scan cycle.
                    viral_items=[]
                    viral_telegram={"status":"ERROR"}
                    _LOGGER.warning("VIP/X radar failed safely: %s", type(viral_exc).__name__)
                # Legacy FOMO PAPER_MIRROR polling is disabled; its old Notion outbox is only drained for historical events.
                try:
                    notion_report=flush_notion_mirror_outbox(PAPER_MIRROR)
                except Exception as notion_exc:
                    notion_report={"status":"ERROR","pending":PAPER_MIRROR.pending_notion_events_count(),
                                   "error":type(notion_exc).__name__}
                    _LOGGER.warning("Legacy PAPER_MIRROR Notion outbox failed safely: %s", type(notion_exc).__name__)
                _LAST_SCAN_STATUS=("چرخه ۵ دقیقه‌ای رادار · کشف: {} · خبر: {} · Notion قدیمی: {} · صف: {} · تلگرام: {} · VIP/X: {} مورد جدید، هشدار {}"
                    .format(discovery.get("found",0),news.get("found",0),notion_report.get("status","UNKNOWN"),
                            notion_report.get("pending",0),digest.get("status","UNKNOWN"),len(viral_items),viral_telegram.get("status","UNKNOWN")))
        except Exception as exc:
            _LAST_SCAN_STATUS="شکست اسکن خودکار: "+type(exc).__name__
            _LOGGER.exception("Independent Radar background scan failed")
        next_run += 300
        delay = next_run - time.monotonic()
        if delay < 0:
            # A slow provider cycle must never cause overlapping workers.
            next_run = time.monotonic()
            delay = 0
        time.sleep(delay)

def start_background_scanner():
    global _SCANNER_STARTED
    if not _SCANNER_STARTED:
        _SCANNER_STARTED=True
        threading.Thread(target=_background_scan_loop,name="independent-radar-scan",daemon=True).start()
    # CopyTop execution is intentionally not started as an always-on worker.
    # Stage 7 uses a separate explicit dry-run; Stage 9 uses its gated workflow.

def _persist_copy_mirror_worker_state(result, worker_status="RUNNING"):
    global _LAST_COPY_MIRROR_HEARTBEAT_AT, _LAST_COPY_MIRROR_WORKER_STATUS
    stamp=datetime.now(timezone.utc).isoformat()
    safe_result=result if isinstance(result,dict) else {"status":worker_status}
    try:
        summary=HYPERLIQUID_DERIBIT_MIRROR.summary()
        decisions=summary.get("leader_decisions",[])
        payloads={
            "copy_worker_heartbeat_at":stamp,
            "copy_worker_status":worker_status,
            "copy_worker_last_result":json.dumps(safe_result,ensure_ascii=False,sort_keys=True,default=str),
            "copy_worker_leader_decisions":json.dumps(decisions,ensure_ascii=False,sort_keys=True,default=str),
        }
        with HYPERLIQUID_DERIBIT_MIRROR.db() as conn:
            for key,value in payloads.items():
                conn.execute("INSERT INTO hl_mirror_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(key,value))
        _LAST_COPY_MIRROR_HEARTBEAT_AT=stamp
        _LAST_COPY_MIRROR_WORKER_STATUS=worker_status
    except Exception as exc:
        _LAST_COPY_MIRROR_WORKER_STATUS="HEARTBEAT_PERSIST_FAILED:"+type(exc).__name__
        _LOGGER.exception("Copy mirror worker heartbeat persistence failed")


def _load_copy_mirror_worker_state():
    """Refresh worker status written by the independent GitHub Actions cron process."""
    global _LAST_COPY_MIRROR_STATUS, _LAST_COPY_MIRROR_HEARTBEAT_AT, _LAST_COPY_MIRROR_WORKER_STATUS
    try:
        with HYPERLIQUID_DERIBIT_MIRROR.db() as conn:
            rows = conn.execute("SELECT key,value FROM hl_mirror_meta WHERE key IN "
                "('copy_worker_heartbeat_at','copy_worker_status','copy_worker_last_result')").fetchall()
        state = {str(row["key"]): str(row["value"]) for row in rows}
        if state.get("copy_worker_status"): _LAST_COPY_MIRROR_WORKER_STATUS = state["copy_worker_status"]
        if state.get("copy_worker_heartbeat_at"): _LAST_COPY_MIRROR_HEARTBEAT_AT = state["copy_worker_heartbeat_at"]
        if state.get("copy_worker_last_result"): _LAST_COPY_MIRROR_STATUS = state["copy_worker_last_result"]
    except Exception as exc:
        _LOGGER.warning("Could not refresh scheduled copy worker state: %s", type(exc).__name__)


def _background_copy_mirror_loop():
    global _LAST_COPY_MIRROR_STATUS
    _persist_copy_mirror_worker_state({"status":"STARTING","source":"HF_PROCESS_START"},"STARTING")
    while True:
        cleanup = HYPERLIQUID_DERIBIT_MIRROR.cleanup_synthetic_issue115_leader()
        if cleanup.get("status") != "CLEANED":
            _LAST_COPY_MIRROR_STATUS=json.dumps({"status":"SAFE_HOLD","cleanup":cleanup},ensure_ascii=False,sort_keys=True,default=str)
            _persist_copy_mirror_worker_state({"status":"SAFE_HOLD","cleanup":cleanup},"SAFE_HOLD")
            time.sleep(60)
            continue
        cycle_started=time.monotonic()
        _persist_copy_mirror_worker_state({"status":"RUNNING","phase":"CYCLE_START","cleanup":cleanup},"RUNNING")
        try:
            with _COPY_MIRROR_LOCK:
                result=HYPERLIQUID_DERIBIT_MIRROR.cycle()
            result={"cleanup":cleanup,"cycle":result}
            _LAST_COPY_MIRROR_STATUS=json.dumps(result,ensure_ascii=False,sort_keys=True,default=str)
            _persist_copy_mirror_worker_state(result,"RUNNING")
        except Exception as exc:
            _LAST_COPY_MIRROR_STATUS="ERROR:"+type(exc).__name__
            _persist_copy_mirror_worker_state({"status":"ERROR","reason":type(exc).__name__},"ERROR")
            _LOGGER.exception("Hyperliquid -> Deribit mirror cycle failed")
        time.sleep(max(0,60-(time.monotonic()-cycle_started)))

def _copy_mirror_worker_started():
    return _COPY_MIRROR_STARTED

def _set_copy_mirror_worker_started(value):
    global _COPY_MIRROR_STARTED
    _COPY_MIRROR_STARTED=bool(value)

def start_background_copy_mirror():
    return start_thread_once(
        _COPY_MIRROR_START_LOCK,
        _copy_mirror_worker_started,
        _set_copy_mirror_worker_started,
        threading.Thread,
        _background_copy_mirror_loop,
        "hyperliquid-deribit-mirror",
    )

CSS="""
@import url('https://fonts.googleapis.com/css2?family=Vazirmatn:wght@400;500;600;700;800&display=swap');
:root{color-scheme:light}
body,.gradio-container{background:#f8fafc!important;color:#0f172a!important;font-family:Vazirmatn,Tahoma,Arial,sans-serif!important}
.gradio-container{max-width:1480px!important;margin:auto!important}footer{display:none!important}
.gradio-container *{font-family:Vazirmatn,Tahoma,Arial,sans-serif}
#ir-shell{direction:rtl;text-align:right;color:#0f172a}
#ir-shell .hero{display:flex;align-items:center;gap:18px;padding:24px;border:1px solid #24466f;border-radius:22px;background:linear-gradient(120deg,#0b1f3a,#173b63);box-shadow:0 14px 34px rgba(15,23,42,.16)}
#ir-shell .radar-mark{width:76px;height:76px;flex:0 0 76px;border-radius:20px;background:#0f2747;display:grid;place-items:center}
#ir-shell h1{font-size:27px;font-weight:800;margin:0;color:#f8fafc;letter-spacing:.3px}
#ir-shell .subtitle{color:#dbeafe;margin-top:5px;font-size:13px}
#ir-shell .pill{display:inline-block;background:#d1fae5;color:#065f46;border:1px solid #6ee7b7;padding:5px 12px;border-radius:30px;font-size:11px;font-weight:800}
#ir-shell .section-title{font-size:17px;font-weight:800;margin:24px 0 12px;color:#0f172a;border-right:4px solid #2563eb;padding-right:10px}
#ir-shell .cards{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}
#ir-shell .card{background:#fff;border:1px solid #dbe4f0;border-radius:16px;padding:16px;box-shadow:0 5px 18px rgba(15,23,42,.055);min-width:0;transition:transform .15s ease,box-shadow .15s ease}#ir-shell .card:hover{transform:translateY(-2px);box-shadow:0 10px 24px rgba(15,23,42,.09)}
#ir-shell .metric-label{font-size:11px;color:#64748b}
#ir-shell .metric-value{font-size:21px;font-weight:800;color:#0f172a;margin-top:5px;overflow-wrap:anywhere}
#ir-shell .markets{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px}
#ir-shell .market{background:#fff;border:1px solid #e2e8f0;border-radius:15px;padding:14px}
#ir-shell .market b{font-size:14px;color:#0f172a}
#ir-shell .price{font-size:18px;font-weight:800;color:#0f172a;margin-top:8px;direction:ltr;text-align:right}
#ir-shell .positive{color:#15803d!important}#ir-shell .negative{color:#b91c1c!important}#ir-shell .neutral{color:#64748b!important}
#ir-shell .table-wrap{overflow-x:auto;background:#fff;border:1px solid #e2e8f0;border-radius:16px}
#ir-shell table{width:100%;border-collapse:collapse;min-width:760px}
#ir-shell th{background:#f1f5f9;color:#334155;text-align:right;padding:12px;font-size:11px}
#ir-shell td{border-top:1px solid #e2e8f0;padding:12px;color:#334155;font-size:12px;vertical-align:top}
#ir-shell .muted{color:#64748b;font-size:11px}
#ir-shell .tag{display:inline-block;padding:3px 8px;border-radius:20px;font-size:10px;font-weight:700;background:#e0f2fe;color:#075985}
#ir-shell .tag.good{background:#dcfce7;color:#166534}#ir-shell .tag.warn{background:#fef3c7;color:#92400e}#ir-shell .tag.bad{background:#fee2e2;color:#991b1b}
#ir-shell .notice{background:#fff7ed;border:1px solid #fed7aa;color:#9a3412;border-radius:14px;padding:14px;font-size:12px;line-height:1.9}#ir-controls button,#ir-news-controls button{border-radius:12px!important;font-weight:800!important;min-height:48px!important}#ir-news-controls{display:flex!important;flex-wrap:wrap!important;gap:10px!important}#ir-news-controls button{flex:1 1 260px!important}#ir-status{border:1px solid #dbe4f0;border-radius:12px;padding:10px 14px;background:#f8fafc;color:#0f172a}#ir-dashboard{width:100%}
@media(max-width:850px){#ir-shell .markets{grid-template-columns:repeat(2,minmax(0,1fr))}#ir-shell .cards{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:520px){#ir-shell .hero{padding:14px;gap:10px}#ir-shell .radar-mark{width:56px;height:56px;flex-basis:56px}#ir-shell h1{font-size:20px}#ir-news-controls{display:flex!important;flex-direction:column!important;gap:8px!important}#ir-news-controls button{width:100%!important;flex:1 1 auto!important}}
.token-reports{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:14px;margin:12px 0}
.token-report{background:#fff;border:1px solid #dbe4ee;border-radius:14px;padding:16px;line-height:1.9;overflow-wrap:anywhere}
.token-report h3{font-size:17px;margin:0 0 8px;color:#0f172a}
.token-report h4{font-size:14px;margin:14px 0 5px;color:#1e40af}
.token-report p{margin:6px 0}.token-report ul{padding-right:22px;margin:6px 0}
.token-report a{color:#0369a1;text-decoration:underline}

/* Professional crypto terminal palette */
#ir-shell{background:#07111f;color:#e5edf7;padding:18px;border:1px solid #1e344d;border-radius:22px}
#ir-shell .hero{background:radial-gradient(circle at 85% 20%,rgba(20,184,166,.18),transparent 30%),linear-gradient(115deg,#081526,#10243c 65%,#0b1d30);border-color:#25435e;box-shadow:0 18px 48px rgba(0,0,0,.32)}
#ir-shell .radar-mark{background:#0b1b2c;border:1px solid #1f5360}
#ir-shell h1{letter-spacing:1.2px;color:#f8fafc}#ir-shell .subtitle{color:#9db6cc}
#ir-shell .pill{background:#073b3a;color:#5eead4;border:1px solid #0f766e}
#ir-shell .section-title{color:#e2edf7;border-right-color:#2dd4bf}
#ir-shell .card,#ir-shell .market,#ir-shell .table-wrap{background:#0d1b2b;border-color:#20374f;box-shadow:0 8px 24px rgba(0,0,0,.18)}
#ir-shell .metric-label,#ir-shell .muted{color:#8fa7bc}
#ir-shell .metric-value,#ir-shell .market b,#ir-shell .price{color:#e7f0fa}
#ir-shell th{background:#13263a;color:#c5d5e5}#ir-shell td{border-top-color:#20374f;color:#cbd8e6}
#ir-shell .tag{background:#12354a;color:#7dd3fc}#ir-shell .tag.good{background:#073b32;color:#6ee7b7}
#ir-shell .tag.warn{background:#493514;color:#fcd34d}#ir-shell .tag.bad{background:#4b2029;color:#fda4af}
#ir-shell .notice{background:#2b2415;border-color:#6b4c1e;color:#fcd38d}
#ir-shell #ir-status{background:#0b1b2c;border-color:#25435e;color:#b8cce0}
/* Explicit light surfaces for every content card in the Independent Radar tab.
   These declarations intentionally win over Gradio/browser dark-mode defaults. */
#ir-shell .card,#ir-shell .market,#ir-shell .table-wrap,#ir-shell .token-report,#ir-shell .notice{
  background-color:#ffffff !important;
  border:1px solid #cbd5e1 !important;
}
#ir-shell .section-title,
#ir-shell .card *,#ir-shell .market *,#ir-shell .table-wrap *,
#ir-shell .token-report *,#ir-shell .notice *{
  color:#0f172a !important;
}
#ir-shell .token-report{
  background-color:#ffffff !important;
  color:#0f172a !important;
  border:1px solid #cbd5e1 !important;
}
#ir-shell .token-report h1,#ir-shell .token-report h2,#ir-shell .token-report h3,
#ir-shell .token-report h4,#ir-shell .token-report h5,#ir-shell .token-report h6,
#ir-shell .token-report p,#ir-shell .token-report b,#ir-shell .token-report strong,
#ir-shell .token-report span,#ir-shell .token-report li,#ir-shell .token-report code,
#ir-shell .token-report a,#ir-shell .token-report td,#ir-shell .token-report th{
  color:#0f172a !important;
}
#ir-shell .table-wrap th{background-color:#f1f5f9 !important}
#ir-shell .token-report a{text-decoration:underline !important}

"""

def esc(value):
    return html.escape(str(value if value is not None else "—"),quote=True)

def fmt_num(value):
    try:
        n=float(value)
        return f"{n:,.4f}" if abs(n)<1 else f"{n:,.2f}"
    except (TypeError,ValueError):
        return "—"

def tag(status):
    cls="good" if status in {"QUALIFIED_RESEARCH","EARLY_SIGNAL","STRONG_SETUP"} else ("bad" if status in {"HIGH_RISK","POSSIBLE_DUMP"} else "warn")
    return f'<span class="tag {cls}">{esc(status)}</span>'


def render_viral_section():
    items = X_VIRAL_RADAR.get_recent_items(24)
    cards = []
    for item in items:
        priority = item.get("priority", "WATCH")
        kind = "پست شخصیت کلیدی" if item.get("kind") == "VIP_X_POST" else ("موج توکن DexScreener" if item.get("kind") == "VIRAL_TOKEN" else "ایندکس عمومی X")
        title = item.get("author") if item.get("kind") != "VIRAL_TOKEN" else f"{item.get('name')} ($" + str(item.get('symbol')) + ")"
        link = item.get("url") or item.get("pair_url") or ""
        link_html = f'<a href="{esc(link)}" target="_blank" rel="noopener">مشاهده منبع</a>' if link.startswith(("https://", "http://")) else "لینک منبع موجود نیست"
        related = item.get("related_tokens") or []
        if item.get("kind") == "VIRAL_TOKEN": related = [item]
        token_text = ", ".join(f"{x.get('symbol')} · نقدینگی $" + f"{float(x.get('liquidity_usd') or 0):,.0f} · حجم ۲۴ساعته $" + f"{float(x.get('volume_24h_usd') or 0):,.0f}" for x in related[:3]) or "تطبیق قرارداد معتبر یافت نشد"
        cards.append("<article class='token-report'>"
            f"<h3>{esc(title)}</h3><p><span class='tag'>{esc(kind)}</span> "
            f"<span class='tag {'bad' if priority in {'HIGH','CRITICAL'} else 'warn'}'>{esc(priority)} · {esc(item.get('score'))}/100</span></p>"
            f"<p>{esc(item.get('analysis_fa'))}</p><p><b>دارایی مرتبط:</b> {esc(token_text)}</p><p>{link_html}</p></article>")
    body = "".join(cards) or "<p>هنوز داده جدیدی از منابع عمومی X/RSS یا DexScreener دریافت نشده است.</p>"
    status = X_VIRAL_RADAR.source_status()
    failed = sum(1 for value in status.values() if str(value).startswith("SOURCE_DEGRADED"))
    return ("<div class='section-title'>🐦 رصدگر توییتر و موج‌های ویروسی (VIP & Viral X)</div>"
        f"<div class='muted'>منابع بررسی‌شده: {len(status)} · منابع دچار اختلال: {failed} · تطبیق نقدینگی از DexScreener؛ امتیاز، توصیه خرید نیست.</div>"
        f"<div class='token-reports'>{body}</div>")


def dashboard_html(engine=ENGINE):
    _load_copy_mirror_worker_state()
    discoveries=engine.get_discoveries()
    watchlist=engine.get_watchlist()
    copy_execution_armed = bool(HYPERLIQUID_DERIBIT_MIRROR.execute_enabled)
    copy_execution_label = (
        "قفل‌های اجرای سفارش باز هستند · فقط Deribit Testnet"
        if copy_execution_armed else
        "قفل اجرای سفارش بسته است · حالت فقط خواندنی"
    )
    copy_execution_badge = (
        "● TESTNET COPY EXECUTION ARMED"
        if copy_execution_armed else
        "● COPY MIRROR READ-ONLY · ORDERS LOCKED"
    )
    try:
        markets=engine.market_snapshot()
        market_error=""
    except Exception as exc:
        markets={}
        market_error=f"دریافت بازار عمومی موقتاً ناموفق بود: {type(exc).__name__}"
    market_cards=[]
    for symbol,coin_id in MARKET_IDS.items():
        item=markets.get(coin_id) or {}
        price=item.get("usd"); change=item.get("usd_24h_change")
        tone="positive" if isinstance(change,(int,float)) and change>=0 else ("negative" if isinstance(change,(int,float)) else "neutral")
        change_text=f"{change:+.2f}%" if isinstance(change,(int,float)) else "—"
        market_cards.append(f'<div class="market"><bdi dir="ltr"><b>{symbol}</b></bdi><div class="price">${fmt_num(price)}</div><div class="{tone}">{change_text} · ۲۴ ساعت</div></div>')
    rows=[]
    for row in discoveries:
        try: flags=", ".join(json.loads(row.get("risk_flags_json") or "[]"))
        except (TypeError,ValueError): flags=""
        rows.append("<tr>"
            f"<td><b>{esc(row.get('token_name'))}</b> <bdi dir='ltr'>{esc(row.get('token_symbol'))}</bdi>"
            f"<div class='muted'>{esc(row.get('chain_id'))} · <span dir='ltr'>{esc(row.get('token_address'))}</span></div></td>"
            f"<td dir='ltr'>{fmt_num(row.get('price_usd'))}</td><td>${fmt_num(row.get('liquidity_usd'))}</td>"
            f"<td>${fmt_num(row.get('volume_24h_usd'))}</td><td>{esc(row.get('change_24h_pct'))}%</td>"
            f"<td><b>{esc(row.get('score'))}/100</b></td><td>{tag(row.get('status'))}<div class='muted'>{esc(flags)}</div></td>"
            f"<td><a href='{esc(row.get('pair_url'))}' target='_blank' rel='noopener'>نمودار</a></td></tr>")
    rows_html="".join(rows) or "<tr><td colspan='8'>هنوز کشفی ثبت نشده است؛ جست‌وجوی دستی یا اسکن خودکار را اجرا کن.</td></tr>"
    report_cards=[]
    for row in discoveries[:12]:
        try:
            report_cards.append(engine.format_token_report_html(row))
        except Exception as exc:
            report_cards.append("<article class='token-report'><b>ساخت گزارش ناموفق:</b> "+esc(type(exc).__name__)+"</article>")
    reports_html="".join(report_cards) or "<p>پس از نخستین کشف توکن، گزارش ساختاریافته در این بخش نمایش داده می‌شود.</p>"
    news_rows = []
    for item in engine.news.get_recent_analysis(15):
        try: assets = ", ".join(json.loads(item.get("affected_assets_json") or "[]"))
        except (TypeError, ValueError): assets = ""
        priority = {"CRITICAL":"بحرانی","HIGH":"زیاد","MEDIUM":"متوسط","LOW":"کم"}.get(item.get("priority"),"در انتظار")
        badge_class = "bad" if priority in {"بحرانی", "زیاد"} else ("warn" if priority == "متوسط" else "")
        direction = {"POSITIVE":"مثبت","NEGATIVE":"منفی","RISK_ON":"ریسک‌پذیری بیشتر",
            "RISK_OFF":"ریسک‌گریزی","MIXED":"ترکیبی/نامشخص"}.get(item.get("direction"),"نامشخص")
        event_label = {"MONETARY_POLICY":"سیاست پولی","INFLATION":"تورم","EMPLOYMENT":"اشتغال",
            "ETF_FLOWS":"جریان صندوق‌های قابل معامله","CRYPTO_REGULATION":"مقررات رمزارز",
            "SECURITY_INCIDENT":"رخداد امنیتی","BANKRUPTCY":"ورشکستگی/نکول","EARNINGS":"گزارش درآمد",
            "M_AND_A":"ادغام و تملک","GEOPOLITICS_TRADE":"ژئوپلیتیک و تجارت","ENERGY_SUPPLY":"عرضه انرژی",
            "MARKET_COMMENTARY":"اظهارنظر بازار","CRYPTO_ADOPTION":"پذیرش رمزارز","GENERAL":"خبر عمومی"
            }.get(item.get("event_type"),"رویداد بازار")
        news_rows.append(
            "<tr>" +
            f"<td><b>{esc(item.get('title_fa') or item.get('event_type'))}</b><div class='muted'>{esc(item.get('source'))} · {esc(item.get('published_at'))}</div></td>" +
            f"<td><span class='tag {badge_class}'>{esc(priority)}</span><div class='muted'>{esc(event_label)}</div></td>" +
            f"<td>{esc(direction)}<div class='muted'>اثر {esc(item.get('impact_score'))}/100 · اطمینان {esc(item.get('confidence_score'))}/100</div></td>" +
            f"<td>{esc(assets)}</td><td>{esc(item.get('analysis_fa'))}</td>" +
            f"<td><a href='{esc(item.get('url'))}' target='_blank' rel='noopener'>منبع</a></td></tr>"
        )
    news_rows_html = "".join(news_rows) or "<tr><td colspan='6'>هنوز تحلیل خبری ثبت نشده است؛ اسکن خبر را اجرا کن.</td></tr>"
    watch_rows=[]
    for row in watchlist:
        watch_rows.append(f"<tr><td>{esc(row.get('token_name') or 'در انتظار داده')}</td>"
            f"<td><bdi dir='ltr'>{esc(row.get('token_symbol') or row.get('token_address'))}</bdi></td>"
            f"<td>{esc(row.get('chain_id'))}</td><td>{fmt_num(row.get('price_usd'))}</td>"
            f"<td>{tag(row.get('status') or 'PENDING')}</td></tr>")
    watch_html="".join(watch_rows) or "<tr><td colspan='5'>واچ‌لیست خالی است.</td></tr>"
    qualified=sum(row.get("status") in {"QUALIFIED_RESEARCH","EARLY_SIGNAL","STRONG_SETUP"} for row in discoveries)
    stamp=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f"""
<div id="ir-shell" dir="rtl" lang="fa">
 <div class="hero"><div class="radar-mark">
  <svg width="58" height="58" viewBox="0 0 64 64" aria-label="aircraft radar">
   <circle cx="32" cy="32" r="27" fill="none" stroke="#38bdf8" stroke-width="1.5"/>
   <circle cx="32" cy="32" r="18" fill="none" stroke="#38bdf8" stroke-opacity=".7"/>
   <circle cx="32" cy="32" r="9" fill="none" stroke="#38bdf8" stroke-opacity=".55"/>
   <path d="M32 5V59M5 32H59" stroke="#38bdf8" stroke-opacity=".35"/>
   <path d="M32 32L53 11" stroke="#34d399" stroke-width="2.5" stroke-linecap="round"/>
   <path d="M41 13L53 11L51 23L47 18Z" fill="#f8fafc"/>
   <path d="M28 34L31 28L34 34L43 39L43 42L34 40L33 48L30 48L30 40L21 42L21 39Z" fill="#f8fafc" transform="rotate(-35 32 38)"/>
   <circle cx="32" cy="32" r="2.5" fill="#34d399"/>
  </svg></div>
  <div><h1>INDEPENDENT RADAR</h1><div class="subtitle">موتور پژوهشی کشف رمزارز · هشدار تلگرام · کپی‌ترید Hyperliquid → Deribit Testnet</div>
  <div style="margin-top:10px"><span class="pill">{esc(copy_execution_badge)}</span></div>
  <div class="muted" style="margin-top:6px">{esc(copy_execution_label)}</div></div>
 </div>
 <div class="section-title">نمای کلی رادار</div><div class="cards">
  <div class="card"><div class="metric-label">دارایی‌های کشف‌شده</div><div class="metric-value">{len(discoveries)}</div></div>
  <div class="card"><div class="metric-label">فرصت‌های واجد شرایط پژوهشی</div><div class="metric-value">{qualified}</div></div>
  <div class="card"><div class="metric-label">موارد واچ‌لیست</div><div class="metric-value">{len(watchlist)}</div></div>
  <div class="card"><div class="metric-label">اتصال هشدار تلگرام</div><div class="metric-value" style="font-size:14px">{esc(engine.telegram_status())}</div></div>
 </div>
 <div class="section-title">نبض زنده بازارهای اصلی</div><div class="markets">{''.join(market_cards)}</div>
 <div class="section-title">کشف‌های جدید و رتبه‌بندی</div>
 <div class="table-wrap"><table><thead><tr><th>دارایی / شبکه</th><th>قیمت USD</th><th>نقدینگی</th><th>حجم ۲۴ساعته</th><th>تغییر ۲۴ساعت</th><th>امتیاز</th><th>وضعیت و ریسک</th><th>منبع</th></tr></thead><tbody>{rows_html}</tbody></table></div>
 <div class="section-title">گزارش کامل توکن‌ها · هم‌ساختار با هشدار تلگرام</div><div class="token-reports">{reports_html}</div>
 <div class="section-title">تحلیلگر اخبار اثرگذار بر کریپتو و بورس</div>
 <div class="table-wrap"><table><thead><tr><th>رویداد و منبع</th><th>اولویت</th><th>جهت و امتیازها</th><th>دارایی‌های مرتبط</th><th>تحلیلگر</th><th>لینک</th></tr></thead><tbody>{news_rows_html}</tbody></table></div>
 <div class="section-title">واچ‌لیست شخصی</div><div class="table-wrap"><table><thead><tr><th>نام</th><th>نماد / قرارداد</th><th>شبکه</th><th>قیمت USD</th><th>وضعیت</th></tr></thead><tbody>{watch_html}</tbody></table></div>
 {SIGNAL_VALIDATOR.dashboard_html()}
 {HYPERLIQUID_DERIBIT_MIRROR.dashboard_html()}
 <div class="muted" style="margin-top:8px">آخرین چرخه Hyperliquid → Deribit: {esc(_LAST_COPY_MIRROR_STATUS)}</div>
 <div class="muted" style="margin-top:6px">Worker: {esc(_LAST_COPY_MIRROR_WORKER_STATUS)} · آخرین Heartbeat: {esc(_LAST_COPY_MIRROR_HEARTBEAT_AT or "هنوز ثبت نشده")}</div>
 <div class="notice" style="margin-top:18px">موتور کپی فقط فید عمومی Hyperliquid را می‌خواند و در صورت فعال‌بودن قفل‌های صریح، به Deribit Testnet متصل می‌شود. هیچ مسیر Production یا سفارش Mainnet در این ماژول وجود ندارد.</div>
 <div class="muted" style="margin-top:10px">آخرین رندر داشبورد: {stamp} · منبع داده: DexScreener و CoinGecko · {esc(market_error)}</div>
 <div id="ir-status" style="margin-top:8px">وضعیت اسکن خودکار: {esc(_LAST_SCAN_STATUS)}</div>
{render_viral_section()}
</div>"""

def sync_copytop_view():
    try:
        with _COPY_MIRROR_LOCK:
            result=HYPERLIQUID_DERIBIT_MIRROR.cycle()
        status="چرخه Hyperliquid → Deribit: "+json.dumps(result,ensure_ascii=False)
        return status,dashboard_html()
    except Exception as exc:
        _LOGGER.warning("Hyperliquid -> Deribit mirror cycle failed: %s",type(exc).__name__)
        return "چرخه کپی Hyperliquid ناموفق بود: "+type(exc).__name__,dashboard_html()

def record_verified_fill_view(wallet,tx_hash,log_index,chain,token,side,quantity,price,at,fee):
    try:
        result=COPYTOP_FIFO.record_verified_fill(wallet,tx_hash,log_index,chain,token,side,quantity,price,at,fee)
        return "ثبت Fill: "+json.dumps(result,ensure_ascii=False),dashboard_html()
    except Exception as exc:
        return "Fill ثبت نشد: "+str(exc),dashboard_html()

def refresh_view():
    return "داشبورد به‌روزرسانی شد.",dashboard_html()

def do_search(query):
    try:
        rows=ENGINE.search(query)
        capture_validation_snapshots(rows)
        return f"جست‌وجوی دستی کامل شد؛ {len(rows)} جفت‌ارز ذخیره شد.",dashboard_html()
    except Exception as exc:
        return f"جست‌وجو ناموفق: {type(exc).__name__}: {exc}",dashboard_html()

def do_scan():
    try:
        result=ENGINE.scan_latest(send_alerts=False)
        capture_validation_snapshots(result.get("items", []))
        status=f"اسکن کامل شد: {result['found']} دارایی، {result['qualified']} واجد شرایط. این عملیات پیام تلگرام ارسال نمی‌کند."
        if result["errors"]: status+=" خطاهای محدود: "+", ".join(result["errors"])
        return status,dashboard_html()
    except Exception as exc:
        return f"اسکن ناموفق: {type(exc).__name__}: {exc}",dashboard_html()

def do_alerts():
    try:
        discovery=ENGINE.scan_latest(send_alerts=False)
        capture_validation_snapshots(discovery.get("items",[]))
        news=ENGINE.news.scan_and_notify(send_alerts=False)
        digest=_deliver_cycle_digest(discovery,news)
        if digest.get("status")=="SENT":
            status=f"گزارش یکپارچه ارسال شد؛ شناسه پیام {digest.get('message_id')} · خبر {digest.get('news_count')} · توکن {digest.get('token_count')}."
        elif digest.get("status")=="NOT_CONFIGURED":
            status="Secretهای مستقل تلگرام تنظیم نشده‌اند؛ گزارشی ارسال نشد."
        else: status="ارسال گزارش یکپارچه ناموفق بود: "+str(digest.get("reason","UNKNOWN"))
        return status,dashboard_html()
    except Exception as exc: return f"ارسال گزارش یکپارچه ناموفق بود: {type(exc).__name__}.",dashboard_html()

def do_news_scan():
    try:
        discovery=ENGINE.scan_latest(send_alerts=False)
        capture_validation_snapshots(discovery.get("items",[]))
        result=ENGINE.news.scan_and_notify(send_alerts=False)
        digest=_deliver_cycle_digest(discovery,result)
        sources=result.get("sources") or {}
        status=("چرخه یکپارچه: {} خبر · {} تحلیل · {} اولویت بالا/بحرانی · {} متوسط · {} توکن · تلگرام {} · Google News {}/{} · RSS {}/{}"
          ).format(result.get("found",0),len(result.get("analyzed",[])),result.get("high_priority",0),result.get("medium_priority",0),
          discovery.get("found",0),digest.get("status","UNKNOWN"),sources.get("google_news_queries_ok",0),sources.get("google_news_queries_total",0),
          sources.get("fallback_feeds_ok",0),sources.get("fallback_feeds_total",0))
        if result.get("errors"): status+=" · خطا: "+", ".join(result["errors"][:4])
        return status,dashboard_html()
    except Exception as exc: return "اسکن گزارش یکپارچه ناموفق بود: {}.".format(type(exc).__name__),dashboard_html()

def do_market_intelligence(symbol,chain,address):
    try:
        symbol=str(symbol or "").strip().upper()
        address=str(address or "").strip()
        row=None
        if address:
            matches=ENGINE.search(address,limit=20)
            capture_validation_snapshots(matches)
            row=next((item for item in matches if item.get("token_address","").lower()==address.lower()),None)
            if row is None:
                return "قرارداد در نتایج DexScreener تطبیق داده نشد؛ تحلیل متوقف شد.",dashboard_html(),""
        elif not symbol:
            return "نماد یا آدرس قرارداد لازم است.",dashboard_html(),""
        if row and chain and row.get("chain_id") != chain:
            return "شبکه انتخابی با شبکه قرارداد تطبیق ندارد؛ تحلیل متوقف شد.",dashboard_html(),""
        report=INTELLIGENCE.analyze(row=row,symbol=symbol or (row or {}).get("token_symbol"))
        news_items=ENGINE.news.get_recent_analysis(100)
        related=[]
        for item in news_items:
            try: assets=json.loads(item.get("affected_assets_json") or "[]")
            except (TypeError,ValueError): assets=[]
            if report["asset"] in assets:
                related.append(item)
        report["related_news"]=related[:5]
        status="تحلیل چندعاملی در داشبورد نمایش داده شد؛ خروجی تلگرام فقط در گزارش یکپارچه چرخه منتشر می‌شود."
        return status,dashboard_html(),INTELLIGENCE.format_persian(report)
    except Exception as exc:
        return "تحلیل چندعاملی ناموفق بود: "+type(exc).__name__,dashboard_html(),""

def do_sample_news():
    result=ENGINE.news.send_sample()
    if result.get("status")=="SENT":
        status="نمونه هشدار فارسی به تلگرام ارسال شد؛ شناسه پیام: {}. متن نمونه ساختگی و با برچسب آزمایشی است.".format(result.get("message_id") or "ثبت‌نشده")
    elif result.get("status")=="NOT_CONFIGURED":
        status="ارسال نمونه ممکن نشد؛ Secretهای مستقل تلگرام تنظیم نشده‌اند."
    else:
        status="ارسال نمونه ناموفق بود؛ کد خطا: {}".format(result.get("reason","UNKNOWN"))
    return status,dashboard_html()

def do_telegram_test():
    try:
        result=ENGINE.telegram_test()
        if result.get("status")=="SENT":
            status=f"تلگرام تأیید شد؛ پیام آزمایشی ارسال شد (شناسه پیام: {result.get('message_id') or 'ثبت‌نشده'})."
        elif result.get("status")=="NOT_CONFIGURED":
            status="تست انجام نشد: Secretهای مستقل تلگرام در محیط Hugging Face تنظیم نشده‌اند."
        else:
            status=f"تست تلگرام ناموفق بود؛ کد خطا: {result.get('reason','UNKNOWN')}."
        return status,dashboard_html()
    except Exception as exc:
        return f"تست تلگرام ناموفق بود؛ خطای داخلی: {type(exc).__name__}.",dashboard_html()
def add_watch(chain,address):
    try:
        ENGINE.add_watchlist(chain,address)
        return "دارایی به واچ‌لیست مستقل اضافه شد.",dashboard_html()
    except Exception as exc:
        return f"افزودن ناموفق: {type(exc).__name__}: {exc}",dashboard_html()

def _delayed_background_worker_start():
    """Start research scanning only; GitHub Actions is the sole scheduled copy executor."""
    time.sleep(15)
    try:
        start_background_scanner()
    except Exception:
        _LOGGER.exception("Independent Radar scanner startup failed safely")
    # Copy execution is owned exclusively by the 15-minute GitHub Actions workflow.
    # The Space only reads the durable worker heartbeat and last result from Turso.


def _schedule_background_workers():
    """Schedule one delayed daemon bootstrap from the host Space entrypoint."""
    global _BACKGROUND_START_SCHEDULED
    with _BACKGROUND_START_LOCK:
        if _BACKGROUND_START_SCHEDULED:
            return False
        _BACKGROUND_START_SCHEDULED = True
        threading.Thread(
            target=_delayed_background_worker_start,
            name="independent-radar-worker-bootstrap",
            daemon=True,
        ).start()
    return True


def render_independent_radar_tab():
    """Mount the independent radar as a sibling tab in the host Gradio Blocks."""
    with gr.Tab("📡 Independent Radar · رادار مستقل"):
        # Keep the light theme scoped to this tab; do not override the legacy dashboard.
        scoped_css = CSS.replace(
            "body,.gradio-container{background:#f8fafc!important;color:#0f172a!important;font-family:Vazirmatn,Tahoma,Arial,sans-serif!important}",
            "#ir-shell{background:#07111f!important;color:#e5edf7!important;font-family:Vazirmatn,Tahoma,Arial,sans-serif!important}"
        ).replace(".gradio-container{max-width:1480px!important;margin:auto!important}footer{display:none!important}", "")
        scoped_css = scoped_css.replace(".gradio-container *{font-family:Vazirmatn,Tahoma,Arial,sans-serif}", "#ir-shell *{font-family:Vazirmatn,Tahoma,Arial,sans-serif}")
        scoped_css += "\n#paper-mirror-controls,#paper-mirror-controls *{color:#f8fafc!important}#paper-mirror-controls button{color:#f8fafc!important}#paper-mirror-controls .prose,#paper-mirror-controls .markdown{background:#0b1728!important;color:#f8fafc!important;border-color:#334155!important}#paper-mirror-controls p,#paper-mirror-controls li,#paper-mirror-controls strong,#paper-mirror-controls b,#paper-mirror-controls h1,#paper-mirror-controls h2,#paper-mirror-controls h3{color:#f8fafc!important}\n#ir-shell .notice,#ir-shell .notice *{background:#0b1728!important;color:#f8fafc!important;border-color:#334155!important}#ir-shell .token-report{background:#0b1728!important;color:#f8fafc!important;border:1px solid #334155!important}#ir-shell .token-report *{color:#f8fafc!important}#ir-shell .token-report h3,#ir-shell .token-report p,#ir-shell .token-report b,#ir-shell .token-report strong,#ir-shell .token-report span,#ir-shell .token-report li{color:#f8fafc!important}#ir-shell .token-report a{color:#7dd3fc!important}#ir-shell .token-report .muted{color:#cbd5e1!important}\n#ir-status,#ir-status *{background:#0b1728!important;color:#f8fafc!important;border-color:#334155!important}\n#ir-shell #paper-mirror-ledger,#ir-shell #paper-mirror-ledger *{color:#f8fafc!important}#ir-shell #paper-mirror-ledger th,#ir-shell #paper-mirror-ledger td,#ir-shell #paper-mirror-ledger p,#ir-shell #paper-mirror-ledger h3,#ir-shell #paper-mirror-ledger h4,#ir-shell #paper-mirror-ledger b{color:#f8fafc!important}#ir-shell #paper-mirror-ledger table{width:100%;border-collapse:collapse}#ir-shell #paper-mirror-ledger th,#ir-shell #paper-mirror-ledger td{border:1px solid #334155;padding:8px;text-align:right}#ir-shell #paper-mirror-ledger{background:#0b1728;border:1px solid #334155;border-radius:14px;padding:14px}\n"
        scoped_css += "\n#ir-shell .token-report{background:#0b1728!important;color:#f8fafc!important}#ir-shell .token-report *{color:#f8fafc!important}\n"
        scoped_css += """
/* Mobile/system dark-mode override: keep the complete Copy Mirror panel and live dashboard readable. */
#paper-mirror-controls,#paper-mirror-controls *{color:#0f172a!important;color-scheme:light!important}
#paper-mirror-controls{background:#f8fafc!important;border:1px solid #cbd5e1!important;border-radius:14px!important;padding:14px!important}
#paper-mirror-controls .prose,#paper-mirror-controls .markdown,#paper-mirror-controls p,
#paper-mirror-controls li,#paper-mirror-controls strong,#paper-mirror-controls b,
#paper-mirror-controls h1,#paper-mirror-controls h2,#paper-mirror-controls h3{
  background:#f8fafc!important;color:#0f172a!important
}
#paper-mirror-controls button{background:#2563eb!important;color:#ffffff!important;border:1px solid #1d4ed8!important}
#ir-dashboard{background:#f8fafc!important;color:#0f172a!important;color-scheme:light!important}
#ir-dashboard,#ir-dashboard *{forced-color-adjust:none}
#ir-dashboard .card,#ir-dashboard .market,#ir-dashboard .table-wrap,
#ir-dashboard .token-report,#ir-dashboard .notice,#ir-dashboard #ir-status,
#ir-dashboard #paper-mirror-ledger{
  background:#ffffff!important;color:#0f172a!important;border-color:#cbd5e1!important
}
#ir-dashboard .card *,#ir-dashboard .market *,#ir-dashboard .table-wrap *,
#ir-dashboard .token-report *,#ir-dashboard .notice *,#ir-dashboard #ir-status *,
#ir-dashboard #paper-mirror-ledger *{color:#0f172a!important}
#ir-dashboard th{background:#e2e8f0!important;color:#0f172a!important}
#ir-dashboard td{background:#ffffff!important;color:#0f172a!important}
#ir-dashboard a{color:#075985!important}
@media(max-width:600px){
  #paper-mirror-controls{padding:12px!important;margin:8px 0!important}
  #ir-dashboard{overflow-x:hidden!important}
  #ir-dashboard .table-wrap{max-width:100%!important;overflow-x:auto!important}
}
"""
        scoped_css += "\n/* Never dim the dashboard while Gradio refreshes its HTML output. */\n#ir-dashboard,\n#ir-dashboard.pending,\n#ir-dashboard.generating,\n#ir-dashboard.loading,\n#ir-dashboard .pending,\n#ir-dashboard .generating,\n#ir-dashboard .loading,\n#ir-dashboard [data-testid=\"html\"]{\n  opacity:1 !important;\n  filter:none !important;\n  -webkit-filter:none !important;\n}\n#ir-dashboard *,#ir-dashboard *::before,#ir-dashboard *::after{\n  opacity:1 !important;\n  filter:none !important;\n  -webkit-filter:none !important;\n}\n"
        scoped_css += "\n/* Prevent Gradio's outer pending/loading wrappers from dimming the page. */\n.gradio-container,\n.gradio-container .wrap,\n.gradio-container .wrap.default,\n.gradio-container .pending,\n.gradio-container .generating,\n.gradio-container [class*=\"wrap\"],\n.gradio-container [class*=\"pending\"],\n.gradio-container [class*=\"generating\"],\n.gradio-container [data-testid=\"loading\"],\n.gradio-container [data-testid=\"progress-bar\"],\n.gradio-container .wrap.pending,\n.gradio-container .wrap.generating {\n  opacity:1 !important;\n  background-color:transparent !important;\n  backdrop-filter:none !important;\n  -webkit-backdrop-filter:none !important;\n  filter:none !important;\n  -webkit-filter:none !important;\n}\n.gradio-container .pending *,\n.gradio-container .generating *,\n.gradio-container .wrap.pending *,\n.gradio-container .wrap.generating * {\n  opacity:1 !important;\n  filter:none !important;\n  -webkit-filter:none !important;\n  backdrop-filter:none !important;\n  -webkit-backdrop-filter:none !important;\n}\n"
        gr.HTML("<style>" + scoped_css + "</style>")
        status=gr.Markdown("آماده؛ موتور مستقل و بدون اتصال معاملاتی.",elem_id="ir-status")
        with gr.Row(elem_id="ir-controls"):
            query=gr.Textbox(label="جست‌وجوی دستی نام، نماد یا قرارداد",placeholder="مثلاً PEPE یا آدرس قرارداد",scale=4)
            search_btn=gr.Button("جست‌وجوی رادار",variant="primary")
            scan_btn=gr.Button("اسکن خودکار DexScreener")
            alert_btn=gr.Button("ارسال گزارش یکپارچه تلگرام",variant="secondary")
            test_telegram_btn=gr.Button("تست پیام تلگرام",variant="secondary")
            refresh_btn=gr.Button("به‌روزرسانی",variant="secondary")
        with gr.Row():
            intel_symbol=gr.Textbox(label="نماد بازار",placeholder="BTC / ETH / SOL / XRP",scale=1)
            intel_chain=gr.Dropdown(choices=["solana","ethereum","base","bsc","arbitrum","polygon","optimism","avalanche"],value="solana",label="شبکه قرارداد",scale=1)
            intel_address=gr.Textbox(label="آدرس قرارداد (برای DEX)",placeholder="اختیاری برای BTC/ETH؛ لازم برای توکن DEX",scale=2)
            intel_btn=gr.Button("تحلیل چندعاملی · افزودن به گزارش یکپارچه",variant="primary")
        intel_report=gr.HTML("<div class='notice'>برای تحلیل یک نماد CEX یا آدرس قرارداد DEX از این بخش استفاده کن.</div>")
        with gr.Row(elem_id="ir-news-controls"):
            news_btn=gr.Button("📰 ساخت و ارسال گزارش یکپارچه",variant="secondary")
            sample_news_btn=gr.Button("🧪 ارسال نمونه هشدار فارسی",variant="primary")
        with gr.Row():
            chain=gr.Dropdown(choices=sorted(["solana","ethereum","base","bsc","arbitrum","polygon","optimism","avalanche","sui","ton"]),value="solana",label="شبکه واچ‌لیست")
            address=gr.Textbox(label="آدرس قرارداد",placeholder="Token contract address")
            add_btn=gr.Button("افزودن به واچ‌لیست")
        with gr.Group(elem_id="paper-mirror-controls"):
            gr.Markdown("### Hyperliquid → Deribit Testnet · Copy Mirror")
            gr.Markdown("منبع: Copy.top Hyperliquid · حداکثر ۵ تریدر منتخب هم‌زمان با دفتر تخصیص مجازی؛ پوزیشن‌های صرافی به‌صورت Netting تجمیع می‌شوند · Copy **0.25x** · سقف هر پوزیشن **50 USD** · FIRE AT **2 L** · Poll هر **۶۰ ثانیه**. وضعیت Mirror و ژورنال اجرا در Turso پایدار ذخیره می‌شود. انتساب PnL از نوع **basket-only** است و سود/زیان لیدر مجزا ادعا نمی‌شود. پوزیشن‌های موجود در اولین Snapshot فقط Baseline می‌شوند و تعقیب نمی‌شوند؛ تغییرات بعدی با قرارداد دقیق Deribit همگام می‌شوند. بدون SL/TP مستقل؛ خروج تابع کاهش/بسته‌شدن پوزیشن اصلی است. ارسال سفارش فقط با هر دو قفل صریح DERIBIT_TESTNET_COPY_ENABLED=true و DERIBIT_TESTNET_ORDERS_ENABLED=true و کلیدهای Testnet امکان‌پذیر است.")
            copytop_sync_btn=gr.Button("اجرای چرخه Hyperliquid → Deribit اکنون",variant="primary")
        dashboard=gr.HTML(dashboard_html(),elem_id="ir-dashboard")
        copytop_sync_btn.click(sync_copytop_view,outputs=[status,dashboard],show_progress="hidden")
        search_btn.click(do_search,inputs=query,outputs=[status,dashboard],show_progress="hidden")
        scan_btn.click(do_scan,outputs=[status,dashboard],show_progress="hidden")
        alert_btn.click(do_alerts,outputs=[status,dashboard],show_progress="hidden")
        test_telegram_btn.click(do_telegram_test,outputs=[status,dashboard],show_progress="hidden")
        intel_btn.click(do_market_intelligence,inputs=[intel_symbol,intel_chain,intel_address],outputs=[status,dashboard,intel_report],show_progress="hidden")
        news_btn.click(do_news_scan,outputs=[status,dashboard],show_progress="hidden")
        sample_news_btn.click(do_sample_news,outputs=[status,dashboard],show_progress="hidden")
        refresh_btn.click(refresh_view,outputs=[status,dashboard],show_progress="hidden")
        add_btn.click(add_watch,inputs=[chain,address],outputs=[status,dashboard],show_progress="hidden")
        timer=gr.Timer(60)
        timer.tick(refresh_view,outputs=[status,dashboard],show_progress="hidden")


def build_app():
    """Standalone entry point retained for local testing; the host dashboard mounts render_independent_radar_tab()."""
    with gr.Blocks(title="Independent Radar — Crypto Discovery",
        theme=gr.themes.Soft(primary_hue="blue",secondary_hue="slate",neutral_hue="slate")) as demo:
        with gr.Tabs():
            render_independent_radar_tab()
    # Gradio invokes this callback only after the web app has been launched
    # and a browser has loaded the page; the callback itself returns immediately.
    demo.load(_schedule_background_workers, inputs=None, outputs=None, show_progress="hidden")
    # Start workers from the Space process lifecycle, not from a browser load event.
    _schedule_background_workers()
    return demo

if __name__=="__main__":
    build_app().queue().launch(server_name="0.0.0.0",server_port=int(os.getenv("PORT","7860")))
