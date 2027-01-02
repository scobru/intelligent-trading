"""
Unit tests per Intelligent Trading Agent - DCA & Portfolio Rebalancer.
Testa:
  - Parsing e normalizzazione pesi target
  - Logica moltiplicatore Fear & Greed
  - PortfolioTracker (calcolo pesi, drift, trigger di ribilanciamento)
  - PaperBook (simulazione swap, saldi, equity curve)
  - DcaManager (pianificazione ed esecuzione DCA & Rebalance in paper mode)
  - db_utils (salvataggio ed estrazione snapshot ed operazioni)
"""

import os
import sys
import shutil
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import db_utils
import sentiment
from dca_manager import DcaManager
from paper import PaperBook
from portfolio import PortfolioTracker


class TestConfigAndWeights(unittest.TestCase):
    def test_parse_target_weights(self):
        # Test default normalization
        res = config._parse_target_weights("ETH:0.50,BTC:0.30,USDC:0.20")
        self.assertIn("WETH", res)
        self.assertIn("CBBTC", res)
        self.assertIn("USDC", res)
        self.assertAlmostEqual(sum(res.values()), 1.0, places=3)
        self.assertEqual(res["WETH"], 0.50)
        self.assertEqual(res["CBBTC"], 0.30)
        self.assertEqual(res["USDC"], 0.20)

    def test_parse_target_weights_unnormalized(self):
        res = config._parse_target_weights("WETH:50,USDC:50")
        self.assertEqual(res["WETH"], 0.50)
        self.assertEqual(res["USDC"], 0.50)

    def test_parse_target_weights_invalid(self):
        res = config._parse_target_weights("INVALID_FORMAT")
        self.assertIn("WETH", res)
        self.assertEqual(res["WETH"], 0.25)


class TestSentiment(unittest.TestCase):
    def test_calculate_dca_multiplier(self):
        self.assertEqual(sentiment.calculate_dca_multiplier(10), config.MULTIPLIER_EXTREME_FEAR)
        self.assertEqual(sentiment.calculate_dca_multiplier(25), config.MULTIPLIER_EXTREME_FEAR)
        self.assertEqual(sentiment.calculate_dca_multiplier(35), config.MULTIPLIER_FEAR)
        self.assertEqual(sentiment.calculate_dca_multiplier(45), config.MULTIPLIER_FEAR)
        self.assertEqual(sentiment.calculate_dca_multiplier(50), config.MULTIPLIER_NEUTRAL)
        self.assertEqual(sentiment.calculate_dca_multiplier(60), config.MULTIPLIER_GREED)
        self.assertEqual(sentiment.calculate_dca_multiplier(75), config.MULTIPLIER_GREED)
        self.assertEqual(sentiment.calculate_dca_multiplier(85), config.MULTIPLIER_EXTREME_GREED)

    def test_get_fear_and_greed_structure(self):
        fg = sentiment.get_fear_and_greed(force=True)
        self.assertIn("value", fg)
        self.assertIn("classification", fg)
        self.assertIn("dca_multiplier", fg)
        self.assertGreaterEqual(fg["value"], 0)
        self.assertLessEqual(fg["value"], 100)


class TestPortfolioTracker(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.state_file = os.path.join(self.temp_dir, "test_portfolio.json")
        self.client_mock = MagicMock()
        self.uniswap_mock = MagicMock()
        self.tracker = PortfolioTracker(self.client_mock, self.uniswap_mock, state_path=self.state_file)
        self.p_weights = patch.dict("config.TARGET_WEIGHTS", {"WETH": 0.50, "CBBTC": 0.30, "USDC": 0.20}, clear=True)
        self.p_weights.start()

    def tearDown(self):
        self.p_weights.stop()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_evaluate_balanced(self):
        balances = {"WETH": 2.0, "CBBTC": 0.05, "USDC": 2000.0}
        prices = {"WETH": 2500.0, "CBBTC": 60000.0, "USDC": 1.0}

        eval_res = self.tracker.evaluate(balances, prices)
        self.assertEqual(eval_res["total_value_usd"], 10000.0)
        self.assertFalse(eval_res["needs_rebalance"])
        self.assertEqual(len(eval_res["overweight_symbols"]), 0)
        self.assertEqual(len(eval_res["underweight_symbols"]), 0)

    def test_evaluate_unbalanced(self):
        balances = {"WETH": 2.0, "CBBTC": 0.05, "USDC": 2000.0}
        prices = {"WETH": 5000.0, "CBBTC": 60000.0, "USDC": 1.0}

        eval_res = self.tracker.evaluate(balances, prices)
        self.assertTrue(eval_res["needs_rebalance"])
        self.assertIn("WETH", eval_res["overweight_symbols"])
        self.assertIn("CBBTC", eval_res["underweight_symbols"])
        self.assertIn("USDC", eval_res["underweight_symbols"])


class TestPaperBook(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.state_file = os.path.join(self.temp_dir, "test_paper.json")
        self.paper = PaperBook(path=self.state_file, start_usdc=1000.0, start_eth=0.1)
        self.prices = {
            "USDC": 1.0, "WETH": 2000.0, "CBBTC": 60000.0, "ETH": 2000.0,
            "LINK": 15.0, "UNI": 10.0, "AERO": 1.0,
        }

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_initial_state(self):
        self.assertEqual(self.paper.balances.get("USDC"), 1000.0)
        self.assertEqual(self.paper.balances.get("ETH"), 0.1)
        self.assertEqual(self.paper.balances.get("WETH"), 0.0)

    def test_execute_swap(self):
        swap_res = self.paper.execute_swap(
            token_in="USDC",
            token_out="WETH",
            amount_in=100.0,
            prices=self.prices,
            slippage_bps=50,
        )
        self.assertEqual(swap_res["status"], "success")
        self.assertAlmostEqual(self.paper.balances.get("USDC"), 900.0, places=2)
        self.assertGreater(self.paper.balances.get("WETH"), 0.049)
        self.assertEqual(len(self.paper.state["trades"]), 1)

    def test_insufficient_balance(self):
        self.paper.balances["USDC"] = 0.0
        swap_res = self.paper.execute_swap(
            token_in="USDC",
            token_out="WETH",
            amount_in=5000.0,
            prices=self.prices,
        )
        self.assertEqual(swap_res["status"], "rejected")


class TestDcaManager(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.state_file = os.path.join(self.temp_dir, "test_portfolio.json")
        self.paper_file = os.path.join(self.temp_dir, "test_paper.json")

        self.client_mock = MagicMock()
        self.client_mock.address = "0x1111111111111111111111111111111111111111"
        self.client_mock.balance_of_float.return_value = 0.0
        self.client_mock.eth_balance.return_value = 0.0

        self.p_port = patch("config.PORTFOLIO_PATH", self.state_file)
        self.p_paper = patch("config.PAPER_STATE_PATH", self.paper_file)
        self.p_pt = patch("config.PAPER_TRADING", True)
        self.p_port.start()
        self.p_paper.start()
        self.p_pt.start()

        self.manager = DcaManager(self.client_mock)
        self.manager._prices = {
            "USDC": 1.0, "WETH": 2500.0, "CBBTC": 60000.0, "ETH": 2500.0,
            "LINK": 15.0, "UNI": 10.0, "AERO": 1.0,
        }

    def tearDown(self):
        self.p_port.stop()
        self.p_paper.stop()
        self.p_pt.stop()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_plan_dca(self):
        status = self.manager.get_status()
        status["sentiment"] = {"value": 20, "dca_multiplier": 1.50, "classification": "Extreme Fear"}
        plan = self.manager.plan_dca(status)

        self.assertIsNotNone(plan)
        self.assertAlmostEqual(plan["total_usd"], 50.0 * 1.50, places=2)  # 75 USD
        self.assertGreater(len(plan["purchases"]), 0)

    def test_execute_dca_in_paper(self):
        status = self.manager.get_status()
        status["sentiment"] = {"value": 25, "dca_multiplier": 1.50, "classification": "Extreme Fear"}
        plan = self.manager.plan_dca(status)

        res = self.manager.execute_action(plan, status)
        self.assertEqual(res["status"], "success")
        self.assertGreater(len(res["purchases"]), 0)

        # Verifica saldi paper
        self.assertGreater(self.manager.paper.balances.get("WETH", 0.0), 0.0)
        self.assertLess(self.manager.paper.balances.get("USDC", 0.0), 1000.0)

    def test_plan_and_execute_rebalance(self):
        self.manager.paper.balances["WETH"] = 2.0
        self.manager.paper.balances["USDC"] = 100.0
        self.manager.paper.balances["CBBTC"] = 0.0

        status = self.manager.get_status()
        plan = self.manager.plan_rebalance(status)

        self.assertIsNotNone(plan)
        self.assertEqual(plan["operation"], "rebalance")
        self.assertEqual(plan["from_asset"], "WETH")

        res = self.manager.execute_action(plan, status)
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["operation"], "rebalance")


class TestDatabaseUtils(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_file = os.path.join(self.temp_dir, "test_dca.db")
        self.p_db = patch("config.SQLITE_DB_PATH", self.db_file)
        self.p_db.start()
        db_utils.init_db()

    def tearDown(self):
        self.p_db.stop()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_log_snapshot_and_get_recent(self):
        status = {
            "total_value_usd": 12500.0,
            "balances": {"WETH": 2.5, "USDC": 3000.0, "CBBTC": 0.05},
            "portfolio": {
                "assets": {
                    "WETH": {"current_weight": 0.50},
                    "USDC": {"current_weight": 0.24},
                    "CBBTC": {"current_weight": 0.26},
                }
            },
            "sentiment": {"value": 30, "classification": "Fear"},
        }
        db_utils.log_snapshot(status)
        recent = db_utils.get_recent_snapshots(limit=5)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["total_value_usd"], 12500.0)
        self.assertEqual(recent[0]["fng_value"], 30)

    def test_log_operation_and_get_recent(self):
        action = {
            "operation": "dca",
            "total_usd": 75.0,
            "reason": "DCA schedulato Fear 1.5x",
        }
        result = {
            "status": "success",
            "total_spent_usd": 75.0,
        }
        db_utils.log_operation(action, result)
        ops = db_utils.get_recent_operations(limit=5)
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["operation"], "dca")

    def test_release_funds_paper(self):
        client = MagicMock()
        client.balance_of_float.return_value = 0.0
        client.eth_balance.return_value = 0.0
        manager = DcaManager(client=client)
        manager._prices = {
            "USDC": 1.0, "WETH": 2500.0, "CBBTC": 60000.0, "ETH": 2500.0,
            "LINK": 15.0, "UNI": 10.0, "AERO": 1.0,
        }
        # In paper mode with initial balance
        res = manager.release_funds(target_usdc=50.0)
        self.assertIn(res.get("status"), ["success", "no_action"])
        self.assertIn("released_usd", res)


class TestTacticalWeights(unittest.TestCase):
    def test_quantitative_fallback_weights(self):
        import dca_agent
        # Test Extreme Fear
        res_fear = dca_agent.get_quantitative_fallback_weights(20)
        w_fear = res_fear["target_weights"]
        self.assertAlmostEqual(sum(w_fear.values()), 1.0, places=3)
        self.assertGreater(w_fear["CBBTC"], w_fear["AERO"])

        # Test Greed
        res_greed = dca_agent.get_quantitative_fallback_weights(70)
        w_greed = res_greed["target_weights"]
        self.assertAlmostEqual(sum(w_greed.values()), 1.0, places=3)
        self.assertGreater(w_greed["AERO"], w_fear["AERO"])

    def test_portfolio_tracker_custom_weights(self):
        temp_dir = tempfile.mkdtemp()
        state_file = os.path.join(temp_dir, "test_portfolio.json")
        try:
            tracker = PortfolioTracker(MagicMock(), MagicMock(), state_path=state_file)
            custom_weights = {"WETH": 0.30, "CBBTC": 0.30, "LINK": 0.20, "USDC": 0.20}
            updated = tracker.update_target_weights(custom_weights, rationale="Test AI rationale")
            self.assertEqual(tracker.get_target_weights(), updated)
            self.assertEqual(tracker.state.get("weights_rationale"), "Test AI rationale")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_portfolio_tracker_record_decision(self):
        temp_dir = tempfile.mkdtemp()
        state_file = os.path.join(temp_dir, "test_portfolio.json")
        try:
            tracker = PortfolioTracker(MagicMock(), MagicMock(), state_path=state_file)
            dec = {"operation": "hold", "reason": "Portafoglio bilanciato"}
            tracker.record_decision(dec)
            self.assertEqual(tracker.state.get("last_decision", {}).get("operation"), "hold")
            eval_data = tracker.evaluate({"USDC": 100.0}, {"USDC": 1.0})
            self.assertEqual(eval_data.get("last_decision", {}).get("reason"), "Portafoglio bilanciato")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_manager_recalibrate_weights(self):
        client = MagicMock()
        client.balance_of_float.return_value = 0.0
        client.eth_balance.return_value = 0.0
        manager = DcaManager(client=client)
        manager._prices = {
            "USDC": 1.0, "WETH": 2500.0, "CBBTC": 60000.0, "ETH": 2500.0,
            "LINK": 15.0, "UNI": 10.0, "AERO": 1.0,
        }
        res = manager.recalibrate_weights(force=True)
        self.assertEqual(res["status"], "success")
        self.assertIn("target_weights", res)
        self.assertAlmostEqual(sum(res["target_weights"].values()), 1.0, places=3)



class TestManualWeights(unittest.TestCase):
    PRICES = {"USDC": 1.0, "WETH": 2500.0, "CBBTC": 60000.0, "ETH": 2500.0, "LINK": 15.0, "UNI": 10.0, "AERO": 1.0}

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        for name in ("SQLITE_DB_PATH", "PORTFOLIO_PATH", "PAPER_STATE_PATH"):
            p = patch(f"config.{name}", os.path.join(self.temp_dir, name))
            p.start()
            self.addCleanup(p.stop)
        self.manager = DcaManager(client=MagicMock())

    def _evaluate(self):
        # $100: LINK is under both the 5% drift threshold and the $10 minimum
        return self.manager.tracker.evaluate({"USDC": 40.0, "WETH": 0.0212, "LINK": 0.4667}, self.PRICES)

    def test_validation(self):
        self.assertEqual(config.validate_weights({"WETH": 0.6, "USDC": 0.4, "LINK": 0}), {"WETH": 0.6, "USDC": 0.4})
        for bad in ({}, None, {"PEPE": 1}, {"WETH": 0.5}, {"WETH": 1.5, "USDC": -0.5}, {"WETH": float("nan")}):
            with self.assertRaises(ValueError):
                config.validate_weights(bad)

    def test_user_weights_win_over_the_ai_until_removed(self):
        ai = self.manager.tracker.update_target_weights({"WETH": 0.5, "USDC": 0.5}, "AI")
        db_utils.set_manual_weights({"WETH": 0.6, "USDC": 0.4})
        self.manager.tracker.record_dca(10)  # a cycle in progress rewrites the state file
        db_utils.reset_stats()
        self.assertEqual(PortfolioTracker(MagicMock(), MagicMock()).get_target_weights(), {"WETH": 0.6, "USDC": 0.4})
        self.manager.tracker.state["last_weight_recalibrate_time"] = 0
        status = self.manager._build_status({}, self.PRICES, self._evaluate(), "live")
        self.assertFalse(status["recalibrate_due"])
        db_utils.set_manual_weights(None)
        self.assertEqual(self.manager.tracker.get_target_weights(), ai)

    def test_recalibrating_from_the_dashboard_keeps_the_last_purchase(self):
        # self.manager is the dashboard, started before the cycle process bought
        cycle = PortfolioTracker(MagicMock(), MagicMock())
        cycle.record_dca(50)
        self.manager._prices = self.PRICES
        with patch("dca_agent._ask_json", return_value=None):
            self.manager.recalibrate_weights(force=True)
        self.assertGreater(PortfolioTracker(MagicMock(), MagicMock()).state["last_dca_time"], 0)
        # and a cycle already running does not undo the new weights
        cycle.record_decision({"operation": "hold"})
        state = PortfolioTracker(MagicMock(), MagicMock()).state
        self.assertGreater(state["last_dca_time"], 0)
        self.assertEqual((state["dca_count"], state["total_dca_spent_usd"]), (1, 50.0))
        self.assertIn("target_weights", state)

    def test_dropped_token_is_sold_even_when_small(self):
        db_utils.set_manual_weights({"WETH": 0.55, "USDC": 0.45})
        portfolio = self._evaluate()
        self.assertTrue(portfolio["needs_rebalance"])
        plan = self.manager.plan_rebalance({"portfolio": portfolio})
        self.assertEqual((plan["from_asset"], plan["to_asset"], plan["amount_usd"]), ("LINK", "USDC", 7.0))
        db_utils.set_manual_weights(None)
        self.manager.tracker.update_target_weights({"WETH": 0.55, "USDC": 0.45})
        self.assertIsNone(self.manager.plan_rebalance({"portfolio": self._evaluate()}))

    def test_ai_cannot_buy_a_dropped_token(self):
        db_utils.set_manual_weights({"WETH": 0.55, "USDC": 0.45})
        with patch.object(self.manager, "_execute_dca") as dca, patch.object(self.manager, "_execute_rebalance") as reb:
            self.manager.execute_action({"operation": "dca", "purchases": [
                {"asset": "LINK", "amount_usd": 10}, {"asset": "WETH", "amount_usd": 10}]}, {})
            self.assertEqual([p["asset"] for p in dca.call_args.args[0]["purchases"]], ["WETH"])
            res = self.manager.execute_action({"operation": "rebalance", "from_asset": "WETH", "to_asset": "LINK",
                                               "amount_usd": 10}, {})
            self.assertEqual(res["status"], "rejected")
            reb.assert_not_called()


class TestDumpBuys(unittest.TestCase):
    HIGH = {"USDC": 1.0, "WETH": 2500.0, "CBBTC": 60000.0, "ETH": 2500.0, "LINK": 15.0, "UNI": 10.0, "AERO": 1.0}

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        patches = [patch(f"config.{n}", os.path.join(self.temp_dir, n))
                   for n in ("SQLITE_DB_PATH", "PORTFOLIO_PATH", "PAPER_STATE_PATH")]
        patches.append(patch("config.PAPER_TRADING", True))
        patches.append(patch("sentiment.get_fear_and_greed",
                             return_value={"value": 80, "classification": "Extreme Greed", "dca_multiplier": 0.5}))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        db_utils.log_snapshot({"prices": self.HIGH})
        self.manager = DcaManager(MagicMock())

    def _status(self, **prices):
        self.manager._prices = {**self.HIGH, **prices}
        return self.manager.get_status()

    def test_buys_only_the_dumped_tokens_once_per_window(self):
        self.assertIsNone(self.manager.buy_dumps(self._status(WETH=2275.0)))  # -9%
        self.manager.tracker.record_dca(0)
        before = self.manager.tracker.state["last_dca_time"]

        res = self.manager.buy_dumps(self._status(WETH=2200.0, AERO=0.8))  # -12%, -20%
        self.assertEqual(res["status"], "success")
        # Greed does not shrink the buy; AERO's $5.88 share is raised to the $10 minimum
        self.assertEqual([(p["to"], p["value_usd"]) for p in res["purchases"]], [("AERO", 10.0), ("WETH", 14.71)])
        self.assertEqual(self.manager.tracker.state["last_dca_time"], before)
        self.assertEqual(db_utils.get_recent_operations()[0]["operation"], "dca")

        status = self._status(WETH=2200.0, AERO=0.8, LINK=12.5)
        self.assertEqual([p["asset"] for p in self.manager.plan_dump(status)["purchases"]], ["LINK"])
        self.manager.tracker.state["last_dump_buys"]["AERO"] -= 25 * 3600
        self.assertEqual([p["asset"] for p in self.manager.plan_dump(status)["purchases"]], ["AERO", "LINK"])

    def test_peak_outside_the_window_is_ignored(self):
        with db_utils._connect() as conn:
            conn.execute("UPDATE snapshots SET created_at = created_at - 25 * 3600")
        self.assertIsNone(self.manager.plan_dump(self._status(WETH=1000.0)))

    def test_deepest_drop_first_within_the_available_usdc(self):
        self.manager.paper.balances["USDC"] = 15.0
        plan = self.manager.plan_dump(self._status(WETH=2200.0, AERO=0.8))
        self.assertEqual(plan["purchases"], [{"asset": "AERO", "amount_usd": 10.0}])
        self.manager.paper.balances["USDC"] = 5.0
        self.assertIsNone(self.manager.plan_dump(self._status(AERO=0.8)))

    def test_disabled(self):
        for name, value in (("DCA_DUMP_THRESHOLD_PCT", 0.0), ("DCA_ENABLED", False)):
            with patch(f"config.{name}", value):
                self.assertIsNone(self.manager.plan_dump(self._status(WETH=1000.0)))

    def test_failed_swap_is_retried_but_an_unknown_outcome_is_not(self):
        from base_client import BaseChainError
        status = self._status(WETH=2000.0, AERO=0.7)
        with patch.object(self.manager, "_buy", side_effect=[BaseChainError("gas"), TimeoutError("receipt")]):
            res = self.manager.buy_dumps(status)
        self.assertEqual([p["status"] for p in res["purchases"]], ["error", "unknown"])
        self.assertEqual([p["asset"] for p in self.manager.plan_dump(status)["purchases"]], ["AERO"])

    def test_cycle_buys_the_dump_even_if_the_ai_holds(self):
        import main
        self.manager._prices = {**self.HIGH, "WETH": 2000.0}
        with patch("main.BaseClient"), patch("main.DcaManager", return_value=self.manager), \
                patch("config.AI_TACTICAL_WEIGHTS_ENABLED", False), \
                patch("main.decide_action", return_value={"operation": "hold", "reason": "AI"}):
            out = main.run_cycle()
        self.assertEqual(out["decision"]["operation"], "hold")
        self.assertGreater(out["status"]["balances"]["WETH"], 0)
        self.assertGreater(db_utils.fetch_latest_status()["balances"]["WETH"], 0)


class TestBaseClientResilience(unittest.TestCase):
    def test_balance_of_resilience(self):
        from base_client import BaseClient
        with patch.object(BaseClient, "__init__", return_value=None):
            client = BaseClient()
            client.address = "0x2F1698080aCF28C5B45Ff5dA6d935b23389d7bF4"
            client._decimals_cache = {}
            client._symbol_cache = {}
            mock_erc = MagicMock()
            mock_erc.functions.balanceOf.return_value.call.side_effect = Exception("BadFunctionCallOutput: 0 bytes")
            mock_erc.functions.decimals.return_value.call.side_effect = Exception("RPC timeout")
            client.erc20 = MagicMock(return_value=mock_erc)

            bal = client.balance_of("0x940181a94A35A4569E4529A3CDfB74e38FD98631")
            self.assertEqual(bal, 0)
            bal_fl = client.balance_of_float("0x940181a94A35A4569E4529A3CDfB74e38FD98631")
            self.assertEqual(bal_fl, 0.0)
            dec = client.decimals("0x940181a94A35A4569E4529A3CDfB74e38FD98631")
            self.assertEqual(dec, 18)

    def test_fallback_http_provider_rotation_on_429(self):
        from base_client import FallbackHTTPProvider
        import requests
        import time

        endpoints = ["https://primary.rpc.io", "https://fallback.rpc.io"]
        provider = FallbackHTTPProvider(endpoints)
        self.assertEqual(provider.endpoint_uri, "https://primary.rpc.io")

        err_response = MagicMock()
        err_response.status_code = 429
        http_429 = requests.exceptions.HTTPError("429 Client Error", response=err_response)

        call_count = 0
        def fake_super_make_request(method, request_data):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise http_429
            return b'{"jsonrpc":"2.0","result":"0x1","id":1}'

        with patch("web3.HTTPProvider._make_request", side_effect=fake_super_make_request):
            res = provider._make_request("eth_chainId", b"{}")
            self.assertEqual(res, b'{"jsonrpc":"2.0","result":"0x1","id":1}')
            self.assertEqual(provider.endpoint_uri, "https://fallback.rpc.io")
            self.assertGreater(provider._cooldowns.get("https://primary.rpc.io", 0), time.time())

    def test_db_snapshot_and_fetch_latest_status(self):
        import tempfile
        import shutil

        temp_dir = tempfile.mkdtemp()
        db_path = os.path.join(temp_dir, "test_dca.db")
        try:
            with patch("config.SQLITE_DB_PATH", db_path):
                db_utils.init_db()
                self.assertIsNone(db_utils.fetch_latest_status())

                sample_status = {
                    "mode": "live",
                    "total_value_usd": 1500.0,
                    "balances": {"USDC": 300.0, "WETH": 0.48},
                    "sentiment": {"value": 25, "classification": "Extreme Fear"},
                }
                db_utils.log_snapshot(sample_status)

                latest = db_utils.fetch_latest_status()
                self.assertIsNotNone(latest)
                self.assertEqual(latest["total_value_usd"], 1500.0)
                self.assertEqual(latest["balances"]["USDC"], 300.0)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_dashboard_broken_pipe_suppression(self):
        from dashboard import DashboardHandler, QuietThreadingHTTPServer

        handler = DashboardHandler.__new__(DashboardHandler)
        handler.wfile = MagicMock()
        handler.wfile.write.side_effect = BrokenPipeError(32, "Broken pipe")
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()

        # Non deve sollevare eccezioni
        handler._send_json(200, {"status": "ok"})

        # Verifica handle_error su server
        server = QuietThreadingHTTPServer.__new__(QuietThreadingHTTPServer)
        with patch("sys.exc_info", return_value=(BrokenPipeError, BrokenPipeError(32, "Broken pipe"), None)):
            with patch("socketserver.BaseServer.handle_error") as mock_super_handle:
                server.handle_error(MagicMock(), ("127.0.0.1", 12345))
                mock_super_handle.assert_not_called()

    def test_dashboard_api_status_wallet_object(self):
        from dashboard import DashboardHandler
        handler = DashboardHandler.__new__(DashboardHandler)
        handler.client = MagicMock()
        handler.client.address = "0x14D000000000000000000000000000000000FA28"
        handler.manager = MagicMock()
        handler.path = "/api/status"
        handler.headers = {"X-Run-Token": "secret"}
        sent_data = {}
        def fake_send_json(status, data):
            nonlocal sent_data
            sent_data = data
        handler._send_json = fake_send_json

        sample_status = {
            "mode": "live",
            "balances": {"ETH": 0.05, "USDC": 120.0},
            "prices": {"ETH": 2600.0, "USDC": 1.0},
            "gas_eth": {"amount": 0.05, "value_usd": 130.0},
        }
        with patch("dashboard.RUN_TOKEN", "secret"), \
             patch("db_utils.fetch_latest_status", return_value=sample_status), \
             patch("db_utils.is_bot_paused", return_value=False), \
             patch("db_utils.get_pause_info", return_value={}):
            handler.do_GET()

        self.assertIn("wallet", sent_data)
        self.assertEqual(sent_data["wallet"]["eth"], 0.05)
        self.assertEqual(sent_data["wallet"]["eth_usd"], 130.0)
        self.assertEqual(sent_data["wallet"]["extra"], [["USDC nel wallet", "$120.00"]])

    def test_missing_price_keeps_last_saved_one(self):
        uniswap = MagicMock()
        uniswap.price_in_quote.side_effect = lambda token, *a, **k: 1500.0 if token == config.WETH else None
        with patch("db_utils.fetch_latest_status", return_value={"prices": {"LINK": 12.0, "WETH": 1.0}}):
            prices = PortfolioTracker(MagicMock(), uniswap).get_prices()
        self.assertEqual(prices["LINK"], 12.0)
        self.assertEqual(prices["WETH"], 1500.0)

    def test_recent_snapshots_are_the_latest_in_time_order(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, patch("config.SQLITE_DB_PATH", os.path.join(tmp, "t.db")):
            for value in (1.0, 2.0, 3.0):
                db_utils.log_snapshot({"total_value_usd": value})
            self.assertEqual([s["total_value_usd"] for s in db_utils.get_recent_snapshots(2)], [2.0, 3.0])

    def test_paper_book_excludes_native_gas_eth_from_total_value(self):
        import tempfile
        import shutil
        from paper import PaperBook

        temp_dir = tempfile.mkdtemp()
        try:
            p = PaperBook(path=os.path.join(temp_dir, "paper.json"), start_usdc=10000.0, start_eth=0.05)
            prices = {"USDC": 1.0, "ETH": 2000.0, "WETH": 2000.0}
            self.assertEqual(p.total_value_usd(prices), 10000.0)
            self.assertEqual(p.summary(prices)["pnl_usd"], 0.0)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_scale_dca_status_aligns_with_coordinator_allocation(self):
        import tempfile
        import shutil
        import json
        from dashboard import _scale_dca_status

        temp_dir = tempfile.mkdtemp()
        ledger = os.path.join(temp_dir, "paper_treasury.json")
        try:
            with open(ledger, "w", encoding="utf-8") as fh:
                json.dump({"virtual_allocations": {"dca": 6000.0}}, fh)
            status = {
                "mode": "paper",
                "total_value_usd": 10030.82,
                "balances": {"USDC": 5000.0, "CBBTC": 0.1, "ETH": 0.05},
                "paper": {"initial_usdc": 10000.0, "current_value_usd": 10113.60, "pnl_usd": 113.60, "gas_spent_usd": 0.2},
                "portfolio": {
                    "total_value_usd": 10030.82,
                    "assets": {"USDC": {"amount": 5000.0, "value_usd": 5000.0, "diff_usd": -100.0}},
                },
            }
            with patch.dict(os.environ, {"COORDINATOR_PAPER_LEDGER": ledger}):
                scaled = _scale_dca_status(status)
            self.assertEqual(scaled["total_value_usd"], 6018.49)
            self.assertEqual(scaled["paper"]["initial_usdc"], 6000.0)
            self.assertEqual(scaled["paper"]["current_value_usd"], 6018.49)
            self.assertEqual(scaled["paper"]["pnl_usd"], 18.49)
            self.assertEqual(scaled["balances"]["ETH"], 0.05)
            self.assertEqual(scaled["balances"]["USDC"], 3000.0)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

