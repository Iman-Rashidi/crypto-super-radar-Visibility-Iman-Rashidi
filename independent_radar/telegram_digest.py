"""One-message evidence-labelled Telegram digest for Independent Radar."""
from __future__ import annotations
import html
from datetime import datetime, timezone

MAX_TELEGRAM_UTF16=4096

def _esc(value, default="ناموجود"):
    return html.escape(str(value if value not in (None,"") else default),quote=True)

def _units(text):
    return len(text.encode("utf-16-le"))//2

def build_cycle_digest(news_items,token_rows,wallet_report=None,generated_at=None,stats=None):
    news=sorted(list(news_items or []),key=lambda x:({"CRITICAL":4,"HIGH":3,"MEDIUM":2,"LOW":1}.get(x.get("priority"),0),int(x.get("impact_score") or 0),int(x.get("confidence_score") or 0)),reverse=True)
    tokens=sorted(list(token_rows or []),key=lambda x:int(x.get("score") or 0),reverse=True)
    stamp=generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines=["🛰 <b>INDEPENDENT CRYPTO RADAR</b>","━━━━━━━━━━━━━━━━━━━━",
           f"📡 <b>گزارش یکپارچه چرخه</b> · {_esc(stamp)}",
           f"اخبار در صف ارسال: {len(news)} · پروفایل غربال‌شده: {(stats or {}).get('screened_profiles', len(tokens))} · پشتیبانی‌شده: {(stats or {}).get('supported_profiles', len(tokens))} · نامزد ثبت‌شده: {(stats or {}).get('found', len(tokens))} · نمایش‌داده‌شده: {min(len(tokens),4)}","",
           "📰 <b>۱ | اخبار و رویدادهای اثرگذار</b>"]
    if not news: lines.append("خبر تازه و واجد شرایطی در صف ارسال نیست.")
    for i,item in enumerate(news[:4],1):
        assets=item.get("affected_assets") or []
        if isinstance(assets,str): assets=[assets]
        corroborating=item.get("corroborating_sources") or []
        source_state=f"تأیید رسانه‌ای: {len(set(corroborating))} منبع" if len(set(corroborating))>1 else "تأیید مستقل دوم موجود نیست"
        direction={"POSITIVE":"مثبت","NEGATIVE":"منفی","RISK_ON":"ریسک‌پذیری","RISK_OFF":"ریسک‌گریزی","MIXED":"ترکیبی/نامشخص"}.get(item.get("direction"),"نامشخص")
        priority={"CRITICAL":"بحرانی","HIGH":"زیاد","MEDIUM":"متوسط","LOW":"کم"}.get(item.get("priority"),"نامشخص")
        lines.extend([f"<b>{i}. {_esc(item.get('title_fa') or item.get('title'))}</b>",
          f"اولویت {priority} · {_esc(item.get('event_label_fa') or item.get('event_type'))} · جهت {direction}",
          f"دارایی‌ها: {_esc(', '.join(assets) if assets else 'ارتباط مستقیم با دارایی مشخص نشد')} · اثر {item.get('impact_score','—')}/100 · اطمینان {item.get('confidence_score','—')}/100 · اعتبار منبع {item.get('source_quality','—')}/100",
          f"تحلیل: {_esc(item.get('analysis_fa'))}",
          f"خلاصه: {_esc(item.get('summary_fa'))}",
          f"سناریوی مثبت: {_esc(item.get('bull_case_fa'))}",
          f"سناریوی منفی: {_esc(item.get('bear_case_fa'))}",
          f"واکنش بازار: {_esc(item.get('market_reaction_fa') or 'واکنش قیمت معتبر موجود نیست')}",
          f"منبع: {_esc(item.get('source'))} · {_esc(item.get('published_at'))} · {source_state}",
          f"<a href=\"{_esc(item.get('url'))}\">مشاهده منبع</a>",""])
    lines += ["📈 <b>۲ | سیگنال‌ها و توکن‌های مرتبط</b>"]
    if not tokens: lines.append("نامزد توکن تازه‌ای در داده‌های این چرخه ثبت نشد.")
    for row in tokens[:4]:
        status={"STRONG_SETUP":"شتاب قوی؛ نیازمند راستی‌آزمایی","EARLY_SIGNAL":"نشانه اولیه","QUALIFIED_RESEARCH":"واجد شرایط پژوهشی","POSSIBLE_DUMP":"هشدار احتمال تخلیه","HIGH_RISK":"ریسک بالا","NEW_UNVERIFIED":"جدید و تأییدنشده","WATCH":"فقط پایش"}.get(row.get("status"),row.get("status") or "نامشخص")
        flags=row.get("risk_flags") or []
        if isinstance(flags,str):
            try:
                import json as _json; flags=_json.loads(flags)
            except Exception: flags=[flags]
        flag_fa=", ".join({"LOW_LIQUIDITY":"نقدینگی کم","LOW_VOLUME":"حجم کم","EXTREME_24H_MOVE":"حرکت افراطی ۲۴ساعته","NEGATIVE_1H_REVERSAL":"برگشت منفی یک‌ساعته","LOW_BUY_PRESSURE":"فشار خرید کم","VERY_NEW_OR_UNKNOWN_AGE":"خیلی تازه/سن نامعلوم"}.get(f,f) for f in flags) or "بدون پرچم ریسک ثبت‌شده"
        warn="⚠️ هشدار، نه سیگنال خرید · " if row.get("status") in {"POSSIBLE_DUMP","HIGH_RISK"} else ""
        lines.append(f"• {warn}<b>{_esc(row.get('token_symbol'))}</b> · {_esc(row.get('chain_id'))} · امتیاز غربال {row.get('score','—')}/100 · {status}\nقیمت $ {_esc(row.get('price_usd'))} · نقدینگی $ {_esc(row.get('liquidity_usd'))} · حجم ۲۴ساعته $ {_esc(row.get('volume_24h_usd'))}\nریسک‌ها: {_esc(flag_fa)}\nقرارداد: <code>{_esc(row.get('token_address'))}</code> · <a href=\"{_esc(row.get('pair_url'))}\">بازار</a>")
    lines += ["","🐋 <b>۳ | جریان نهنگ‌ها و آدرس والت‌ها</b>"]
    wallets=(wallet_report or {}).get("wallet_activity") or []
    if wallets:
        for wallet in wallets[:3]:
            lines.append(f"آدرس مالک حساب نمونه: <code>{_esc(wallet.get('wallet'))}</code> · موجودی توکن: {_esc(wallet.get('token_balance'))}")
            for event in (wallet.get("recent_events") or [])[:2]:
                interpretation="نشانه Swap در لاگ؛ نیازمند تطبیق مسیر معامله" if event.get("interpretation")=="SWAP_INSTRUCTION_OBSERVED" else "انتقال/رویداد؛ خرید یا فروش اثبات نشده"
                lines.append(f"↳ {_esc(event.get('direction'))} · تغییر موجودی {_esc(event.get('token_delta'))} · {interpretation} · <code>{_esc(event.get('signature'))}</code>")
        lines.append("این‌ها مالکان نمونه حساب‌های بزرگ توکن‌اند؛ نهنگ بودن مالک و خرید/فروش فقط با این نمونه اثبات نمی‌شود.")
    else:
        lines.append("شاهد نهنگ: نمونه مالکان بزرگ بررسی شد ولی خرید/فروش تأییدشده‌ای ثابت نشد؛ آدرس والت نهنگِ تأییدشده در این چرخه موجود نیست. آمار عمومی معاملات خرید/فروش، آدرس قرارداد و انتقال توکن به‌تنهایی اثبات فعالیت نهنگ نیست.")
    lines += ["","🧭 <b>۴ | جمع‌بندی و کنترل اعتبار</b>",
      "منبع و زمان هر داده جداگانه درج شده‌اند؛ هم‌زمانی قیمت و خبر رابطه علّی را ثابت نمی‌کند.",
      "موارد فاقد تأیید مستقل یا داده ناقص، سیگنال قطعی محسوب نمی‌شوند.",
      "━━━━━━━━━━━━━━━━━━━━","🔒 پژوهشی و فقط خواندنی · بدون توصیه شخصی · بدون سفارش خودکار · <b>NO_TRADE</b>"]
    while _units("\n".join(lines))>MAX_TELEGRAM_UTF16:
        heads=[i for i,line in enumerate(lines) if line.startswith("<b>") and ". " in line[:8]]
        if len(heads)>1:
            start=heads[-1]; end=next((j for j in range(start+1,len(lines)) if lines[j].startswith(("📈 ","🐋 ","🧭 "))),len(lines))
            del lines[start:end]; continue
        token_heads=[i for i,line in enumerate(lines) if line.startswith("• <b>")]
        if len(token_heads)>1: del lines[token_heads[-1]]; continue
        break
    result="\n".join(lines)
    if _units(result)>MAX_TELEGRAM_UTF16: raise ValueError("DIGEST_TOO_LONG")
    return result

def send_cycle_digest(session,token,chat_id,news_items,token_rows,wallet_report=None,stats=None):
    if not token or not chat_id: return {"status":"NOT_CONFIGURED"}
    message=build_cycle_digest(news_items,token_rows,wallet_report,stats=stats)
    try:
        response=session.post(f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id":chat_id,"text":message,"parse_mode":"HTML","disable_web_page_preview":True},timeout=15)
        response.raise_for_status(); payload=response.json()
        if not payload.get("ok"): return {"status":"FAILED","reason":"TELEGRAM_API_REJECTED"}
        return {"status":"SENT","message_id":(payload.get("result") or {}).get("message_id"),
                "news_count":len(news_items or []),"token_count":len(token_rows or []),"message_units":_units(message)}
    except Exception as exc: return {"status":"FAILED","reason":type(exc).__name__}
