import json

import config
from agent_client import AgentClient
from treasury import Treasury


def _ledger(treasury_usdc, allocs):
    with open(config.PAPER_ACCOUNT_FILE, "w", encoding="utf-8") as fh:
        json.dump({"treasury_usdc": treasury_usdc, "virtual_allocations": allocs}, fh)


def _read():
    with open(config.PAPER_ACCOUNT_FILE, encoding="utf-8") as fh:
        return json.load(fh)


def test_paper_transfer_moves_only_what_sender_has(monkeypatch):
    monkeypatch.setattr(config, "PAPER_TRADING", True)
    _ledger(100.0, {"lp": 1500.0, "degen": 300.0})
    t = Treasury()
    status = {"degen": {"wallet": "0x1"}, "lp": {"wallet": "0x2"}}
    # allocator asks for more than lp holds: before the fix degen got +10600 out of nothing
    t.execute_rebalance_action({"action": "X", "from_agent": "lp", "to_agent": "degen", "amount_usd": 10600.0}, status)
    st = _read()
    assert st["virtual_allocations"] == {"lp": 0.0, "degen": 1800.0}
    t.execute_rebalance_action({"action": "X", "from_agent": "master_treasury", "to_agent": "lp", "amount_usd": 500.0}, status)
    st = _read()
    assert st["treasury_usdc"] == 0.0 and st["virtual_allocations"]["lp"] == 100.0
    total = st["treasury_usdc"] + sum(st["virtual_allocations"].values())
    assert total == 1900.0  # conserved


def test_agent_equity_is_its_allocation_times_paper_return(monkeypatch):
    monkeypatch.setattr(config, "PAPER_TRADING", True)
    _ledger(0.0, {"perp": 700.0})
    res = {"id": "perp", "equity_usd": 11000.0, "balance_usd": 5000.0}
    AgentClient._apply_paper_ledger(res, {"initial_usdc": 10000.0})
    assert res["equity_usd"] == 770.0  # +10% on 700
    assert res["balance_usd"] == 350.0
    res = {"id": "degen", "equity_usd": 10000.0, "balance_usd": 10000.0}
    AgentClient._apply_paper_ledger(res, {"initial_usdc": 10000.0})
    assert res["equity_usd"] == 0.0  # not funded by the coordinator


def test_live_mode_is_untouched(monkeypatch):
    monkeypatch.setattr(config, "PAPER_TRADING", False)
    _ledger(0.0, {"perp": 700.0})
    res = {"id": "perp", "equity_usd": 11000.0, "balance_usd": 5000.0}
    AgentClient._apply_paper_ledger(res, {"initial_usdc": 10000.0})
    assert res["equity_usd"] == 11000.0


def test_initial_ledger_splits_starting_capital(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "PAPER_TRADING", True)
    monkeypatch.setattr(config, "PAPER_START_USDC", 10000.0)
    monkeypatch.setattr(config, "AGENTS", {"lp": {}, "degen": {}})
    Treasury()
    st = _read()
    assert st["virtual_allocations"] == {"lp": 1500.0, "degen": 300.0}
    assert st["treasury_usdc"] + sum(st["virtual_allocations"].values()) == 10000.0


def test_reconciles_removed_strategies_back_to_treasury(monkeypatch):
    monkeypatch.setattr(config, "PAPER_TRADING", True)
    monkeypatch.setattr(config, "AGENTS", {"dca": {}, "degen": {}, "perp": {}})
    _ledger(5000.0, {"lp": 1500.0, "dca": 2500.0, "degen": 300.0, "perp": 700.0})
    t = Treasury()
    st = t.get_paper_state()
    assert "lp" not in st["virtual_allocations"]
    assert st["treasury_usdc"] == 6500.0
    assert st["treasury_usdc"] + sum(st["virtual_allocations"].values()) == 10000.0


def test_paper_ledger_accepts_initial_usd_key(monkeypatch):
    monkeypatch.setattr(config, "PAPER_TRADING", True)
    _ledger(0.0, {"perp": 700.0})
    res = {"id": "perp", "equity_usd": 11000.0, "balance_usd": 5000.0}
    AgentClient._apply_paper_ledger(res, {"initial_usd": 10000.0})
    assert res["equity_usd"] == 770.0
    assert res["balance_usd"] == 350.0
    assert res["paper_allocation_usd"] == 700.0


def test_degen_paper_equity_excludes_virtual_eth(monkeypatch):
    monkeypatch.setattr(config, "PAPER_TRADING", True)
    _ledger(0.0, {"degen": 1000.0})
    client = AgentClient()
    res = {"id": "degen", "wallet": "0x1", "positions": [], "positions_count": 0}
    raw = {
        "meta": {"mode": "paper", "paper": {"initial_usd": 10000.0}},
        "usdc_balance": 6000.0,
        "tokens_value_usd": 4000.0,
        "eth_balance": 0.05,
        "total_value": 10085.0,
        "positions": [],
    }
    client._extract_metrics(res, raw, "degen")
    assert res["equity_usd"] == 1000.0
    assert res["balance_usd"] == 600.0


def test_transfers_convert_dollars_at_the_agents_book_return(monkeypatch):
    monkeypatch.setattr(config, "PAPER_TRADING", True)
    _ledger(0.0, {"dca": 1000.0, "degen": 0.0})
    t = Treasury()
    # degen's book is 3x its start: before, $300 sent to it showed as $900
    status = {"dca": {"wallet": "0x1", "paper_return": 1.0}, "degen": {"wallet": "0x2", "paper_return": 3.0}}
    t.execute_rebalance_action({"action": "X", "from_agent": "dca", "to_agent": "degen", "amount_usd": 300.0}, status)
    units = _read()["virtual_allocations"]["degen"]
    res = {"id": "degen", "equity_usd": 30000.0, "balance_usd": 0.0}  # raw book: 3x of 10000
    AgentClient._apply_paper_ledger(res, {"initial_usdc": 10000.0})
    assert res["equity_usd"] == 300.0 and res["paper_return"] == 3.0
    # sweeping it back takes all its units and returns exactly $300; return remembered at 0 alloc
    t.execute_rebalance_action({"action": "X", "from_agent": "degen", "to_agent": "dca", "amount_usd": 5000.0},
                               {"dca": {"wallet": "0x1"}, "degen": {"wallet": "0x2"}})
    st = _read()
    assert units == 100.0 and st["virtual_allocations"] == {"dca": 1000.0, "degen": 0.0}
