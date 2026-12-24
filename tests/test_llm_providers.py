import importlib.util
from pathlib import Path

import pytest

AGENTS = Path(__file__).resolve().parent.parent / "agents"
SOURCE = AGENTS / "coordinator" / "llm_providers.py"
spec = importlib.util.spec_from_file_location("llm_providers", SOURCE)
llm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(llm)


def test_every_agent_has_the_same_copy():
    copies = list(AGENTS.glob("*/llm_providers.py"))
    assert len(copies) == 7
    assert {c.read_bytes() for c in copies} == {SOURCE.read_bytes()}


@pytest.mark.parametrize("openrouter, gemini, names", [
    ("a", "b", ["OpenRouter", "Gemini"]), ("a", "", ["OpenRouter"]), ("", " b ", ["Gemini"]), ("", "", [])])
def test_active_providers_are_those_with_a_key(monkeypatch, openrouter, gemini, names):
    monkeypatch.setenv("OPENROUTER_API_KEY", openrouter)
    monkeypatch.setenv("GEMINI_API_KEY", gemini)
    assert [p.name for p in llm.get_providers()] == names
