import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import trading_agent as agent

GOOD = '{"operation": "close", "symbol": "ETH"}'


def reply(text):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason="stop")])


@pytest.mark.parametrize("first", [TimeoutError("nessuna risposta"), reply(""), reply("non e' JSON")])
def test_switches_to_openrouter(monkeypatch, first):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k1")
    monkeypatch.setenv("GEMINI_API_KEY", "k2")
    monkeypatch.setattr(agent.time, "sleep", lambda s: None)
    replies, asked = iter([first, reply(GOOD)]), []

    def chat(provider, messages, **kwargs):
        asked.append(provider.name)
        answer = next(replies)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(agent.llm_providers, "chat", chat)
    assert agent.previsione_trading_agent("x", max_attempts=1)["operation"] == "close"
    assert asked == ["Gemini", "OpenRouter"]
