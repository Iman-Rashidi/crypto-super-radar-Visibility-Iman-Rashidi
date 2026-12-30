"""Paper-radar tests: synthetic data only, no network, no keys, no real orders."""
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crypto_super_radar.paper_radar import (
    Candle, PaperAccount, RiskConfig, assess_risk, atr, backtest, ema,
    generate_signal, macd, position_size, rsi, scan_radar, sma,
)


def trend(n=90, start=100.0, step=0.6, volume=1000.0):
    candles, price = [], start
    for i in range(n):
        price += step + math.sin(i / 5) * 0.15
        candles.append(Candle(i, price - 0.2, price + 0.5, price - 0.5, price, volume + i * 5))
    return candles


def flat(n=60):
    return [Candle(i, 100, 100.4, 99.6, 100 + math.sin(i) * 0.1, 500) for i in range(n)]


def test_indicators():
    values = [float(i) for i in range(1, 61)]
    assert sma(values, 10) == sum(values[-10:]) / 10
    assert ema(values, 12) is not None and ema(values, 12) < values[-1]
    assert rsi(values) == 100.0
    assert macd(values)["histogram"] is not None
    assert atr(trend()) > 0
    assert sma(values, 999) is None


def test_candle_validation():
    for bad in [dict(ts=0, open=-1, high=1, low=1, close=1),
                dict(ts=0, open=10, high=9, low=8, close=10),
                dict(ts=0, open=10, high=11, low=9, close=float("nan"))]:
        try:
            Candle(**bad)
            raise AssertionError("invalid candle accepted")
        except ValueError:
            pass


def test_signal_long_with_stop_and_target():
    signal = generate_signal("BTCUSDT", trend())
    assert signal.action == "LONG"
    assert signal.stop_loss < signal.entry < signal.take_profit
    assert signal.reward_risk >= 1.2
    assert signal.paper_only and not signal.orders_submitted
    assert signal.reasons


def test_signal_hold_on_flat_and_short_data():
    assert generate_signal("X", flat()).action == "HOLD"
    assert generate_signal("X", trend(10)).action == "HOLD"


def test_risk_extreme_blocks_trade():
    wild = [Candle(i, 100, 130, 70, 100 + (20 if i % 2 else -20), 10) for i in range(40)]
    risk = assess_risk(wild)
    assert risk["level"] in {"HIGH", "EXTREME"}
    assert generate_signal("WILD", wild).action == "HOLD"


def test_position_size_respects_risk_and_cap():
    cfg = RiskConfig(max_risk_per_trade_pct=1.0, max_position_pct=25.0)
    qty = position_size(10_000, entry=100, stop=95, config=cfg)
    assert qty * 5 <= 100 + 1e-9          # stop-out loses at most 1% of equity
    assert qty * 100 <= 2_500 + 1e-9      # notional cap 25%
    assert position_size(10_000, 100, 100, cfg) == 0.0


def test_paper_account_stop_loss_and_fees():
    account = PaperAccount(starting_cash=10_000)
    signal = generate_signal("BTCUSDT", trend())
    trade = account.open_from_signal(signal)
    assert trade is not None and account.cash < 10_000
    crash = Candle(999, trade.entry, trade.entry, signal.stop_loss - 1, signal.stop_loss - 1, 100)
    closed = account.mark({"BTCUSDT": crash})
    assert closed and closed[0].exit_reason == "stop_loss"
    assert closed[0].pnl < 0 and closed[0].fees > 0
    # loss is bounded near the 1% risk budget (plus fees/slippage)
    assert account.equity() > 9_850


def test_kill_switch_daily_loss_cap():
    cfg = RiskConfig(daily_loss_cap_pct=3.0)
    account = PaperAccount(starting_cash=10_000, config=cfg)
    account.cash = 9_600
    assert account.kill_switch() == "daily_loss_cap_reached"
    signal = generate_signal("BTCUSDT", trend())
    assert account.open_from_signal(signal) is None


def test_radar_ranks_strongest_first():
    ranked = scan_radar({"FLAT": flat(), "UP": trend(), "DOWN": trend(step=-0.6)})
    assert ranked[0].action in {"LONG", "SHORT"}
    assert ranked[-1].symbol == "FLAT" or ranked[-1].action == "HOLD"


def test_backtest_no_lookahead_and_metrics():
    candles = trend(160)
    result = backtest("BTCUSDT", candles)
    assert result["paper_only"] and not result["orders_submitted"]
    assert result["trades"] >= 1
    assert result["max_drawdown_pct"] is not None
    assert result["total_fees"] > 0
    # first possible entry is the open after the warmup signal candle
    assert result["closed_trades"][0]["entry"] >= candles[41].open * 0.99


def test_backtest_short_data_is_safe():
    result = backtest("X", flat(10))
    assert result["trades"] == 0 and result["final_equity"] == 10_000.0
