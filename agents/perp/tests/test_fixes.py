import pytest
import json
from unittest.mock import MagicMock, patch
import trading_agent
from synfutures_trader import SynFuturesTrader


def test_dashboard_imports_db_utils():
    import dashboard
    assert hasattr(dashboard, "db_utils"), "dashboard.py must have db_utils imported"
    assert hasattr(dashboard, "config"), "dashboard.py must have config imported"


def test_clean_and_parse_json_strips_safety_preamble():
    raw_response = """User Safety: safe
Safety Categories: None
```json
{
    "operation": "hold",
    "symbol": "BTC",
    "direction": "long",
    "target_portion_of_balance": 0.0,
    "leverage": 1,
    "stop_loss_percent": 2.0,
    "reason": "Wait for better entry"
}
```"""
    data = trading_agent._clean_and_parse_json(raw_response, symbols=["BTC", "ETH"])
    assert data["operation"] == "hold"
    assert data["symbol"] == "BTC"
    assert data["target_portion_of_balance"] == 0.0


def test_clean_and_parse_json_converts_zero_portion_open_to_hold():
    raw = json.dumps({
        "operation": "open",
        "symbol": "BTC",
        "direction": "long",
        "target_portion_of_balance": 0.0,
        "leverage": 2,
        "stop_loss_percent": 1.5,
        "reason": "Bullish setup but no balance"
    })
    data = trading_agent._clean_and_parse_json(raw, symbols=["BTC", "ETH"])
    assert data["operation"] == "hold"
    assert "Target portion pari a 0" in data["reason"]


def test_clean_and_parse_json_unauthorized_advice_without_json():
    raw = "User Safety: unsafe\nSafety Categories: Unauthorized Advice"
    with pytest.raises(ValueError, match="non contiene testo valido dopo la rimozione dei prefissi di sicurezza"):
        trading_agent._clean_and_parse_json(raw, symbols=["BTC", "ETH"])


def test_ensure_gate_margin_no_deposit_when_zero_wallet_usdc():
    trader = SynFuturesTrader(service_url="http://mock-service", account_address="0x14d0E25Bc1c094938c25984a06bbcDa6a632FA28")
    
    # Mock account status with 0 Gate balance
    trader.get_account_status = MagicMock(return_value={"balance_usd": 0.0})
    trader.client = MagicMock()
    trader.client.balance_of_float.return_value = 0.0
    trader.ensure_usdc_balance = MagicMock(return_value=None)
    trader.deposit_usdc = MagicMock()

    res = trader.ensure_gate_margin(required_margin_usd=25.0)
    assert res["status"] == "insufficient_wallet"
    assert res["deposited"] == 0.0
    trader.deposit_usdc.assert_not_called()


def test_execute_signal_rejects_open_when_zero_balance():
    trader = SynFuturesTrader(service_url="http://mock-service", account_address="0x14d0E25Bc1c094938c25984a06bbcDa6a632FA28")
    trader.get_account_status = MagicMock(return_value={"balance_usd": 0.0})
    trader.get_tradable_markets = MagicMock(return_value={"BTC": "BTC-USDC-LINK"})
    trader.ensure_gate_margin = MagicMock(return_value={"status": "insufficient_wallet"})

    order = {
        "operation": "open",
        "symbol": "BTC",
        "direction": "long",
        "target_portion_of_balance": 0.5,
        "leverage": 2,
        "stop_loss_percent": 1.0,
        "reason": "Testing 0 balance rejection"
    }
    res = trader.execute_signal(order)
    assert res.get("status") == "rejected"
    assert "Saldo insufficiente" in res.get("message", "")


def test_execute_signal_catches_unhandled_exceptions():
    trader = SynFuturesTrader(service_url="http://mock-service", account_address="0x14d0E25Bc1c094938c25984a06bbcDa6a632FA28")
    trader._validate_order_input = MagicMock(side_effect=Exception("Critical network error"))

    order = {
        "operation": "open",
        "symbol": "BTC",
        "direction": "long",
        "target_portion_of_balance": 0.5,
        "leverage": 2,
        "reason": "Testing error catch"
    }
    res = trader.execute_signal(order)
    assert res.get("status") == "error"
    assert "Critical network error" in res.get("message", "")


def test_synfutures_release_funds():
    trader = SynFuturesTrader(service_url="http://mock-service", account_address="0x14d0E25Bc1c094938c25984a06bbcDa6a632FA28")
    trader.get_account_status = MagicMock(return_value={
        "balance_usd": 30.0,
        "open_positions": [{"symbol": "BTC-USDC-LINK", "side": "LONG"}]
    })
    trader.withdraw_usdc = MagicMock(return_value={"status": "ok"})
    trader._make_request = MagicMock(return_value={"status": "closed"})
    trader.client = MagicMock()
    trader.client.balance_of_float.return_value = 30.0

    res = trader.release_funds(target_usdc=30.0)
    assert res["status"] == "success"
    assert res["withdrawn_usd"] == 30.0
    trader.withdraw_usdc.assert_called_with(30.0)


def test_dashboard_deposit_gate_handler():
    import dashboard
    from io import BytesIO

    handler = dashboard.DashboardHandler.__new__(dashboard.DashboardHandler)
    body_bytes = b'{"amount": 10.0}'
    handler.headers = {
        "X-Run-Token": "secret",
        "Content-Length": str(len(body_bytes))
    }
    handler.rfile = BytesIO(body_bytes)
    handler._json = MagicMock()
    handler.send_response = MagicMock()
    handler.end_headers = MagicMock()

    # With matching token and specified amount
    with patch.object(dashboard, "RUN_TOKEN", "secret"):
        with patch("synfutures_trader.SynFuturesTrader") as mock_trader_cls:
            mock_trader = MagicMock()
            mock_trader.deposit_usdc.return_value = {"txHash": "0xabc"}
            mock_trader_cls.return_value = mock_trader

            handler.path = "/api/deposit_gate"
            handler.do_POST()

            handler._json.assert_called_once_with(200, {"status": "success", "result": {"txHash": "0xabc"}, "amount": 10.0})
            mock_trader.deposit_usdc.assert_called_once_with(10.0)


def test_dashboard_deposit_gate_auto_balance_and_empty():
    import dashboard
    from io import BytesIO

    handler = dashboard.DashboardHandler.__new__(dashboard.DashboardHandler)
    body_bytes = b'{"amount": 0}'
    handler.headers = {
        "X-Run-Token": "secret",
        "Content-Length": str(len(body_bytes))
    }
    handler.rfile = BytesIO(body_bytes)
    handler._json = MagicMock()
    handler.send_response = MagicMock()
    handler.end_headers = MagicMock()

    # When wallet has 0 USDC, should return 400
    with patch.object(dashboard, "RUN_TOKEN", "secret"):
        with patch("synfutures_trader.SynFuturesTrader") as mock_trader_cls:
            mock_trader = MagicMock()
            mock_trader.client.balance_of_float.return_value = 0.0
            mock_trader_cls.return_value = mock_trader

            handler.path = "/api/deposit_gate"
            handler.do_POST()

            handler._json.assert_called_once()
            args = handler._json.call_args[0]
            assert args[0] == 400
            assert "Nessun USDC disponibile" in args[1]["message"]





def _trader_with_position(pnl, entry, mark, side="long", meta=None):
    trader = SynFuturesTrader(service_url="http://mock-service", account_address="0xabc")
    pos = {"symbol": "ETH", "side": side, "size": 0.02, "entry_price": entry,
           "mark_price": mark, "pnl_usd": pnl, "leverage": "3x", "margin_usd": 18.5}
    trader.get_account_status = MagicMock(return_value={"balance_usd": 0.0, "open_positions": [pos]})
    trader._load_position_meta = MagicMock(return_value=meta or {})
    trader._forget_position_meta = MagicMock()
    trader._make_request = MagicMock(return_value={"success": True})
    trader.get_tradable_markets = MagicMock(return_value={})
    return trader


def test_discretionary_close_skipped_for_tiny_pnl():
    trader = _trader_with_position(-0.04, 2600, 2599)
    res = trader.execute_signal({"operation": "close", "symbol": "ETH", "direction": "long",
                                 "target_portion_of_balance": 0.0, "leverage": 1,
                                 "stop_loss_percent": 1.0, "reason": "x"})
    assert res["status"] == "hold"
    trader._make_request.assert_not_called()


def test_stop_loss_closes_on_adverse_move():
    trader = _trader_with_position(-1.0, 2600, 2540, meta={"ETH": {"stop_loss_percent": 2.0}})
    closed = trader.enforce_stop_losses()
    assert [c["symbol"] for c in closed] == ["ETH"]
    trader._make_request.assert_called_once()


def test_stop_loss_not_triggered_within_limit():
    trader = _trader_with_position(-0.1, 2600, 2580, meta={"ETH": {"stop_loss_percent": 2.0}})
    assert trader.enforce_stop_losses() == []


def test_short_adverse_move_is_price_up():
    trader = _trader_with_position(-1.0, 2600, 2660, side="short")
    assert trader.adverse_move_percent(trader.get_account_status()["open_positions"][0]) > 2


def test_perp_dashboard_scales_paper_status_to_coordinator_allocation(tmp_path, monkeypatch):
    import sqlite3
    import dashboard
    import db_utils

    db_path = str(tmp_path / "perp.db")
    ledger_path = str(tmp_path / "paper_treasury.json")
    with open(ledger_path, "w", encoding="utf-8") as fh:
        json.dump({"virtual_allocations": {"perp": 700.0}}, fh)

    monkeypatch.setattr(dashboard, "SQLITE_DB_PATH", db_path)
    monkeypatch.setattr(db_utils, "SQLITE_DB_PATH", db_path)
    monkeypatch.setenv("COORDINATOR_PAPER_LEDGER", ledger_path)

    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE account_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, balance_usd REAL, raw_payload TEXT)")
    conn.execute("CREATE TABLE open_positions (id INTEGER PRIMARY KEY AUTOINCREMENT, snapshot_id INTEGER, symbol TEXT, side TEXT, size REAL, entry_price REAL, mark_price REAL, pnl_usd REAL, leverage TEXT, raw_payload TEXT)")
    conn.execute("CREATE TABLE sentiment_contexts (id INTEGER PRIMARY KEY AUTOINCREMENT, value INTEGER, classification TEXT, sentiment_timestamp TEXT)")
    conn.execute("CREATE TABLE indicators_contexts (id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT, ts TEXT, price REAL, ema20 REAL, macd REAL, rsi_7 REAL, pp REAL, s1 REAL, s2 REAL, r1 REAL, r2 REAL, funding_rate REAL)")
    conn.execute("CREATE TABLE forecasts_contexts (id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT, timeframe TEXT, last_price REAL, prediction REAL, lower_bound REAL, upper_bound REAL, change_pct REAL, forecast_timestamp TEXT)")
    conn.execute("CREATE TABLE news_contexts (id INTEGER PRIMARY KEY AUTOINCREMENT, news_text TEXT)")
    conn.execute("CREATE TABLE bot_operations (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, operation TEXT, symbol TEXT, direction TEXT, target_portion_of_balance REAL, leverage REAL, raw_payload TEXT)")
    conn.execute("CREATE TABLE errors (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, error_type TEXT, error_message TEXT, source TEXT)")
    conn.execute("CREATE TABLE bot_control (key TEXT PRIMARY KEY, value TEXT)")

    raw_payload = json.dumps({
        "mode": "paper",
        "paper_trading": True,
        "total_value_usd": 9992.56,
        "paper": {"initial_usdc": 10000.0, "equity_usd": 9992.56, "pnl_usd": -7.44, "fees_paid_usd": 3.75, "realized_pnl_usd": 0.0, "trades": 1},
    })
    conn.execute("INSERT INTO account_snapshots (created_at, balance_usd, raw_payload) VALUES ('2026-11-29 10:07:00', 7500.0, ?)", (raw_payload,))
    conn.execute("INSERT INTO open_positions (snapshot_id, symbol, side, size, entry_price, mark_price, pnl_usd, leverage, raw_payload) VALUES (1, 'ETH', 'long', 4.631125, 1618.67, 1617.06, -7.44, '3.8x', '{\"margin_usd\": 2500.0}')")
    conn.commit()
    conn.close()

    res = dashboard.get_db_data()
    assert res["meta"]["paper"]["initial_usd"] == 700.0
    assert res["meta"]["paper"]["value_usd"] == 699.48
    assert res["meta"]["paper"]["pnl_usd"] == -0.52
    assert res["balance"] == 525.0
    assert res["positions"][0]["margin_usd"] == 175.0
    assert res["balance_history"][0]["total"] == 699.48


def test_state_files_default_to_persistent_data_dir(tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config.os.path, "abspath", lambda p: str(tmp_path / "config.py"))
    (tmp_path / "data").mkdir()
    assert config.persistent_path("trading_agent.db") == str(tmp_path / "data" / "trading_agent.db")


def test_tradable_markets_skip_frozen_instruments():
    """Uno strumento FROZEN/RESOLVED fa revert a ogni trade (BadInstrumentCondition): va escluso."""
    from unittest.mock import patch
    import synfutures_trader as st
    t = st.SynFuturesTrader.__new__(st.SynFuturesTrader)
    t._markets, t._markets_at = {}, 0
    perp = str(t.PERP_EXPIRY)
    with patch.object(st.SynFuturesTrader, "_make_request", return_value=[
        {"symbol": "ETH-USDC-LINK", "amms": {perp: {}}, "condition": 1},
        {"symbol": "BTC-USDC-LINK", "amms": {perp: {}}, "condition": 0},
    ]):
        assert t.get_tradable_markets() == {"BTC": "BTC-USDC-LINK"}
