import json
from unittest.mock import MagicMock

import pytest

import config
import db_utils
import strategy_chat as chat
from capital_allocator import CapitalAllocator
from llm_providers import Provider

ASSETS = ["USDC", "CBBTC", "WETH", "LINK"]


def bots(**dca):
    st = {aid: {"name": aid, "online": True, "equity_usd": 0.0, "balance_usd": 0.0, "positions_count": 0, "raw": {}}
          for aid in config.AGENTS}
    st["dca"].update(equity_usd=75.0, positions_count=2, raw={
        "available_assets": ASSETS, "portfolio": {"assets": {"LINK": {"value_usd": 9.0}}}, **dca})
    st["perp"].update(equity_usd=25.0, positions_count=1, raw={"tradable_sides": {"BTC": ["long"], "ETH": ["long"]}})
    return st


@pytest.fixture
def coord(monkeypatch):
    c = MagicMock(capital_allocator=CapitalAllocator())
    c.agent_client.get_all_statuses.return_value = bots()
    c.agent_client.get_agent_status.side_effect = lambda aid: bots()[aid]
    c.agent_client.set_dca_weights.return_value = {"status": "success"}
    monkeypatch.setattr(config, "LLM_PROVIDERS", [Provider("Gemini", "https://g", "k", "m", {}),
                                                  Provider("OpenRouter", "https://o", "k", "m", {})])
    return c


def llm(monkeypatch, *contents):
    post = MagicMock(side_effect=[
        MagicMock(status_code=200, json=lambda c=c: {"choices": [{"message": {"content": c}}]}) for c in contents])
    monkeypatch.setattr(chat.requests, "post", post)
    return post


ASK = [{"role": "user", "content": "togliamo LINK dal DCA?"}]


def test_a_proposal_changes_nothing_until_confirmed(coord, monkeypatch):
    # LINK left out, percentages instead of fractions, first provider unusable
    post = llm(monkeypatch, "boh", json.dumps({"reply": "Ok", "action": {
        "type": "dca_weights", "weights": {"WETH": 50, "CBBTC": 30, "USDC": 20}}}))
    out = chat.answer(ASK, coord)
    assert post.call_count == 2
    assert out["proposal"]["action"]["weights"] == {"USDC": 0.2, "CBBTC": 0.3, "WETH": 0.5, "LINK": 0.0}
    assert "LINK ($9.00)" in out["proposal"]["details"][0]
    coord.agent_client.set_dca_weights.assert_not_called()

    chat.apply(out["proposal"]["action"], coord)
    coord.agent_client.set_dca_weights.assert_called_once_with(out["proposal"]["action"]["weights"])


def test_the_model_sees_which_directions_are_open(coord, monkeypatch):
    post = llm(monkeypatch, '{"reply": "Short non disponibili", "action": null}')
    assert chat.answer(ASK, coord)["proposal"] is None
    system = post.call_args.kwargs["json"]["messages"][0]["content"]
    assert '"direzioni_disponibili": {"BTC": ["long"], "ETH": ["long"]}' in system


@pytest.mark.parametrize("action", [
    {"type": "dca_weights", "weights": {"PEPE": 1.0}},
    {"type": "dca_weights", "weights": {"WETH": 0.5}},
    {"type": "dca_weights", "weights": {"WETH": 1.5, "USDC": -0.5}},
    {"type": "dca_weights", "weights": {"WETH": float("nan"), "USDC": 1}},
    {"type": "strategy_weights", "weights": {"binance": 1.0}},
    {"type": "pause", "agent": "../../x"},
    {"type": "transfer", "to": "0x0"}, "pause", None])
def test_refuses_anything_else(coord, action):
    with pytest.raises(chat.ChatError):
        chat.apply(action, coord)
    coord.agent_client.set_dca_weights.assert_not_called()
    assert db_utils.get_manual_weights() is None


def test_bad_proposal_is_reported_in_the_reply(coord, monkeypatch):
    llm(monkeypatch, json.dumps({"reply": "Aggiungo PEPE", "action": {"type": "dca_weights", "weights": {"PEPE": 1}}}))
    out = chat.answer(ASK, coord)
    assert out["proposal"] is None and "PEPE" in out["reply"] and "non è applicabile" in out["reply"]


def test_refused_by_the_bot_is_an_error(coord):
    coord.agent_client.set_dca_weights.return_value = {"status": "error", "message": "HTTP 403"}
    with pytest.raises(chat.ChatError, match="403"):
        chat.apply({"type": "dca_auto"}, coord)


def test_strategy_weights_preview_apply_and_undo(coord, monkeypatch):
    monkeypatch.setattr(config, "AUTO_REBALANCE", True)
    raw = {"type": "strategy_weights", "weights": {"dca": 1}}
    text = " ".join(chat.describe(raw, bots(), {"regime": "BEAR_PANIC"}, coord.capital_allocator)["details"])
    assert "Sposta $25.00 da PERP a DCA" in text and "posizioni aperte di PERP" in text
    chat.apply(raw, coord)
    assert db_utils.get_manual_weights()["dca"] == 1 and db_utils.get_manual_weights()["perp"] == 0
    db_utils.reset_stats()
    assert db_utils.get_manual_weights()
    chat.apply({"type": "strategy_auto"}, coord)
    assert db_utils.get_manual_weights() is None


def test_preview_tells_when_a_safety_rule_changes_the_request(coord):
    raw = {"type": "strategy_weights", "weights": {"dca": 0.5, "degen": 0.5}}
    details = chat.describe(raw, bots(), {"regime": "BEAR_PANIC"}, coord.capital_allocator)["details"]
    assert "diventa: DCA 100%" in details[0]


def test_manual_weights_skip_the_perp_boost_and_never_empty_every_bot():
    plan = CapitalAllocator().compute_allocation_plan
    zero = {aid: 0.0 for aid in config.AGENTS}
    auto = {"dca": 1.0, **{a: 0.0 for a in config.AGENTS if a != "dca"}}
    assert plan("BALANCED", bots(), dynamic_weights=auto)["allocations"]["perp"]["target_pct"] == 0.2
    assert plan("BALANCED", bots(), manual_weights=auto)["allocations"]["perp"]["target_pct"] == 0
    # Only degen chosen, then panic: automatic weights instead of 0% everywhere
    panic = plan("BEAR_PANIC", bots(), manual_weights={**zero, "degen": 1.0})
    assert sum(a["target_pct"] for a in panic["allocations"].values()) == pytest.approx(1)


def test_surplus_never_goes_to_a_bot_the_user_set_to_zero():
    st = bots()
    st["dca"].update(equity_usd=0.0, positions_count=0)
    st["perp"].update(equity_usd=90.0)
    st["degen"].update(equity_usd=10.0, positions_count=1)
    weights = {**{aid: 0.0 for aid in config.AGENTS}, "perp": 0.5, "degen": 0.5}
    actions = CapitalAllocator().compute_allocation_plan("BALANCED", st, manual_weights=weights)["actions"]
    assert [(a["from_agent"], a["to_agent"]) for a in actions] == [("perp", "degen")]


def test_a_retired_bot_is_not_funded(monkeypatch):
    db_utils.set_manual_weights({"dca": 0.6, "neutral": 0.4})
    assert db_utils.get_manual_weights() == {"dca": 0.6}
    db_utils.set_manual_weights({"neutral": 1.0})
    assert db_utils.get_manual_weights() is None
