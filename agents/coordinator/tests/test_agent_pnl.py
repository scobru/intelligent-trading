import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
import db_utils


def _snap(agent, equity):
    db_utils.save_portfolio_snapshot({
        "total_net_worth_usd": equity, "regime": "NEUTRAL",
        "agents": {agent: {"online": True, "balance_usd": equity, "equity_usd": equity}},
    })


def test_pnl_ignores_zero_baseline_and_transfers(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SQLITE_DB_PATH", str(tmp_path / "t.db"))
    db_utils.init_db()

    _snap("dca", 0.0)
    assert db_utils.get_agents_historical_pnl()["dca"]["pnl_pct"] is None

    db_utils.log_operation("TRANSFER_USDC", 50.0, "USDC", "master_treasury", "dca", status="SUCCESS")
    _snap("dca", 50.0)  # baseline = 50
    db_utils.log_operation("TRANSFER_USDC", 50.0, "USDC", "master_treasury", "dca", status="SUCCESS")
    _snap("dca", 105.0)  # +50 deposito, +5 di rendimento

    res = db_utils.get_agents_historical_pnl()["dca"]
    assert res["pnl_usd"] == 5.0
    assert res["pnl_pct"] == 5.0  # 5 / (50 + 50)


def test_quant_score_handles_missing_pnl_baseline(monkeypatch):
    # pnl_pct None = no valid baseline yet (N/A): must not crash the AI strategist
    import ai_strategist
    monkeypatch.setattr(db_utils, "get_agents_historical_pnl",
                        lambda: {"dca": {"pnl_usd": 0.0, "pnl_pct": None}})
    res = ai_strategist.AiStrategist().evaluate_performances_quantitatively(
        {"dca": {"online": True, "equity_usd": 100.0}}, "BALANCED")
    assert "dca" in str(res)


def test_pnl_includes_cycle1_simulated_transfer_logged_before_snapshot1(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SQLITE_DB_PATH", str(tmp_path / "t.db"))
    db_utils.init_db()

    # Cycle 1: Step 7 logs +3500 SIMULATED, then the coordinator re-reads the agents, so
    # Snapshot #1 already includes it (2500 + 3500)
    db_utils.log_operation("REBALANCE_FUND", 3500.0, "USDC", "master_treasury", "dca", status="SIMULATED")
    _snap("dca", 6000.0)
    # Cycle 2: -77.68 market drawdown
    _snap("dca", 5922.32)

    res = db_utils.get_agents_historical_pnl()["dca"]
    assert res["net_flows_usd"] == 0.0  # already in Snapshot #1, not counted twice
    assert res["pnl_usd"] == -77.68
    assert res["pnl_pct"] == -1.29
    assert res["snapshots_count"] == 2
