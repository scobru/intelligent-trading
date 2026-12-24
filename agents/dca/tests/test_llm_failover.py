import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import dca_agent


def reply(text):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


@pytest.fixture
def chat(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k1")
    monkeypatch.setenv("GEMINI_API_KEY", "k2")
    mock = MagicMock()
    monkeypatch.setattr(dca_agent.llm_providers, "chat", mock)
    return mock


@pytest.mark.parametrize("first", [TimeoutError("nessuna risposta"), reply(""), reply("[]")])
def test_decision_switches_to_openrouter(chat, first):
    chat.side_effect = [first, reply('{"operation": "DCA"}')]
    assert dca_agent.decide_action("x")["operation"] == "dca"
    assert [c.args[0].name for c in chat.call_args_list] == ["Gemini", "OpenRouter"]


def test_weights_switch_to_openrouter_when_missing(chat):
    chat.side_effect = [reply('{"rationale": "boh"}'), reply('{"target_weights": {"CBBTC": 0.3, "WETH": 0.3}}')]
    result = dca_agent.recalibrate_weights_ai({}, {"value": 50}, {})
    assert result["source"].startswith("openrouter_ai")
    assert sum(result["target_weights"].values()) == pytest.approx(1, abs=0.001)


def test_fallback_when_nobody_answers(chat):
    chat.side_effect = TimeoutError("nessuna risposta")
    assert dca_agent.decide_action("x", {"operation": "rebalance"}) == {"operation": "rebalance"}
    assert dca_agent.recalibrate_weights_ai({}, {"value": 50}, {})["source"] == "quantitative_fallback"
