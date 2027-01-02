import importlib

import pytest

import config

VARS = ("COORDINATOR_RISK_LEVEL", "MAX_PORTFOLIO_DRAWDOWN_24H_PCT", "MAX_PERFORMANCE_WEIGHT_SHIFT",
        "SMALL_CAPITAL_PERP_MIN_WEIGHT", "SMALL_CAPITAL_PERP_MAX_WEIGHT", "STRATEGIES")


@pytest.fixture
def load():
    with pytest.MonkeyPatch.context() as mp:
        def _load(**env):
            for name in VARS:
                mp.delenv(name, raising=False)
            for name, value in env.items():
                mp.setenv(name, value)
            return importlib.reload(config)
        yield _load
    importlib.reload(config)


def _speculative(weights):
    return weights.get("degen", 0) + weights.get("perp", 0)


def test_medium_is_the_default_and_keeps_previous_values(load):
    for env in ({}, {"COORDINATOR_RISK_LEVEL": ""}, {"COORDINATOR_RISK_LEVEL": "estremo"}):
        c = load(**env)
        assert c.RISK_LEVEL == "medium"
        assert c.MAX_PORTFOLIO_DRAWDOWN_24H_PCT == 8.0
        assert c.MAX_PERFORMANCE_WEIGHT_SHIFT == 0.10
        assert (c.SMALL_CAPITAL_PERP_MIN_WEIGHT, c.SMALL_CAPITAL_PERP_MAX_WEIGHT) == (0.20, 0.40)
        assert c.REGIME_TARGET_WEIGHTS["BALANCED"] == {
            "degen": 0.41, "dca": 0.29, "lp": 0.18, "perp": 0.12, "yield": 0.0}


@pytest.mark.parametrize("strategies", ["", "coordinator,dca,perp,degen", "coordinator,degen,perp"])
def test_levels_scale_speculative_weights(load, strategies):
    weights = {level: dict(load(COORDINATOR_RISK_LEVEL=level, STRATEGIES=strategies).REGIME_TARGET_WEIGHTS)
               for level in ("low", "medium", "high")}
    for regime, medium in weights["medium"].items():
        low, high = weights["low"][regime], weights["high"][regime]
        for w in (low, high):
            assert abs(sum(w.values()) - 1.0) < 0.001
        if "dca" in medium:
            assert _speculative(low) < _speculative(medium) < _speculative(high)


def test_levels_set_breaker_and_explicit_variable_wins(load):
    assert load(COORDINATOR_RISK_LEVEL=" LOW ").MAX_PORTFOLIO_DRAWDOWN_24H_PCT == 5.0
    assert load(COORDINATOR_RISK_LEVEL="high").MAX_PORTFOLIO_DRAWDOWN_24H_PCT == 12.0
    c = load(COORDINATOR_RISK_LEVEL="high", MAX_PORTFOLIO_DRAWDOWN_24H_PCT="9")
    assert c.MAX_PORTFOLIO_DRAWDOWN_24H_PCT == 9.0
    assert c.MAX_PERFORMANCE_WEIGHT_SHIFT == 0.15
