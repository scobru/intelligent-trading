"""Gas ETH counted once, returns on deployed capital, exposure on real holdings."""
import config
import db_utils
from agent_client import AgentClient
from risk_engine import RiskEngine


def _extract(agent_id, raw):
    res = {"id": agent_id, "wallet": "", "gas_eth": 0.0}
    AgentClient()._extract_metrics(res, raw, agent_id)
    return res


def _degen_raw(usdc, tokens, mode="live"):
    return {"meta": {"mode": mode, "wallet": {"eth": 0.003, "eth_usd": 4.58}},
            "total_value": usdc + tokens + 4.58, "balance": usdc + tokens + 4.58,
            "usdc_balance": usdc, "tokens_value_usd": tokens, "eth_balance": 0.003}


def test_degen_gas_is_counted_once(monkeypatch):
    monkeypatch.setattr(config, "PAPER_TRADING", False)
    st = _extract("degen", _degen_raw(0.0, 0.0))
    assert st["equity_usd"] == 0.0 and st["balance_usd"] == 0.0

    risk = RiskEngine().evaluate_portfolio_risk({"degen": st}, eth_price=1500.0)
    assert risk["total_net_worth_usd"] == 4.5
    assert risk["net_delta_usd"] == 4.5


def test_dca_usdc_is_not_a_position(monkeypatch):
    monkeypatch.setattr(config, "PAPER_TRADING", False)
    st = _extract("dca", {"total_value_usd": 30.0, "balances": {"USDC": 10.0}, "portfolio": {
        "assets": {"USDC": {"value_usd": 10.0}, "WETH": {"value_usd": 20.0}}}})
    assert st["positions_count"] == 1


def test_exposure_ignores_idle_usdc():
    agents = {
        "degen": {"equity_usd": 25.0, "balance_usd": 15.0},
        "lp": {"equity_usd": 100.0, "raw": {
            "current_price": 2000.0, "pool": {"token0": "WETH"}, "balances": {"USDC": 60.0, "WETH": 0.005},
            "position": {"has_position": True, "amount0": 0.01}}},
        "yield": {"equity_usd": 50.0, "positions": [{"asset": "USDC", "value_usd": 30.0},
                                                    {"asset": "wstETH", "value_usd": 20.0}]},
    }
    assert RiskEngine().evaluate_portfolio_risk(agents)["net_delta_usd"] == 10.0 + 30.0 + 20.0


def _snap(ts, equity, online=1):
    conn = db_utils.get_connection()
    conn.execute("INSERT INTO agent_snapshots (created_at, agent_id, online, balance_usd, equity_usd) "
                 "VALUES (?, 'degen', ?, 0, ?)", (ts, online, equity))
    conn.commit()
    conn.close()


def _transfer(ts, src, dst, amount):
    conn = db_utils.get_connection()
    conn.execute("INSERT INTO rebalance_operations (created_at, operation_type, from_agent, to_agent, amount, asset, status)"
                 " VALUES (?, 'T', ?, ?, ?, 'USDC', 'SUCCESS')", (ts, src, dst, amount))
    conn.commit()
    conn.close()


def test_return_is_on_peak_capital_and_same_in_both_views():
    _snap("2026-12-22T10", 0.05)
    _transfer("2026-12-22T11", "master_treasury", "degen", 20.0)
    _transfer("2026-12-22T12", "degen", "dca", 20.0)
    _transfer("2026-12-22T13", "master_treasury", "degen", 20.0)
    _transfer("2026-12-22T14", "degen", "dca", 19.0)
    _snap("2026-12-22T15", 0.05)
    total = db_utils.get_agents_historical_pnl()["degen"]
    assert total["pnl_usd"] == -1.0
    assert total["pnl_pct"] == -4.99  # -1 / 20.05, not / 0.05 or / 40.05
    assert db_utils.get_agents_adjusted_performance()["degen"]["pnl_pct"] == total["pnl_pct"]


def test_offline_snapshot_is_not_a_loss():
    _snap("2026-12-22T10", 50.0)
    _snap("2026-12-22T11", 0.0, online=0)
    assert db_utils.get_agents_historical_pnl()["degen"]["pnl_usd"] == 0.0


def test_repair_removes_degen_gas_from_history_once():
    def save(mode):
        return db_utils.save_portfolio_snapshot({"total_net_worth_usd": 109.16, "agents": {"degen": {
            "online": True, "equity_usd": 24.58, "raw": _degen_raw(15.0, 5.0, mode)}}})

    paper, live = save("paper"), save("live")

    def read(snapshot_id):
        conn = db_utils.get_connection()
        row = conn.execute("SELECT a.equity_usd, p.total_net_worth_usd FROM agent_snapshots a JOIN portfolio_snapshots p "
                           "ON p.id = a.snapshot_id WHERE p.id = ?", (snapshot_id,)).fetchone()
        details = conn.execute("SELECT json_extract(details_json, '$.agents.degen.equity_usd') FROM portfolio_snapshots "
                               "WHERE id = ?", (snapshot_id,)).fetchone()[0]
        conn.close()
        return [round(v, 2) for v in (*row, details)]

    conn = db_utils.get_connection()
    conn.execute("PRAGMA user_version = 0")  # database from before the fix
    conn.close()
    db_utils.init_db()
    db_utils.init_db()
    assert read(live) == [20.0, 104.58, 20.0]
    assert read(paper) == [24.58, 109.16, 24.58]
