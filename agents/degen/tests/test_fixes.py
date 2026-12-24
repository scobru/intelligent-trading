import os
import sys
import json
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import market_data
from trading_agent import _clean_and_parse_json


def test_dashboard_imports():
    import dashboard
    assert hasattr(dashboard, "db_utils")


def test_clean_and_parse_json_with_safety_preamble():
    raw_text = """User Safety: safe
```json
{
    "operation": "buy",
    "token": "BNKR",
    "target_portion_of_portfolio": 0.1,
    "slippage_bps": 50,
    "stop_loss_percent": 10.0,
    "take_profit_percent": 30.0,
    "reason": "Test reason"
}
```"""
    parsed = _clean_and_parse_json(raw_text)
    assert parsed["operation"] == "buy"
    assert parsed["token"] == "BNKR"
    assert parsed["target_portion_of_portfolio"] == 0.1


def test_market_data_register_holdings_and_lookup():
    holdings = [
        {"symbol": "EDEL", "address": "0x1234567890123456789012345678901234567890", "price_usd": 0.05},
        {"symbol": "PLAY", "address": "0xabcdefabcdefabcdefabcdefabcdefabcdefabcd", "price_usd": 1.20},
    ]
    market_data.register_holdings(holdings)

    lookup_edel = market_data.lookup("EDEL")
    assert lookup_edel is not None
    assert lookup_edel["address"] == "0x1234567890123456789012345678901234567890"

    lookup_play = market_data.lookup("PLAY")
    assert lookup_play is not None
    assert lookup_play["symbol"] == "PLAY"

    lookup_core = market_data.lookup("ETH")
    assert lookup_core is not None


def test_spot_trader_release_funds():
    from unittest.mock import MagicMock
    from spot_trader import SpotTrader
    
    client = MagicMock()
    trader = SpotTrader(client=client)
    
    # Mock portfolio snapshot with 2 token positions
    trader.portfolio.snapshot = MagicMock(return_value={
        "open_positions": [
            {"symbol": "BNKR", "address": "0x1111", "amount": 1000.0, "value_usd": 20.0},
            {"symbol": "PLAY", "address": "0x2222", "amount": 50.0, "value_usd": 15.0}
        ],
        "usdc_balance": 1.90
    })
    
    trader.sell = MagicMock(return_value={"status": "paper", "expected_usd": 10.0, "tx_hash": "0x_mock_sell"})
    
    res = trader.release_funds(target_usdc=10.0)
    assert res["status"] == "success"
    assert res["released_usd"] == 10.0
    trader.sell.assert_called_once()


def test_degen_dashboard_scales_paper_status_and_strips_virtual_eth(tmp_path, monkeypatch):
    import sqlite3
    import dashboard
    import db_utils

    db_path = str(tmp_path / "degen.db")
    ledger_path = str(tmp_path / "paper_treasury.json")
    with open(ledger_path, "w", encoding="utf-8") as fh:
        json.dump({"virtual_allocations": {"degen": 1800.0}}, fh)

    monkeypatch.setattr(dashboard, "SQLITE_DB_PATH", db_path)
    monkeypatch.setattr(db_utils, "SQLITE_DB_PATH", db_path)
    monkeypatch.setenv("COORDINATOR_PAPER_LEDGER", ledger_path)

    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE account_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, balance_usd REAL, usdc_balance REAL, eth_balance REAL, tokens_value_usd REAL, dry_run INTEGER, raw_payload TEXT)")
    conn.execute("CREATE TABLE open_positions (id INTEGER PRIMARY KEY AUTOINCREMENT, snapshot_id INTEGER, symbol TEXT, address TEXT, amount REAL, price_usd REAL, value_usd REAL, entry_price REAL, pnl_percent REAL, stop_loss_percent REAL, take_profit_percent REAL)")
    conn.execute("CREATE TABLE sentiment_contexts (id INTEGER PRIMARY KEY AUTOINCREMENT, value INTEGER, classification TEXT, sentiment_timestamp TEXT)")
    conn.execute("CREATE TABLE indicators_contexts (id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT, ts TEXT, price REAL, ema20 REAL, macd REAL, rsi_7 REAL, pp REAL, s1 REAL, s2 REAL, r1 REAL, r2 REAL, liquidity_usd REAL)")
    conn.execute("CREATE TABLE forecasts_contexts (id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT, timeframe TEXT, last_price REAL, prediction REAL, lower_bound REAL, upper_bound REAL, change_pct REAL, forecast_timestamp TEXT)")
    conn.execute("CREATE TABLE news_contexts (id INTEGER PRIMARY KEY AUTOINCREMENT, news_text TEXT)")
    conn.execute("CREATE TABLE screening_results (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, address TEXT, approved INTEGER, liquidity_usd REAL, volume_24h_usd REAL, price_usd REAL, pool_age_days REAL, price_change_24h REAL, reasons TEXT, created_at TEXT)")
    conn.execute("CREATE TABLE swaps (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, operation TEXT, symbol TEXT, status TEXT, usd_amount REAL, tokens REAL, route TEXT, slippage_bps INTEGER, explorer_url TEXT, trigger TEXT)")
    conn.execute("CREATE TABLE bot_operations (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, operation TEXT, symbol TEXT, token_address TEXT, target_portion_of_portfolio REAL, sell_portion REAL, slippage_bps INTEGER, raw_payload TEXT)")
    conn.execute("CREATE TABLE errors (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, error_type TEXT, error_message TEXT, source TEXT)")
    conn.execute("CREATE TABLE bot_control (key TEXT PRIMARY KEY, value TEXT)")

    raw_payload = json.dumps({
        "paper_trading": True,
        "paper": {"initial_usdc": 10000.0, "usdc": 9000.0, "tokens": 1, "trades": 5, "gas_spent_usd": 0.1},
        "total_value_usd": 9980.0,
        "pnl_since_start_usd": -100.0,
        "eth_price_usd": 1600.0,
    })
    # Old snapshot has balance_usd = 9980 (with 0.05 ETH=$80), usdc+tokens = 9900
    conn.execute("INSERT INTO account_snapshots (created_at, balance_usd, usdc_balance, eth_balance, tokens_value_usd, dry_run, raw_payload) VALUES ('2026-11-29 10:00:00', 9980.0, 9000.0, 0.05, 900.0, 1, ?)", (raw_payload,))
    conn.commit()
    conn.close()

    res = dashboard.get_db_data()
    assert res["meta"]["paper"]["initial_usd"] == 1800.0
    assert res["total_value"] == 1782.0  # 9900 * 0.18
    assert res["meta"]["paper"]["pnl_usd"] == -18.0
    assert res["balance_history"][0]["total"] == 1782.0



def test_live_total_excludes_gas_eth(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    import config
    import dashboard
    import db_utils
    from wallet import Portfolio, PositionStore

    client = MagicMock()
    client.eth_balance.return_value = 0.003
    client.balance_of_float.side_effect = lambda token: 20.0 if token.lower() == config.USDC.lower() else 0.0
    uniswap = MagicMock()
    uniswap.price_in_quote.return_value = 1500.0
    snap = Portfolio(client, uniswap, PositionStore(str(tmp_path / "positions.json"))).onchain_snapshot()
    assert snap["total_value_usd"] == 20.0
    assert snap["eth_value_usd"] == 4.5

    # Rows written before the fix still have the gas inside balance_usd
    db_path = str(tmp_path / "degen.db")
    monkeypatch.setattr(dashboard, "SQLITE_DB_PATH", db_path)
    monkeypatch.setattr(db_utils, "SQLITE_DB_PATH", db_path)
    db_utils.init_db()
    db_utils.log_account_status({**snap, "dry_run": False, "total_value_usd": 24.5})
    data = dashboard.get_db_data()
    assert data["total_value"] == 20.0
    assert data["balance_history"][0]["total"] == 20.0
    assert data["meta"]["wallet"]["eth_usd"] == 4.5
