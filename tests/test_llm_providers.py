import importlib.util
import time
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
    ("a", "b", ["Gemini", "OpenRouter"]), ("a", "", ["OpenRouter"]), ("", " b ", ["Gemini"]), ("", "", [])])
def test_active_providers_are_those_with_a_key(monkeypatch, openrouter, gemini, names):
    monkeypatch.setenv("OPENROUTER_API_KEY", openrouter)
    monkeypatch.setenv("GEMINI_API_KEY", gemini)
    assert [p.name for p in llm.get_providers()] == names


def test_deadline_stops_waiting_for_a_slow_answer(monkeypatch):
    assert llm.with_deadline(lambda: "ok") == "ok"
    with pytest.raises(ZeroDivisionError):
        llm.with_deadline(lambda: 1 / 0)
    monkeypatch.setattr(llm, "DEADLINE_SECONDS", 0.05)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        llm.with_deadline(lambda: time.sleep(2))
    assert time.monotonic() - started < 1
