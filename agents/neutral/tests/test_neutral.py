"""
Test offline: calcolo del funding, parsing della decisione, paper book,
limiti dell'esecutore e uscite di rischio. Nessuna chiamata di rete.

    python -m unittest discover -s tests
"""

import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import db_utils  # noqa: E402
import funding  # noqa: E402
from neutral_agent import _clean_and_parse_json  # noqa: E402
from neutral_manager import NeutralManager  # noqa: E402
from paper import PaperBook  # noqa: E402


def funding_row(symbol="ETH-USDC-LINK", mark=3000.0, fair=3001.0, long_=100.0, short=80.0, spot=None):
    return {"symbol": symbol, "markPrice": str(mark), "fairPrice": str(fair),
            "spotPrice": str(spot or mark), "totalLong": str(long_), "totalShort": str(short)}


def market(**over):
    m = funding.parse_markets([funding_row(**over)])["ETH"]
    return funding.attach_history(
        {"ETH": m}, {"ETH": [m["short_apr"]] * config.FUNDING_MIN_OBSERVATIONS})["ETH"]


class TmpState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = (config.SQLITE_DB_PATH, config.PAPER_STATE_PATH, config.POSITIONS_PATH,
                       config.PAPER_TRADING)
        config.SQLITE_DB_PATH = os.path.join(self.tmp, "t.db")
        config.PAPER_STATE_PATH = os.path.join(self.tmp, "paper.json")
        config.POSITIONS_PATH = os.path.join(self.tmp, "positions.json")

    def tearDown(self):
        (config.SQLITE_DB_PATH, config.PAPER_STATE_PATH, config.POSITIONS_PATH,
         config.PAPER_TRADING) = self._saved


class FundingMathTest(unittest.TestCase):
    def test_longs_pay_shorts_scaled_by_open_interest(self):
        # premio 0.1% al giorno, long 2x gli short: lo short incassa 0.2%
        rate = funding.short_daily_rate(1000, 1001, total_long=200, total_short=100)
        self.assertAlmostEqual(rate, 0.002, places=9)
        self.assertAlmostEqual(funding.to_apr(rate), 73.0, places=6)

    def test_shorts_pay_when_fair_below_mark(self):
        rate = funding.short_daily_rate(1000, 999, total_long=200, total_short=100)
        self.assertAlmostEqual(rate, -0.001, places=9)

    def test_our_short_dilutes_income(self):
        before = funding.short_daily_rate(1000, 1001, 200, 100)
        after = funding.short_daily_rate(1000, 1001, 200, 100, extra_short=100)
        self.assertAlmostEqual(after, before / 2, places=9)

    def test_parse_keeps_only_configured_usdc_perps(self):
        rows = [funding_row(), funding_row(symbol="BTC-USDC-LINK", mark=60000, fair=60030),
                funding_row(symbol="DOGE-USDC-LINK"), funding_row(symbol="ETH-USDB-PYTH")]
        markets = funding.parse_markets(rows)
        self.assertEqual(set(markets), {"ETH", "BTC"})
        self.assertEqual(markets["ETH"]["symbol"], "ETH-USDC-LINK")

    def test_history_average_and_minimum(self):
        m = funding.parse_markets([funding_row()])
        out = funding.attach_history(m, {"ETH": [10.0, 20.0]})["ETH"]
        self.assertEqual(out["observations"], 3)
        self.assertAlmostEqual(out["avg_apr"], (10 + 20 + out["short_apr"]) / 3)
        self.assertTrue(out["enough_history"])

    def test_entry_apr_accounts_for_dilution(self):
        m = market()
        small = funding.entry_apr(m, 100)
        large = funding.entry_apr(m, 3000 * 80)   # quanto tutti gli short esistenti
        self.assertLess(large, small)
        self.assertAlmostEqual(large, m["avg_apr"] / 2, places=6)

    def test_breakeven(self):
        self.assertIsNone(funding.breakeven_days(1000, 0))
        days = funding.breakeven_days(1000, 36.5)   # 1$/giorno
        self.assertAlmostEqual(days, funding.round_trip_cost(1000), places=6)


class AgentParsingTest(unittest.TestCase):
    def test_normalizes_asset_and_operation(self):
        d = _clean_and_parse_json('{"operation": "OPEN", "asset": "weth", "target_portion_of_portfolio": 2}')
        self.assertEqual((d["operation"], d["asset"], d["target_portion_of_portfolio"]), ("open", "ETH", 1.0))

    def test_unknown_operation_becomes_hold(self):
        d = _clean_and_parse_json('```json\n{"operation": "long", "symbol": "BTC-USDC-LINK"}\n```')
        self.assertEqual((d["operation"], d["asset"]), ("hold", "BTC"))


class PaperBookTest(TmpState):
    def test_open_is_price_neutral(self):
        book = PaperBook(start_usdc=1000)
        m = market(mark=3000, fair=3000.0001)
        book.open("ETH", m, 600, 2.0, 20.0)
        pos = book.positions["ETH"]
        self.assertAlmostEqual(pos["spot_qty"], pos["perp_size"])
        v0 = book.position_value(pos, 3000, 3000)
        for price in (2000, 4500):
            self.assertAlmostEqual(book.position_value(pos, price, price), v0, places=6)

    def test_funding_accrues_on_the_short(self):
        book = PaperBook(start_usdc=1000)
        m = market(mark=1000, fair=1001, long_=200, short=100)   # 0.2% al giorno
        book.open("ETH", m, 600, 2.0, 73.0)
        pos = book.positions["ETH"]
        margin0 = pos["margin_usd"]
        earned = book.accrue({"ETH": m}, now=pos["last_accrual"] + 86_400)
        notional = pos["perp_size"] * 1000
        self.assertAlmostEqual(earned, notional * 0.002, places=6)
        self.assertAlmostEqual(book.positions["ETH"]["margin_usd"], margin0 + earned, places=6)

    def test_close_returns_capital_minus_costs(self):
        book = PaperBook(start_usdc=1000)
        m = market(mark=3000, fair=3000.0001)
        book.open("ETH", m, 600, 2.0, 20.0)
        res = book.close("ETH", m)
        self.assertLess(res["pnl_usd"], 0)            # solo costi, nessun funding
        self.assertGreater(res["pnl_usd"], -5)
        self.assertNotIn("ETH", book.positions)


class ManagerLimitsTest(TmpState):
    def setUp(self):
        super().setUp()
        config.PAPER_TRADING = True
        self.mgr = NeutralManager()

    def status(self):
        return self.mgr.get_account_status({})

    def decision(self, portion=0.5, asset="ETH"):
        return {"operation": "open", "asset": asset, "target_portion_of_portfolio": portion}

    def test_good_market_opens_in_paper(self):
        m = market(mark=1000, fair=1001, long_=2000, short=1000)
        res = self.mgr.execute_signal(self.decision(), self.status(), {"ETH": m})
        self.assertEqual(res["status"], "paper", res)
        self.assertAlmostEqual(res["amount_usd"], 500)

    def test_rejections_keep_reason(self):
        good = market(mark=1000, fair=1001, long_=2000, short=1000)
        thin = dict(good, enough_history=False, observations=1)
        cheap = market(mark=1000, fair=1000.001, long_=100, short=100)
        paying = dict(good, short_apr=-5.0)
        cases = {
            "non gestito": (self.decision(asset="DOGE"), {"ETH": good}),
            "insufficiente": (self.decision(), {"ETH": thin}),
            "sotto il minimo di": (self.decision(), {"ETH": cheap}),
            "stanno pagando": (self.decision(), {"ETH": paying}),
            "capitale": (self.decision(portion=0.01), {"ETH": good}),
        }
        for needle, (dec, markets) in cases.items():
            res = self.mgr.execute_signal(dec, self.status(), markets)
            self.assertEqual(res["status"], "rejected", needle)
            self.assertIn(needle, res["reason"], f"{needle}: {res['reason']}")

    def test_no_second_pair_on_same_asset(self):
        m = market(mark=1000, fair=1001, long_=2000, short=1000)
        self.mgr.execute_signal(self.decision(0.3), self.status(), {"ETH": m})
        res = self.mgr.execute_signal(self.decision(0.3), self.mgr.get_account_status({"ETH": m}), {"ETH": m})
        self.assertIn("gia' aperta", res["reason"])

    def test_risk_exits(self):
        m = market(mark=1000, fair=1001, long_=2000, short=1000)
        self.mgr.execute_signal(self.decision(), self.status(), {"ETH": m})
        # prezzo +60%: lo short perde margine, la leva effettiva esplode
        up = dict(m, mark_price=1600.0, spot_price=1600.0)
        exits = self.mgr.risk_exits(self.mgr.get_account_status({"ETH": up}))
        self.assertTrue(exits and "leva effettiva" in exits[0]["trigger"], exits)
        # funding crollato
        panic = dict(m, short_apr=-50.0, avg_apr=-50.0)
        exits = self.mgr.risk_exits(self.mgr.get_account_status({"ETH": panic}))
        self.assertTrue(exits and "panico" in exits[0]["trigger"], exits)
        # nessun problema: nessuna uscita
        self.assertEqual(self.mgr.risk_exits(self.mgr.get_account_status({"ETH": m})), [])

    def test_close_decision(self):
        m = market(mark=1000, fair=1001, long_=2000, short=1000)
        self.mgr.execute_signal(self.decision(), self.status(), {"ETH": m})
        res = self.mgr.execute_signal({"operation": "close", "asset": "ETH"},
                                      self.mgr.get_account_status({"ETH": m}), {"ETH": m})
        self.assertEqual(res["status"], "paper")
        res = self.mgr.execute_signal({"operation": "close", "asset": "ETH"}, self.status(), {"ETH": m})
        self.assertEqual(res["status"], "rejected")


class FundingHistoryTest(TmpState):
    def test_history_roundtrip(self):
        m = funding.parse_markets([funding_row()])
        db_utils.log_funding(m)
        db_utils.log_funding(m)
        hist = db_utils.funding_history(24)
        self.assertEqual(len(hist["ETH"]), 2)
        data = db_utils.fetch_dashboard_data()
        self.assertEqual(data["funding_latest"][0]["asset"], "ETH")


class NoVenueTest(TmpState):
    def test_live_never_opens(self):
        config.PAPER_TRADING = False
        m = market(mark=1000, fair=1001, long_=2000, short=1000)
        reason, _ = NeutralManager().check_open({"operation": "open", "asset": "ETH"}, {"positions": []}, {"ETH": m})
        self.assertEqual(reason, config.NO_VENUE_MSG)

    def test_live_status_and_release_without_venue(self):
        config.PAPER_TRADING = False
        client = mock.MagicMock(address="0x1")
        client.eth_balance.return_value = 0.01
        client.balance_of_float.return_value = 23.0
        mgr = NeutralManager(client)
        self.assertEqual(mgr.get_account_status(mgr.load_markets())["total_value_usd"], 23.0)
        self.assertEqual(mgr.release_funds()["wallet_usdc"], 23.0)

    def test_cycle_holds_without_calling_the_ai(self):
        import main
        config.PAPER_TRADING = True
        with mock.patch.object(main, "decide_action") as ai, \
             mock.patch("telegram_bot.send_telegram_message"):
            self.assertIsNotNone(main.run_cycle())
            ai.assert_not_called()
        op = db_utils.fetch_dashboard_data()["operations"][0]
        self.assertEqual((op["operation"], op["llm_reason"]), ("hold", config.NO_VENUE_MSG))

    def test_dashboard_hides_stale_funding(self):
        db_utils.log_funding(funding.parse_markets([funding_row()]))
        with db_utils.get_connection() as conn:
            conn.execute("UPDATE funding_observations SET created_at = '2026-12-01T00:00:00+00:00'")
        self.assertEqual(db_utils.fetch_dashboard_data()["funding_latest"], [])

    def test_release_funds(self):
        mgr = NeutralManager()
        res = mgr.release_funds()
        self.assertEqual(res.get("status"), "success")
        self.assertIn("wallet_usdc", res)

    def test_dashboard_scales_paper_data_to_coordinator_allocation(self):
        import tempfile
        import shutil
        import json
        from unittest.mock import patch
        import dashboard

        temp_dir = tempfile.mkdtemp()
        ledger = os.path.join(temp_dir, "paper_treasury.json")
        try:
            with open(ledger, "w", encoding="utf-8") as fh:
                json.dump({"virtual_allocations": {"neutral": 1500.0}}, fh)
            data = {
                "snapshot_at": "2026-11-29 10:00:00",
                "status": {
                    "mode": "paper",
                    "total_value_usd": 10200.0,
                    "idle_usd": 5200.0,
                    "invested_usd": 5000.0,
                    "pnl_since_start_usd": 200.0,
                    "hedged_notional_usd": 3000.0,
                    "paper": {"initial_usdc": 10000.0, "funding_earned_usd": 250.0, "costs_usd": 50.0, "operations": 2},
                    "positions": [{"asset": "ETH", "spot_qty": 1.0, "perp_size": 1.0, "value_usd": 5000.0, "pnl_usd": 200.0}],
                },
                "equity": [{"created_at": "2026-11-29 10:00:00", "total_value_usd": 10200.0, "hedged_notional_usd": 3000.0}],
            }
            with patch.dict(os.environ, {"COORDINATOR_PAPER_LEDGER": ledger}):
                scaled = dashboard._scale_neutral_data(data)
            self.assertEqual(scaled["status"]["total_value_usd"], 1530.0)
            self.assertEqual(scaled["status"]["paper"]["initial_usdc"], 1500.0)
            self.assertEqual(scaled["status"]["pnl_since_start_usd"], 30.0)
            self.assertEqual(scaled["equity"][0]["total_value_usd"], 1530.0)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
