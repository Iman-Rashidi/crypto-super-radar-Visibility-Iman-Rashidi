"""Read-only Plotly candlestick and conservative Elliott-wave research tab."""
from __future__ import annotations

from datetime import datetime, timezone
import math
import re
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import requests

SYMBOLS = ("BTC-USDT", "ETH-USDT", "SOL-USDT", "XRP-USDT", "LINK-USDT")
TIMEFRAMES = {"15m": "15m", "1H": "1h", "4H": "4h", "1D": "1d"}
BINANCE_KLINES = "https://api.binance.com/api/v3/klines"
FIBONACCI = (0.236, 0.382, 0.5, 0.618, 0.786)


def normalize_symbol(selected: str, custom: str = "") -> str:
    raw = (custom or selected or "BTC-USDT").strip().upper().replace("/", "-").replace("_", "-")
    raw = raw.replace("-", "")
    if not re.fullmatch(r"[A-Z0-9]{5,20}", raw) or not raw.endswith("USDT"):
        raise ValueError("نماد باید به شکل BTC-USDT یا یک جفت معتبر با USDT باشد.")
    return raw


def fetch_candles(symbol: str, timeframe: str, *, session: Any = requests, limit: int = 250) -> pd.DataFrame:
    if timeframe not in TIMEFRAMES:
        raise ValueError("تایم‌فریم پشتیبانی نمی‌شود.")
    normalized = normalize_symbol(symbol)
    response = session.get(
        BINANCE_KLINES,
        params={"symbol": normalized, "interval": TIMEFRAMES[timeframe], "limit": max(60, min(int(limit), 500))},
        timeout=15,
    )
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list) or len(rows) < 30:
        raise ValueError("حداقل ۳۰ کندل معتبر از منبع بازار دریافت نشد.")
    columns = ["open_time", "open", "high", "low", "close", "volume", "close_time",
               "quote_volume", "trades", "taker_buy_base", "taker_buy_quote", "ignore"]
    frame = pd.DataFrame(rows, columns=columns)
    for name in ("open", "high", "low", "close", "volume"):
        frame[name] = pd.to_numeric(frame[name], errors="coerce")
    frame["open_time"] = pd.to_datetime(pd.to_numeric(frame["open_time"], errors="coerce"), unit="ms", utc=True)
    frame["close_time"] = pd.to_numeric(frame["close_time"], errors="coerce")
    frame = frame.dropna(subset=["open_time", "open", "high", "low", "close", "volume"])
    frame = frame.set_index("open_time").sort_index()
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    if len(frame) and float(frame["close_time"].iloc[-1]) > now_ms:
        frame = frame.iloc[:-1]
    if len(frame) < 30 or frame.index.has_duplicates:
        raise ValueError("تاریخچه کندل پس از حذف کندل ناتمام کافی نیست.")
    values = frame[["open", "high", "low", "close", "volume"]].to_numpy(dtype=float)
    if not all(math.isfinite(float(x)) for row in values for x in row) or (frame[["open", "high", "low", "close"]] <= 0).any().any():
        raise ValueError("داده OHLCV نامعتبر است.")
    if (frame["high"] < frame[["open", "close", "low"]].max(axis=1)).any() or (frame["low"] > frame[["open", "close", "high"]].min(axis=1)).any():
        raise ValueError("ساختار OHLC کندل‌ها ناسازگار است.")
    return frame[["open", "high", "low", "close", "volume"]]


def confirmed_pivots(frame: pd.DataFrame, timeframe: str) -> list[dict]:
    close = frame["close"].astype(float).to_numpy()
    if len(close) < 30:
        return []
    volatility = float(pd.Series(close).pct_change().abs().tail(14).median())
    floor = {"15m": 0.004, "1H": 0.007, "4H": 0.012, "1D": 0.02}[timeframe]
    ceiling = {"15m": 0.08, "1H": 0.10, "4H": 0.12, "1D": 0.15}[timeframe]
    threshold = min(max(floor, volatility * 2.0), ceiling)
    direction, high_i, low_i = 0, 0, 0
    high = low = close[0]
    pivots = []

    def add(idx: int, kind: str, confirmed: int):
        if pivots and (pivots[-1]["kind"] == kind or pivots[-1]["index"] == idx):
            return
        pivots.append({"index": idx, "kind": kind, "price": float(close[idx]),
                       "timestamp": frame.index[idx], "confirmed_at": frame.index[confirmed]})

    for i, price in enumerate(close[1:], 1):
        if direction == 0:
            high = max(high, price)
            if price >= low * (1 + threshold):
                add(low_i, "LOW", i)
                direction, high_i, high = 1, i, price
            else:
                low = min(low, price)
                if price <= high * (1 - threshold):
                    add(high_i, "HIGH", i)
                    direction, low_i, low = -1, i, price
        elif direction > 0:
            if price >= high:
                high_i, high = i, price
            elif price <= high * (1 - threshold):
                add(high_i, "HIGH", i)
                direction, low_i, low = -1, i, price
        else:
            if price <= low:
                low_i, low = i, price
            elif price >= low * (1 + threshold):
                add(low_i, "LOW", i)
                direction, high_i, high = 1, i, price
    return pivots


def _impulse(points: list[dict]) -> str | None:
    if len(points) != 6:
        return None
    p = [x["price"] for x in points]
    k = [x["kind"] for x in points]
    if k == ["LOW", "HIGH", "LOW", "HIGH", "LOW", "HIGH"]:
        if p[1] > p[0] and p[2] > p[0] and p[2] < p[1] and p[3] > p[1] and p[4] > p[2] and p[4] < p[3] and p[5] > p[3]:
            return "صعودی"
    if k == ["HIGH", "LOW", "HIGH", "LOW", "HIGH", "LOW"]:
        if p[1] < p[0] and p[2] < p[0] and p[2] > p[1] and p[3] < p[1] and p[4] < p[2] and p[4] > p[3] and p[5] < p[3]:
            return "نزولی"
    return None


def analyze_waves(frame: pd.DataFrame, timeframe: str) -> dict:
    pivots = confirmed_pivots(frame, timeframe)
    impulse = None
    impulse_points = []
    correction = None
    if len(pivots) >= 6:
        for start in range(len(pivots) - 6, -1, -1):
            candidate = pivots[start:start + 6]
            direction = _impulse(candidate)
            if direction:
                impulse, impulse_points = direction, candidate
                tail = pivots[start + 6:start + 9]
                if len(tail) == 3:
                    p5, a, b, c = candidate[-1]["price"], *(x["price"] for x in tail)
                    kinds = [x["kind"] for x in tail]
                    if direction == "صعودی" and kinds == ["LOW", "HIGH", "LOW"] and a < p5 and a < b < p5 and c < a:
                        correction = tail
                    elif direction == "نزولی" and kinds == ["HIGH", "LOW", "HIGH"] and a > p5 and a > b > p5 and c > a:
                        correction = tail
                break
    if impulse:
        phase = "ساختار پنج‌موجی محتمل و منطبق با قواعد پایه"
        labels = ["مبدأ", "۱", "۲", "۳", "۴", "۵"]
    elif len(pivots) >= 3:
        phase = "پیوت‌های تأییدشده؛ شمارش موجی مبهم است"
        labels = ["پیوت"] * len(pivots)
    else:
        phase = "داده کافی برای شمارش موجی وجود ندارد"
        labels = []
    fib = []
    if len(impulse_points) == 6:
        start_price, end_price = impulse_points[0]["price"], impulse_points[-1]["price"]
    elif len(pivots) >= 2:
        start_price, end_price = pivots[-2]["price"], pivots[-1]["price"]
    else:
        start_price = end_price = None
    if start_price is not None and end_price is not None and start_price != end_price:
        distance = end_price - start_price
        for ratio in FIBONACCI:
            level = end_price - distance * ratio
            fib.append({"ratio": ratio, "price": float(level)})
    return {"pivots": pivots, "impulse": impulse, "impulse_points": impulse_points,
            "labels": labels, "correction": correction, "phase": phase, "fib": fib}


def build_figure(frame: pd.DataFrame, symbol: str, timeframe: str, analysis: dict) -> go.Figure:
    fig = go.Figure(data=[go.Candlestick(
        x=frame.index, open=frame["open"], high=frame["high"], low=frame["low"], close=frame["close"],
        name=symbol, increasing_line_color="#15803d", decreasing_line_color="#b91c1c",
    )])
    points = analysis.get("impulse_points") or analysis.get("pivots", [])[-6:]
    labels = analysis.get("labels", [])
    for i, point in enumerate(points):
        label = labels[i] if i < len(labels) else "پیوت"
        fig.add_annotation(x=point["timestamp"], y=point["price"], text=label, showarrow=True,
                           arrowhead=2, ax=0, ay=-28 if point["kind"] == "LOW" else 28,
                           font={"color": "#0f172a", "size": 11},
                           bgcolor="#fef3c7", bordercolor="#d97706")
    for item in analysis.get("correction") or []:
        label = "ABC"[analysis["correction"].index(item)]
        fig.add_annotation(x=item["timestamp"], y=item["price"], text=label, showarrow=True,
                           arrowhead=2, ax=0, ay=30 if item["kind"] == "LOW" else -30,
                           font={"color": "#7c2d12", "size": 11}, bgcolor="#ffedd5", bordercolor="#ea580c")
    for item in analysis.get("fib", []):
        fig.add_hline(y=item["price"], line_dash="dot", line_color="#64748b", opacity=0.65,
                      annotation_text=f"Fib {item['ratio']:.3f} · {item['price']:.6g}",
                      annotation_position="top left")
    fig.update_layout(
        title=f"{symbol} · {timeframe} · نمودار کندلی و ساختار موج",
        xaxis_title="زمان UTC", yaxis_title="قیمت USDT",
        template="plotly_white", paper_bgcolor="#ffffff", plot_bgcolor="#ffffff",\n        font={"color": "#0f172a"}, height=620, hovermode="x unified",
        margin={"l": 25, "r": 25, "t": 65, "b": 35},
        xaxis_rangeslider_visible=False, legend={"orientation": "h"},
    )
    return fig


def build_report(symbol: str, timeframe: str, frame: pd.DataFrame, analysis: dict) -> str:
    latest = float(frame["close"].iloc[-1])
    direction = analysis.get("impulse") or "تأیید نشده"
    correction = analysis.get("correction")
    fib_text = "، ".join(f"{x['ratio']:.3f}: {x['price']:.6g}" for x in analysis.get("fib", [])) or "ناموجود"
    correction_text = "A-B-C به‌صورت ساختار اصلاحی محتمل شناسایی شد." if correction else "ساختار A-B-C تأیید نشد."
    return (
        f"### گزارش موج الیوت · {symbol} · {timeframe}\n"
        f"- آخرین قیمت بسته‌شدن کندل تأییدشده: **{latest:.8g} USDT**\n"
        f"- ارزیابی ساختار: **{analysis['phase']}**\n"
        f"- جهت ساختار پنج‌موجی: **{direction}**\n"
        f"- اصلاح: **{correction_text}**\n"
        f"- سطوح فیبوناچی بازگشتی: {fib_text}\n"
        f"- پیوت‌های تأییدشده: **{len(analysis.get('pivots', []))}**\n\n"
        "این برچسب‌ها تحلیل ساختاری و سناریویی‌اند، نه احتمال آماری یا سیگنال خرید/فروش. "
        "پیوت فقط پس از وقوع برگشت لازم تأیید می‌شود و ممکن است شمارش موجی مبهم بماند."
    )


def load_chart(symbol: str, timeframe: str, custom: str = "", *, session: Any = requests):
    normalized = normalize_symbol(symbol, custom)
    frame = fetch_candles(normalized, timeframe, session=session)
    analysis = analyze_waves(frame, timeframe)
    return build_figure(frame, normalized, timeframe, analysis), build_report(normalized, timeframe, frame, analysis)


def render_elliott_tab():
    import gradio as gr
    with gr.Tab("📈 کندل‌ها و امواج الیوت"):
        gr.Markdown("### نمودار کندلی تعاملی و تحلیل ساختاری موج‌ها · منبع داده عمومی Binance · فقط‌خواندنی")
        with gr.Row():
            symbol = gr.Dropdown(choices=list(SYMBOLS), value="BTC-USDT", label="بازار")
            timeframe = gr.Dropdown(choices=list(TIMEFRAMES), value="1H", label="تایم‌فریم")
            custom = gr.Textbox(label="نماد دلخواه (اختیاری)", placeholder="مثلاً ADA-USDT")
            refresh = gr.Button("دریافت نمودار و تحلیل", variant="primary")
        chart = gr.Plot(label="نمودار کندلی")
        report = gr.Markdown("برای دریافت آخرین کندل‌های بسته‌شده، دکمه تحلیل را بزنید.")
        refresh.click(load_chart, inputs=[symbol, timeframe, custom], outputs=[chart, report])
