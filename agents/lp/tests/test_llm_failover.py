import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import lp_agent
from llm_providers import Provider


def reply(text):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


@pytest.mark.parametrize("first", [TimeoutError("nessuna risposta"), reply(""), reply('{"action": "boh"}')])
def test_switches_to_openrouter(monkeypatch, first):
    manager = MagicMock()
    manager.plan_action.return_value = {"operation": "hold", "reason": "regole"}
    agent = lp_agent.LpAgent(manager)
    agent.providers = [Provider(n, "", "k", "m", {}) for n in ("Gemini", "OpenRouter")]
    chat = MagicMock(side_effect=[first, reply('{"action": "collect_fees"}')])
    monkeypatch.setattr(lp_agent.llm_providers, "chat", chat)
    assert agent.decide({})["operation"] == "collect_fees"
    assert [c.args[0].name for c in chat.call_args_list] == ["Gemini", "OpenRouter"]
