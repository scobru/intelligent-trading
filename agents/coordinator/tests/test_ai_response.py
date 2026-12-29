import json
from unittest.mock import MagicMock

import pytest

from ai_strategist import AiStrategist, parse_strategy_json
from llm_providers import Provider

GOOD = {"market_briefing": "Mercato in panico, capitale protetto.", "best_strategy": "dca",
        "worst_strategy": "perp", "reallocation_rationale": "Il DCA compra a sconto.", "suggested_actions": []}
PLACEHOLDER = dict(GOOD, market_briefing="Breve sintesi macro e di portafoglio in italiano (max 250 caratteri)",
                   reallocation_rationale="Perché spostare capitale (max 200 caratteri)")
G = json.dumps(GOOD)


@pytest.mark.parametrize("text", [
    G, f"```json\n{G}\n```", G + "\n}", f"{G}\nSpero sia utile {{ciao}}",
    f"The user wants me to act as CIO {{...}}. {G}", f"{json.dumps(PLACEHOLDER)}\n{G}"])
def test_finds_the_real_answer(text):
    assert parse_strategy_json(text) == GOOD


@pytest.mark.parametrize("text", [
    "The user wants me to act as CIO", json.dumps(PLACEHOLDER), G[:60],
    json.dumps(dict(GOOD, market_briefing="...", reallocation_rationale="..."))])
def test_rejects_unusable_answers(text):
    with pytest.raises(ValueError):
        parse_strategy_json(text)


def reply(**message):
    return MagicMock(status_code=200, json=lambda: {"choices": [{"message": message}]})


OPENROUTER = Provider("OpenRouter", "https://or", "k1", "m1", {"temperature": 0.2})
GEMINI = Provider("Gemini", "https://gem", "k2", "m2", {"reasoning_effort": "low"})


def strategist(monkeypatch, providers, replies):
    s = AiStrategist()
    s.providers = providers
    post = MagicMock(side_effect=replies)
    monkeypatch.setattr("ai_strategist.requests.post", post)
    return s, post


def test_retries_once_then_gives_up_and_ignores_reasoning(monkeypatch):
    s, post = strategist(monkeypatch, [OPENROUTER], [reply(content=None, reasoning=G), reply(content=G)])
    assert s._call_llm("x") == (GOOD, OPENROUTER)
    post.side_effect = [reply(content="boh"), reply(content="boh")]
    assert s._call_llm("x") is None and post.call_count == 4


@pytest.mark.parametrize("first", [TimeoutError("Read timed out"), reply(content=""), reply(content="boh")])
def test_switches_to_openrouter(monkeypatch, first):
    # Even when Gemini alone used up the whole retry budget
    monkeypatch.setattr("ai_strategist.RETRY_BUDGET_SECONDS", -1)
    s, post = strategist(monkeypatch, [GEMINI, OPENROUTER], [first, reply(content=G)])
    assert s._call_llm("x") == (GOOD, OPENROUTER)
    gemini, openrouter = post.call_args_list
    assert gemini.args[0] == "https://gem/chat/completions"
    assert gemini.kwargs["headers"]["Authorization"] == "Bearer k2"
    assert gemini.kwargs["json"]["model"] == "m2" and "temperature" not in gemini.kwargs["json"]
    assert openrouter.args[0] == "https://or/chat/completions"
    assert openrouter.kwargs["headers"]["Authorization"] == "Bearer k1"


def test_report_names_the_provider_that_answered(monkeypatch):
    s, _ = strategist(monkeypatch, [GEMINI, OPENROUTER], [reply(content=""), reply(content=G)])
    result = s.analyze_and_optimize({"regime": "BALANCED"}, {})
    assert (result["source"], result["ai_engine"]) == ("openrouter_ai", "OpenRouter (m1)")


def test_http_error_is_logged_with_its_details(monkeypatch, caplog):
    refused = MagicMock(status_code=429, text='{"message": "Quota exceeded",' + " " * 300 + '"quotaId": "PerDay"}')
    s, _ = strategist(monkeypatch, [GEMINI, OPENROUTER], [refused, reply(content=G)])
    assert s._call_llm("x") == (GOOD, OPENROUTER)
    assert "HTTP 429" in caplog.text and "PerDay" in caplog.text


def test_local_model_only_writes_the_briefing(monkeypatch):
    # GOOD names dca/perp and has a rationale: from the local model none of that may count
    monkeypatch.setattr("ai_strategist.config.LOCAL_LLM_URL", "http://lfm3:8080/v1")
    down = [TimeoutError()] * 2
    rules = strategist(monkeypatch, [GEMINI], down + [TimeoutError()])[0].analyze_and_optimize({"regime": "BALANCED"}, {})
    s, post = strategist(monkeypatch, [GEMINI], down + [reply(content="Mercato in panico, portafoglio in calo.")])
    result = s.analyze_and_optimize({"regime": "BALANCED"}, {})
    assert post.call_args.args[0] == "http://lfm3:8080/v1/chat/completions"
    assert result["market_briefing"] == "Mercato in panico, portafoglio in calo."
    assert (rules["source"], result["source"]) == ("deterministic", "local_ai")
    for key in ("best_strategy", "worst_strategy", "rationale", "suggested_actions", "dynamic_weights"):
        assert result[key] == rules[key]


def test_local_model_is_not_asked_when_the_cloud_answers(monkeypatch):
    monkeypatch.setattr("ai_strategist.config.LOCAL_LLM_URL", "http://lfm3:8080/v1")
    s, post = strategist(monkeypatch, [GEMINI], [reply(content=G)])
    assert s.analyze_and_optimize({"regime": "BALANCED"}, {})["source"] == "gemini_ai"
    assert post.call_count == 1


@pytest.mark.parametrize("text", ["", "ok", "<think>Il mercato sembra debole e"])
def test_unusable_local_text_falls_back_to_the_rules(monkeypatch, text):
    monkeypatch.setattr("ai_strategist.config.LOCAL_LLM_URL", "http://lfm3:8080/v1")
    s, _ = strategist(monkeypatch, [], [reply(content=text)])
    assert s.analyze_and_optimize({"regime": "BALANCED"}, {})["source"] == "deterministic"
