import os
import tempfile
import unittest

from paper_mirror_engine import PaperMirrorEngine, STOP_LOSS_PCT, TAKE_PROFIT_PCT


class FakeResponse:
    def __init__(self, price):
        self.price = price
    def raise_for_status(self):
        pass
    def json(self):
        return {"pairs": [{"chainId": "solana", "baseToken": {"address": "TOKEN"},
                           "quoteToken": {"address": "USDC"}, "priceUsd": str(self.price),
                           "liquidity": {"usd": 100000}}]}


class FakeSession:
    def __init__(self, prices):
        self.prices = list(prices)
    def get(self, *args, **kwargs):
        return FakeResponse(self.prices.pop(0))


class FakeCopyTop:
    def sync(self):
        return {"leaders_seen": 1, "events_added": 0}


class PaperMirrorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "paper.sqlite3")
        self.engine = PaperMirrorEngine(self.path, copytop=FakeCopyTop(), session=FakeSession([100, 100]))
        with self.engine.db() as c:
            c.execute("""CREATE TABLE copytop_events(
                event_key TEXT PRIMARY KEY, handle TEXT, name TEXT, event_at TEXT, side TEXT,
                chain TEXT, token TEXT, symbol TEXT, usd REAL, payload_json TEXT, collected_at TEXT)""")

    def tearDown(self):
        self.tmp.cleanup()

    def event(self, key, side="buy", usd=1000):
        with self.engine.db() as c:
            c.execute("INSERT INTO copytop_events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (key, "trader", "Trader", "2026-12-02T00:00:00Z", side, "solana",
                       "TOKEN", "TOK", usd, "{}", "2026-12-02T00:00:00Z"))

    def test_open_uses_quarter_copy_and_50_usd_cap(self):
        self.event("buy1", usd=1000)
        self.assertEqual(self.engine._process_events(), 1)
        row = self.engine.summary()["open"][0]
        self.assertEqual(row["notional_usd"], 50)
        self.assertEqual(row["entry_price"], 100)
        pending = self.engine.pending_notion_events()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["payload"]["event_type"], "OPEN")
        self.assertEqual(pending[0]["payload"]["entry_price"], 100)
        self.assertEqual(pending[0]["payload"]["total_equity_usd"], 1000)

    def test_take_profit_plus_45_percent_closes(self):
        self.engine.session = FakeSession([100, 145])
        self.event("buy1")
        self.engine._process_events()
        result = self.engine._monitor_positions()
        self.assertEqual(result["closed"], 1)
        row = self.engine.summary()["closed"][0]
        self.assertEqual(row["exit_reason"], "TAKE_PROFIT")
        self.assertAlmostEqual(row["return_pct"], TAKE_PROFIT_PCT)

    def test_stop_loss_minus_15_percent_closes_and_pnl(self):
        self.engine.session = FakeSession([100, 85])
        self.event("buy1")
        self.engine._process_events()
        result = self.engine._monitor_positions()
        self.assertEqual(result["closed"], 1)
        row = self.engine.summary()["closed"][0]
        self.assertEqual(row["exit_reason"], "STOP_LOSS")
        self.assertAlmostEqual(row["return_pct"], STOP_LOSS_PCT)
        self.assertAlmostEqual(row["pnl_usd"], -7.5)

    def test_two_consecutive_losses_fire_trader(self):
        self.engine.session = FakeSession([100, 85, 100, 85])
        self.event("buy1")
        self.engine._process_events()
        self.engine._monitor_positions()
        self.event("buy2")
        self.engine._process_events()
        self.engine._monitor_positions()
        with self.engine.db() as c:
            trader = c.execute("SELECT status,loss_streak FROM paper_traders WHERE wallet='trader'").fetchone()
        self.assertEqual(trader["status"], "FIRED")
        self.assertEqual(trader["loss_streak"], 2)
        pending = self.engine.pending_notion_events(limit=20)
        event_types = [item["payload"]["event_type"] for item in pending]
        self.assertEqual(event_types.count("OPEN"), 2)
        self.assertEqual(event_types.count("CLOSED"), 2)
        self.assertEqual(event_types.count("FIRE_AT_2_LOSSES"), 1)
        fired = next(item["payload"] for item in pending if item["payload"]["event_type"] == "FIRE_AT_2_LOSSES")
        self.assertEqual(fired["loss_streak"], 2)

    def test_trader_sell_signal_closes_open_position(self):
        self.engine.session = FakeSession([100, 100])
        self.event("buy1")
        self.engine._process_events()
        self.event("sell1", side="sell")
        self.engine._process_events()
        self.assertEqual(self.engine.summary()["open"], [])
        self.assertEqual(self.engine.summary()["closed"][0]["exit_reason"], "TRADER_SELL")


if __name__ == "__main__":
    unittest.main()
