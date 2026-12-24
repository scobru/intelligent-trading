"""
Unit tests per Intelligent Trading Agent - Concentrated Liquidity LP (Base).
Testa:
  - Matematica Uniswap V3 (tick <-> sqrtPriceX96 <-> human price, quote liquidita', IL)
  - PositionTracker (valutazione in-range, out-of-range, PnL, trigger recenter)
  - PaperLpBook (simulazione mint, accrual fee orario, recenter, equity)
  - LpManager (pianificazione ed esecuzione delle operazioni)
  - db_utils (persistenza ed estrazione snapshot e log operazioni)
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
import uniswap_v3_lp as lp_math
from lp_manager import LpManager
from paper import PaperLpBook
from positions import PositionTracker


class TestUniswapV3Math(unittest.TestCase):
    def test_sqrt_price_tick_conversions(self):
        tick = -198000
        sqrt_p = lp_math.tick_to_sqrt_price_x96(tick)
        calc_tick = lp_math.sqrt_price_x96_to_tick(sqrt_p)
        self.assertAlmostEqual(tick, calc_tick, delta=1)

    def test_human_price_conversions(self):
        # WETH (18) e USDC (6) -> Prezzo 2500.0 USDC per WETH
        price = 2500.0
        sqrt_p = lp_math.human_price_to_sqrt_price_x96(price, 18, 6)
        calc_price = lp_math.sqrt_price_x96_to_human_price(sqrt_p, 18, 6)
        self.assertAlmostEqual(price, calc_price, places=2)

    def test_calculate_range_ticks(self):
        current_price = 2500.0
        range_w = 8.0  # +/- 4.0%
        fee = 500      # spacing 10
        tick_l, tick_u, p_lower, p_upper = lp_math.calculate_range_ticks(current_price, range_w, fee, 18, 6)

        self.assertLess(tick_l, tick_u)
        self.assertEqual(tick_l % 10, 0)
        self.assertEqual(tick_u % 10, 0)
        self.assertLess(p_lower, current_price)
        self.assertGreater(p_upper, current_price)
        self.assertAlmostEqual(p_lower, 2500.0 * 0.96, delta=15.0)
        self.assertAlmostEqual(p_upper, 2500.0 * 1.04, delta=15.0)

    def test_liquidity_amounts_allocation(self):
        current_p = 2500.0
        tick_l, tick_u, _, _ = lp_math.calculate_range_ticks(current_p, 8.0, 500, 18, 6)
        sqrt_curr = lp_math.human_price_to_sqrt_price_x96(current_p, 18, 6)
        sqrt_l = lp_math.tick_to_sqrt_price_x96(tick_l)
        sqrt_u = lp_math.tick_to_sqrt_price_x96(tick_u)

        # 1. Dentro il range: contiene sia token0 che token1
        liq = 10_000_000_000
        amt0, amt1 = lp_math.get_amounts_for_liquidity(sqrt_curr, sqrt_l, sqrt_u, liq)
        self.assertGreater(amt0, 0)
        self.assertGreater(amt1, 0)

        # 2. Sotto il range (prezzo crolla a 2000): 100% token0 (WETH)
        sqrt_low = lp_math.human_price_to_sqrt_price_x96(2000.0, 18, 6)
        amt0_low, amt1_low = lp_math.get_amounts_for_liquidity(sqrt_low, sqrt_l, sqrt_u, liq)
        self.assertGreater(amt0_low, 0)
        self.assertEqual(amt1_low, 0)

        # 3. Sopra il range (prezzo sale a 3000): 100% token1 (USDC)
        sqrt_high = lp_math.human_price_to_sqrt_price_x96(3000.0, 18, 6)
        amt0_high, amt1_high = lp_math.get_amounts_for_liquidity(sqrt_high, sqrt_l, sqrt_u, liq)
        self.assertEqual(amt0_high, 0)
        self.assertGreater(amt1_high, 0)

    def test_impermanent_loss(self):
        # Se prezzo invariato -> IL = 0
        il_0 = lp_math.calculate_impermanent_loss(2500.0, 2500.0, 2400.0, 2600.0)
        self.assertEqual(il_0, 0.0)

        # Se prezzo si muove verso il bordo -> IL negativo
        il_move = lp_math.calculate_impermanent_loss(2500.0, 2580.0, 2400.0, 2600.0)
        self.assertLess(il_move, 0.0)


class TestPositionTracker(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.state_file = os.path.join(self.temp_dir, "test_pos.json")
        self.tracker = PositionTracker(state_path=self.state_file)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_no_position_evaluation(self):
        eval_res = self.tracker.evaluate(current_price=2500.0, current_tick=-198000, prices={"WETH": 2500.0, "USDC": 1.0})
        self.assertFalse(eval_res["has_position"])
        self.assertTrue(eval_res["needs_recenter"])

    def test_in_range_evaluation(self):
        pos = {
            "token_id": 1234,
            "token0": "WETH",
            "token1": "USDC",
            "tick_lower": -200000,
            "tick_upper": -196000,
            "price_lower": 2400.0,
            "price_upper": 2600.0,
            "entry_price": 2500.0,
            "entry_time": time.time() - 3600,
            "entry_value_usd": 1000.0,
            "entry_amount0": 0.2,
            "entry_amount1": 500.0,
            "liquidity": 10_000_000_000,
        }
        self.tracker.set_active_position(pos)
        eval_res = self.tracker.evaluate(current_price=2500.0, current_tick=-198000, prices={"WETH": 2500.0, "USDC": 1.0})

        self.assertTrue(eval_res["has_position"])
        self.assertTrue(eval_res["is_strictly_in_range"])
        self.assertFalse(eval_res["needs_recenter"])
        self.assertAlmostEqual(eval_res["range_progress_pct"], 50.0, delta=2.0)

    def test_out_of_range_recenter_trigger(self):
        pos = {
            "token_id": 1234,
            "price_lower": 2400.0,
            "price_upper": 2600.0,
            "tick_lower": -200000,
            "tick_upper": -196000,
            "entry_price": 2500.0,
            "entry_time": time.time() - 10000,  # > MIN_HOLD_HOURS_BEFORE_RECENTER
            "liquidity": 10_000_000_000,
        }
        self.tracker.set_active_position(pos)
        # Prezzo supera il bordo superiore
        eval_res = self.tracker.evaluate(current_price=2650.0, current_tick=-195000, prices={"WETH": 2650.0, "USDC": 1.0})

        self.assertFalse(eval_res["is_strictly_in_range"])
        self.assertTrue(eval_res["needs_recenter"])


class TestPaperLpBook(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.state_file = os.path.join(self.temp_dir, "test_paper_lp.json")
        self.paper = PaperLpBook(path=self.state_file, start_usdc=1000.0, start_eth=0.5)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_initial_balances(self):
        self.assertEqual(self.paper.balances.get("USDC"), 1000.0)
        self.assertEqual(self.paper.balances.get("ETH"), 0.5)

    def test_mint_position(self):
        res = self.paper.mint_position(current_price=2500.0, range_width_pct=8.0)
        self.assertEqual(res["status"], "success")
        pos = self.paper.active_position
        self.assertIsNotNone(pos)
        self.assertLess(pos["price_lower"], 2500.0)
        self.assertGreater(pos["price_upper"], 2500.0)
        self.assertGreater(pos["liquidity"], 0)

    def test_accrue_and_collect_fees(self):
        self.paper.mint_position(current_price=2500.0, range_width_pct=8.0)
        # Simula 24 ore trascorse
        self.paper.state["last_fee_update_time"] = time.time() - (24 * 3600)
        self.paper.update_accrued_fees(current_price=2500.0)

        uncoll = self.paper.active_position.get("uncollected_fees_usd", 0.0)
        self.assertGreater(uncoll, 0.0)

        # Assicura fee sopra la soglia minima di raccolta ($5.0)
        self.paper.active_position["uncollected_fees_usd"] = 15.0

        # Raccogli fee
        col_res = self.paper.collect_fees_only(current_price=2500.0)
        self.assertEqual(col_res["status"], "success")
        self.assertEqual(self.paper.active_position["uncollected_fees_usd"], 0.0)

    def test_close_and_recenter(self):
        self.paper.mint_position(current_price=2500.0, range_width_pct=8.0)
        # Prezzo si sposta a 2700
        rec_res = self.paper.close_and_recenter(current_price=2700.0, new_range_width_pct=8.0)
        self.assertEqual(rec_res["status"], "success")
        new_pos = self.paper.active_position
        self.assertAlmostEqual(new_pos["entry_price"], 2700.0, places=1)
        self.assertEqual(len(self.paper.state["history"]), 1)


class TestLpManager(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.pos_file = os.path.join(self.temp_dir, "test_pos.json")
        self.paper_file = os.path.join(self.temp_dir, "test_paper_lp.json")

        self.client_mock = MagicMock()
        self.client_mock.address = "0x1111111111111111111111111111111111111111"

        self.p_pos = patch("config.POSITION_STATE_PATH", self.pos_file)
        self.p_paper = patch("config.PAPER_STATE_PATH", self.paper_file)
        self.p_pt = patch("config.PAPER_TRADING", True)
        self.p_pos.start()
        self.p_paper.start()
        self.p_pt.start()

        self.manager = LpManager(self.client_mock)
        # Mock price to avoid external network dependencies during tests
        self.manager._cached_price = 2500.0
        self.manager.last_tick = -198000
        self.manager._last_price_time = time.time() + 1000

    def tearDown(self):
        self.p_pos.stop()
        self.p_paper.stop()
        self.p_pt.stop()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_plan_and_execute_initial_mint(self):
        status = self.manager.get_status()
        self.assertTrue(status["needs_mint"])

        action = self.manager.plan_action(status)
        self.assertEqual(action["operation"], "mint")

        res = self.manager.execute_action(action, status)
        self.assertEqual(res["status"], "success")

        # Ora la posizione deve essere aperta e in range
        new_status = self.manager.get_status()
        self.assertFalse(new_status["needs_mint"])
        self.assertTrue(new_status["position"]["is_strictly_in_range"])

    def test_collected_fees_do_not_trigger_another_collect(self):
        self.manager.execute_action(self.manager.plan_action(self.manager.get_status()), self.manager.get_status())
        self.manager.paper.active_position["uncollected_fees_usd"] = 15.0
        self.manager.execute_action({"operation": "collect_fees"}, self.manager.get_status())
        status = self.manager._compute_status()
        self.assertGreaterEqual(status["total_fees_collected_usd"], 15.0)
        self.assertEqual(status["position"]["uncollected_fees_usd"], 0.0)
        self.assertFalse(status["needs_collect"])

    def test_plan_hold_when_in_range(self):
        # Prima mint
        self.manager.execute_action({"operation": "mint", "price": 2500.0}, self.manager.get_status())
        status = self.manager.get_status()

        action = self.manager.plan_action(status)
        self.assertEqual(action["operation"], "hold")


class TestDatabaseUtils(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_file = os.path.join(self.temp_dir, "test_lp.db")
        self.p_db = patch("config.SQLITE_DB_PATH", self.db_file)
        self.p_db.start()
        db_utils.init_db()

    def tearDown(self):
        self.p_db.stop()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_log_and_get_snapshots(self):
        status = {
            "current_price": 2500.0,
            "current_tick": -198000,
            "total_equity_usd": 2250.0,
            "position": {
                "current_lp_value_usd": 1000.0,
                "fees_collected_usd": 25.0,
                "is_strictly_in_range": True,
                "impermanent_loss_pct": -0.15,
                "net_pnl_usd": 25.0,
            },
        }
        db_utils.log_snapshot(status)
        recent = db_utils.get_recent_snapshots(limit=5)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["current_price"], 2500.0)
        self.assertEqual(recent[0]["is_in_range"], 1)

    def test_log_and_get_operations(self):
        act = {"operation": "recenter", "reason": "Test recenter"}
        res = {"status": "success", "amount_usd": 1000.0}
        db_utils.log_operation(act, res)
        ops = db_utils.get_recent_operations(limit=5)
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["operation"], "recenter")
        self.assertEqual(ops[0]["amount_usd"], 1000.0)

    def test_fetch_dashboard_data(self):
        status = {
            "current_price": 2600.0,
            "current_tick": -197500,
            "total_equity_usd": 3000.0,
            "position": {
                "current_lp_value_usd": 1500.0,
                "fees_collected_usd": 50.0,
                "is_strictly_in_range": True,
            },
        }
        db_utils.log_snapshot(status)
        db_utils.log_operation({"operation": "mint"}, {"status": "success", "amount_usd": 1500.0})

        dash_data = db_utils.fetch_dashboard_data()
        self.assertIsNotNone(dash_data.get("snapshot_at"))
        self.assertGreaterEqual(len(dash_data.get("equity", [])), 1)
        self.assertGreaterEqual(len(dash_data.get("operations", [])), 1)


class TestDashboardAndAgentRobustness(unittest.TestCase):
    def test_dashboard_handles_address_already_in_use(self):
        import socket
        import dashboard

        # Occupy a free port
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy_port = sock.getsockname()[1]

        try:
            with patch("config.DASHBOARD_HOST", "127.0.0.1"), patch("config.DASHBOARD_PORT", busy_port):
                # run_dashboard should log error and return cleanly without raising OSError
                dashboard.run_dashboard(None, None)
        finally:
            sock.close()

    def test_build_meta(self):
        import dashboard

        data = {
            "snapshot_at": 1700000000.0,
            "status": {
                "mode": "paper",
                "total_equity_usd": 1200.0,
                "total_fees_collected_usd": 15.0,
                "total_recenters": 2,
                "paper": {
                    "initial_equity_usd": 1000.0,
                    "total_equity_usd": 1200.0,
                    "pnl_usd": 200.0,
                    "operations": 3,
                    "gas_spent_usd": 0.09,
                    "created_at": 1699900000.0,
                }
            }
        }
        meta = dashboard.build_meta(data)
        self.assertEqual(meta["mode"], "paper")
        self.assertTrue(meta["run_enabled"])
        self.assertIsNotNone(meta["paper"])
        self.assertEqual(meta["paper"]["initial_usd"], 1000.0)
        self.assertEqual(meta["paper"]["value_usd"], 1200.0)

    def test_agent_robust_to_non_json_llm_response(self):
        from lp_agent import LpAgent

        mgr_mock = MagicMock()
        mgr_mock.plan_action.return_value = {"operation": "hold", "reason": "Deterministic fallback"}

        agent = LpAgent(mgr_mock)
        with patch.object(agent, "_query_llm", return_value=None):
            agent.api_key = "dummy_key"
            res = agent.decide({})
            self.assertEqual(res["operation"], "hold")


class TestPoolScannerAndMultiPair(unittest.TestCase):
    def test_fee_tier_parsing(self):
        import pool_scanner
        self.assertEqual(pool_scanner.parse_fee_tier("0.05%"), 500)
        self.assertEqual(pool_scanner.parse_fee_tier("0.3%"), 3000)
        self.assertEqual(pool_scanner.parse_fee_tier("0.01%"), 100)
        self.assertEqual(pool_scanner.parse_fee_tier("1%"), 10000)
        self.assertEqual(pool_scanner.parse_fee_tier(None), 500)

    def test_risk_classification(self):
        import pool_scanner
        self.assertEqual(pool_scanner.classify_risk("wstETH", "WETH"), "Basso")
        self.assertEqual(pool_scanner.classify_risk("USDC", "EURC"), "Basso")
        self.assertEqual(pool_scanner.classify_risk("cbBTC", "USDC"), "Medio")
        self.assertEqual(pool_scanner.classify_risk("AERO", "USDC"), "Alto")

    def test_pool_score(self):
        import pool_scanner
        dummy_pool = {
            "apyBase": 25.0,
            "apyMean30d": 20.0,
            "tvlUsd": 500000.0,
            "volumeUsd1d": 250000.0,
        }
        score = pool_scanner.calculate_pool_score(dummy_pool)
        self.assertGreater(score, 0.0)

    def test_config_token_helpers(self):
        self.assertEqual(config.get_token_decimals("USDC"), 6)
        self.assertEqual(config.get_token_decimals("WETH"), 18)
        self.assertEqual(config.get_token_decimals("CBBTC"), 8)
        self.assertEqual(config.get_token_address("USDC"), config.USDC)
        self.assertEqual(config.get_token_address("UNKNOWN"), "UNKNOWN")

    def test_switch_pool_in_manager(self):
        temp_dir = tempfile.mkdtemp()
        try:
            cfg_file = os.path.join(temp_dir, "lp_pool_cfg.json")
            with patch("config.POOL_CONFIG_PATH", cfg_file):
                client_mock = MagicMock()
                mgr = LpManager(client_mock)
                res = mgr.switch_pool("CBBTC", "USDC", 500)
                self.assertEqual(res["status"], "success")
                self.assertEqual(res["pair"], "CBBTC/USDC")
                self.assertEqual(mgr.token0_symbol, "CBBTC")
                self.assertEqual(mgr.token1_symbol, "USDC")
                self.assertEqual(mgr.token0_decimals, 8)
                self.assertEqual(mgr.token1_decimals, 6)

                # Invalid pool
                res_err = mgr.switch_pool("USDC", "USDC")
                self.assertEqual(res_err["status"], "error")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


class TestResilienceAndFailover(unittest.TestCase):
    def test_fallback_http_provider_rotation_on_429(self):
        from base_client import FallbackHTTPProvider
        import requests

        endpoints = ["https://primary.rpc.io", "https://fallback.rpc.io"]
        provider = FallbackHTTPProvider(endpoints)
        self.assertEqual(provider.endpoint_uri, "https://primary.rpc.io")

        # Simula 429 sul primo endpoint e successo sul secondo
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

    def test_lp_manager_status_fallback(self):
        client_mock = MagicMock()
        client_mock.address = "0x1234567890123456789012345678901234567890"
        mgr = LpManager(client_mock)

        # 1. Con cache preesistente e crash RPC, restituisce la cache senza sollevare eccezioni
        mgr._status_cache = {"mode": "live", "current_price": 2600.0, "balances": {"USDC": 100.0}}
        mgr._status_cache_time = time.time() - 100.0

        with patch.object(mgr, "_compute_status", side_effect=RuntimeError("RPC down 429")):
            st = mgr.get_status(max_age=0.0)
            self.assertEqual(st["current_price"], 2600.0)

        # 2. Senza cache e con crash RPC, restituisce fallback sicuro con indicazione di errore
        mgr._status_cache = None
        with patch.object(mgr, "_compute_status", side_effect=RuntimeError("RPC down 429")):
            st = mgr.get_status(max_age=0.0)
            self.assertIn("error", st)
            self.assertFalse(st["position"]["has_position"])

    def test_dashboard_broken_pipe_suppression(self):
        from dashboard import DashboardHandler, ReuseAddrHTTPServer
        import io

        handler = DashboardHandler.__new__(DashboardHandler)
        handler.wfile = MagicMock()
        handler.wfile.write.side_effect = BrokenPipeError(32, "Broken pipe")
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()

        # Non deve lanciare eccezioni
        handler._send_json(200, {"status": "ok"})

        # Verifica handle_error su server
        server = ReuseAddrHTTPServer.__new__(ReuseAddrHTTPServer)
        with patch("sys.exc_info", return_value=(BrokenPipeError, BrokenPipeError(32, "Broken pipe"), None)):
            with patch("socketserver.BaseServer.handle_error") as mock_super_handle:
                server.handle_error(MagicMock(), ("127.0.0.1", 12345))
                mock_super_handle.assert_not_called()

    def test_db_snapshot_and_fetch_latest_status(self):
        import tempfile
        import shutil
        import db_utils
        from unittest.mock import patch

        temp_dir = tempfile.mkdtemp()
        db_path = os.path.join(temp_dir, "test_lp.db")
        try:
            with patch("config.SQLITE_DB_PATH", db_path):
                db_utils.init_db()
                self.assertIsNone(db_utils.fetch_latest_status())

                sample_status = {
                    "mode": "live",
                    "current_price": 2450.5,
                    "balances": {"USDC": 500.0, "WETH": 0.2},
                    "position": {"has_position": True, "is_strictly_in_range": True},
                }
                db_utils.log_snapshot(sample_status)

                latest = db_utils.fetch_latest_status()
                self.assertIsNotNone(latest)
                self.assertEqual(latest["current_price"], 2450.5)
                self.assertEqual(latest["balances"]["USDC"], 500.0)

                db_data = db_utils.fetch_dashboard_data()
                self.assertEqual(db_data["status"]["current_price"], 2450.5)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_paper_summary_excludes_gas_eth_and_dashboard_scales_allocation(self):
        import tempfile
        import shutil
        import json
        import dashboard

        temp_dir = tempfile.mkdtemp()
        ledger = os.path.join(temp_dir, "paper_treasury.json")
        try:
            p = PaperLpBook(path=os.path.join(temp_dir, "paper_lp.json"), start_usdc=10000.0, start_eth=0.5)
            s = p.summary(current_price=2000.0)
            self.assertEqual(s["initial_usdc"], 10000.0)
            self.assertEqual(s["initial_equity_usd"], 10000.0)
            self.assertEqual(s["total_equity_usd"], 10000.0)
            self.assertEqual(s["pnl_usd"], 0.0)

            with open(ledger, "w", encoding="utf-8") as fh:
                json.dump({"virtual_allocations": {"lp": 1500.0}}, fh)

            st = {
                "mode": "paper",
                "current_price": 2000.0,
                "total_equity_usd": 11000.0,  # legacy: 10000 + 0.5 ETH * 2000
                "total_value_usd": 11000.0,
                "balances": {"USDC": 10000.0, "WETH": 0.0, "ETH": 0.5},
                "position": {"has_position": False},
                "paper": {"initial_usdc": 10000.0, "total_equity_usd": 11000.0, "operations": 1},
            }
            with patch.dict(os.environ, {"COORDINATOR_PAPER_LEDGER": ledger}):
                scaled_st, scaled_eq = dashboard._scale_lp_payload(st, [{"total_equity_usd": 10000.0, "position_value_usd": 0.0}])
            self.assertEqual(scaled_st["total_equity_usd"], 1500.0)
            self.assertEqual(scaled_st["paper"]["initial_usdc"], 1500.0)
            self.assertEqual(scaled_st["paper"]["pnl_usd"], 0.0)
            self.assertEqual(scaled_eq[0]["total_equity_usd"], 1500.0)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()



