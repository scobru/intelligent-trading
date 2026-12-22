import pytest
import json
import trading_agent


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
