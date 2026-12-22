"""Trader Veranta con i modelli veri dell'SDK e API finte: nessuna chiamata di rete."""
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from veranta_sdk.account.models import UserData
from veranta_sdk.markets.models import TradingSnapshot

import config
from paper import PaperVerantaTrader
from veranta_trader import VerantaTrader

WALLET = "0x1111111111111111111111111111111111111111"
PRICES = {0: 2000.0, 1: 100000.0}


def pair(index, coin, **extra):
    return {"index": index, "from": coin, "to": "USD", "minLevPosUSDC": 100, "closeFeeP": 0.045,
            "leverages": {"minLeverage": 2, "maxLeverage": 100}, "pairOI": 0, "pairMaxOI": 1e7,
            "maxWalletOI": 1e6, "groupIndex": 0, **extra}


def position(index=0, buy=True, open_price=2000, collateral=20, leverage=5):
    return {"trader": WALLET, "pairIndex": index, "index": 0, "buy": buy, "collateral": str(collateral * 10**6),
            "leverage": str(leverage * 10**10), "openPrice": str(open_price * 10**10),
            "sl": str(1960 * 10**10), "openedAt": 1766000000}


@pytest.fixture
def make(monkeypatch):
    monkeypatch.setattr(config, "VERANTA_PRIVATE_KEY", "0xkey")
    monkeypatch.setattr(config, "MAX_LEVERAGE", 5.0)

    def _make(usdc=23.25, positions=(), gate=0.0, allowance=1000.0, pairs=None):
        snap = TradingSnapshot.model_validate({
            "pairInfos": {str(p["index"]): p for p in (pairs or [pair(0, "ETH"), pair(1, "BTC")])},
            "groupInfo": {"0": {"groupMaxOI": 1e8, "groupOI": 0}}, "maxOpenInterest": 1e8, "maxTradesPerPair": 40})
        client = MagicMock(address=WALLET)
        client.balance_of_float.return_value = usdc
        client.gate_balance_of_float.return_value = gate
        client.eth_balance.return_value = 0.01
        v = MagicMock()
        v.markets.snapshot.return_value = snap
        v.markets.pairs.return_value = snap.pairs
        v.markets.pair.side_effect = lambda ref: snap.pairs[ref] if isinstance(ref, int) else snap.pair_by_symbol(ref)
        v.markets.price.side_effect = lambda ref: PRICES[ref]
        v.account.positions.return_value = UserData.model_validate({"positions": list(positions)})
        v.account.allowance.return_value = {"allowanceUsdc": allowance}
        v.trade.market_open.return_value = SimpleNamespace(tx_hash="0xopen", order_id=7)
        v.trade.market_close.return_value = SimpleNamespace(tx_hash="0xclose", order_id=8)
        return VerantaTrader(client=client, veranta=v)
    return _make


def order(**kw):
    return {"operation": "open", "symbol": "ETH", "direction": "long", "target_portion_of_balance": 0.5,
            "leverage": 3, "stop_loss_percent": 2, "reason": "t", **kw}


@pytest.mark.parametrize("direction,stop", [("long", 1960.0), ("short", 2040.0)])
def test_open_reaches_minimum_and_sets_onchain_stop(make, direction, stop):
    t = make()
    res = t.execute_signal(order(direction=direction))
    assert res["status"] == "filled", res
    args, kw = t.veranta.trade.market_open.call_args
    assert args == (0, direction)
    assert (kw["collateral"], kw["leverage"]) == (20.0, 5.0)  # $100 di nozionale con $23.25
    assert kw["stop_loss"] == pytest.approx(stop)


@pytest.mark.parametrize("kwargs,text", [
    ({"usdc": 19.0}, "USDC insufficienti"),
    ({"allowance": 5.0}, "non approvati"),
    ({"positions": [position()]}, "gia' aperta"),
    ({"pairs": [pair(0, "ETH", additionalPairParams2={"closeOnlyMode": True})]}, "close-only"),
])
def test_open_rejected_without_sending(make, kwargs, text):
    t = make(**kwargs)
    res = t.execute_signal(order())
    assert res["status"] == "rejected" and text in res["message"]
    t.veranta.trade.market_open.assert_not_called()


def test_open_needs_api_key_and_valid_delegation(make, monkeypatch):
    t = make()
    t.veranta.account.verify_delegation.side_effect = RuntimeError("expired")
    assert t.execute_signal(order()) == {"status": "error", "message": "expired"}
    monkeypatch.setattr(config, "VERANTA_PRIVATE_KEY", "")
    assert "VERANTA_PRIVATE_KEY" in t.execute_signal(order())["message"]
    t.veranta.trade.market_open.assert_not_called()


def test_size_order_keeps_model_choice_and_caps_leverage(make):
    info = make().veranta.markets.pair(0)
    assert VerantaTrader.size_order(1000, 0.2, 3, info) == (200.0, 3)
    assert VerantaTrader.size_order(1000, 0.2, 50, info) == (200.0, 5.0)
    assert VerantaTrader.size_order(100, 0.3, 2, info) == (30.0, 3.4)  # alza prima la leva
    assert VerantaTrader.size_order(0, 1, 5, info) is None


def test_status_pnl_and_total_include_stuck_synfutures_funds(make):
    st = make(usdc=3.0, positions=[position(open_price=1900)], gate=23.25).get_account_status()
    pos = st["open_positions"][0]
    assert (pos["symbol"], pos["side"], pos["margin_usd"], pos["stop_loss_price"]) == ("ETH", "long", 20.0, 1960.0)
    assert pos["pnl_usd"] == pytest.approx(100 / 1900 * 100 - 0.045, abs=1e-3)
    assert st["balance_usd"] == 3.0
    assert st["total_value_usd"] == pytest.approx(3 + 23.25 + 20 + pos["pnl_usd"], abs=0.01)


def test_close_skips_tiny_pnl_unless_forced(make):
    t = make(positions=[position()])
    assert t.execute_signal(order(operation="close"))["status"] == "hold"
    t.veranta.trade.market_close.assert_not_called()
    assert t.execute_signal(order(operation="close", force=True))["tx_hashes"] == ["0xclose"]
    assert t.veranta.trade.market_close.call_args.kwargs["collateral_to_close"] == 20
    assert t.execute_signal(order(operation="close", symbol="BTC"))["status"] == "rejected"


def test_release_withdraws_old_gate_and_closes_only_if_needed(make):
    t = make(usdc=30.0, positions=[position()], gate=23.25)
    res = t.release_funds(10.0)
    assert res["status"] == "success" and res["withdrawn_usd"] == 23.25
    t.client.withdraw_from_gate.assert_called_once_with(config.USDC, 23.25)
    t.veranta.trade.market_close.assert_not_called()

    t.client.withdraw_from_gate.side_effect = RuntimeError("paused")
    res = t.release_funds(0)
    assert res["status"] == "error" and "SynFutures" in res["message"]
    t.veranta.trade.market_close.assert_called_once()  # il Gate bloccato non impedisce la chiusura


def test_filter_tradable(make):
    assert make().filter_tradable(["btc", "DOGE"]) == ["btc"]


def test_paper_trader_opens_without_wallet(tmp_path):
    from paper import PaperPerpAccount
    t = PaperVerantaTrader(PaperPerpAccount(path=str(tmp_path / "p.json"), start_usdc=1000), price_fn=lambda c: 2000.0)
    assert t.execute_signal(order(symbol="ETH/USD"))["status"] == "paper"
    assert t.get_account_status()["open_positions"][0]["symbol"] == "ETH"
