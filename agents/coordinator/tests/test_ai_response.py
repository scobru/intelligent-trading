import json
from unittest.mock import MagicMock

import pytest

from ai_strategist import AiStrategist, parse_strategy_json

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


def test_retries_once_then_gives_up_and_ignores_reasoning(monkeypatch):
    s = AiStrategist()
    s.api_key = "k"
    post = MagicMock(side_effect=[reply(content=None, reasoning=G), reply(content=G)])
    monkeypatch.setattr("ai_strategist.requests.post", post)
    assert s._call_openrouter("x") == GOOD
    post.side_effect = [reply(content="boh"), reply(content="boh")]
    assert s._call_openrouter("x") is None and post.call_count == 4
