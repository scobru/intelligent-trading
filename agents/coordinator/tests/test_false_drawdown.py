from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

import config
import db_utils
from coordinator import Coordinator
from risk_engine import RiskEngine
from treasury import Treasury

WALLET = "0x000000000000000000000000000000000000dEaD"


def snapshot(total, **details):
    db_utils.save_portfolio_snapshot({"total_net_worth_usd": total, **details})


def risk(equity):
    return RiskEngine().evaluate_portfolio_risk({"yield": {"online": True, "equity_usd": equity}})


def test_one_inflated_old_snapshot_is_not_a_drawdown():
    snapshot(158.6)  # trasferimento contato due volte ~24h fa
    for _ in range(95):
        snapshot(135.0)
    r = risk(135.0)
    assert not r["circuit_breaker_active"] and r["pnl_24h_pct"] == 0


def test_real_drawdown_still_trips():
    for _ in range(96):
        snapshot(135.0)
    assert risk(115.0)["circuit_breaker_active"]
    assert not risk(130.0)["circuit_breaker_active"]


def test_transfer_not_yet_reported_does_not_trip_but_a_bigger_loss_does():
    for _ in range(96):
        snapshot(135.0)
    db_utils.log_operation("TRANSFER_USDC", 20.0, "USDC", "master_treasury", "dca")
    assert not risk(115.0)["circuit_breaker_active"]
    assert risk(95.0)["circuit_breaker_active"]


def test_unreadable_treasury_keeps_last_known_balance(monkeypatch):
    monkeypatch.setattr(config, "PAPER_TRADING", False)
    monkeypatch.setattr("time.sleep", lambda s: None)
    snapshot(135.0, treasury={"eth": 0.013, "usdc": 1.5})
    t = Treasury()
    t.master_address, t.w3, t.usdc_contract = WALLET, MagicMock(), MagicMock()
    t.usdc_contract.functions.balanceOf.return_value.call.return_value = 2_000_000
    t.w3.eth.get_balance.side_effect = OSError("429")
    b = t.get_treasury_balances(1543.0)
    assert (b["eth"], b["usdc"], b["stale"]) == (0.013, 2.0, True)
    t.w3.eth.get_balance.side_effect = [OSError("429"), 10**16]
    b = t.get_treasury_balances(1543.0)
    assert (b["eth"], b["stale"]) == (0.01, False)


def test_offline_agent_keeps_last_known_equity():
    snapshot(135.0, agents={"dca": {"online": True, "equity_usd": 69.0, "gas_eth": 0.003}})
    c = Coordinator.__new__(Coordinator)
    c.agent_client = MagicMock()
    c.agent_client.get_all_statuses.return_value = {
        "dca": {"online": False, "equity_usd": 0.0, "gas_eth": 0.0},
        "perp": {"online": True, "equity_usd": 0.0, "gas_eth": 0.0}}
    st = c._read_agents()
    assert st["dca"]["equity_usd"] == 69.0 and not st["dca"]["online"]
    assert st["perp"]["equity_usd"] == 0.0


@pytest.mark.parametrize("second, stopped", [(135.0, False), (100.0, True)])
def test_bots_stop_only_if_second_reading_confirms(monkeypatch, second, stopped):
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(config, "PAPER_TRADING", False)
    monkeypatch.setattr(config, "AUTO_REBALANCE", False)
    for _ in range(96):
        snapshot(135.0)
    c = Coordinator()
    agent = {"online": True, "gas_eth": 0.0, "positions_count": 0}
    c.agent_client = MagicMock()
    c.agent_client.get_all_statuses.side_effect = [
        {"yield": dict(agent, equity_usd=100.0)}, {"yield": dict(agent, equity_usd=second)}]
    c.regime_detector = MagicMock()
    c.regime_detector.detect_regime.return_value = {
        "regime": "BALANCED", "eth_price": 1500.0, "fear_and_greed": 50, "fear_and_greed_label": "Neutral"}
    c.treasury = MagicMock()
    c.treasury.get_treasury_balances.return_value = {"eth": 0, "usdc": 0, "eth_usd": 0, "total_usd": 0, "stale": False}
    c.ai_strategist.providers = []
    snap = c.run_cycle()
    assert c.agent_client.emergency_stop_all.called is stopped
    assert snap["total_net_worth_usd"] == second
