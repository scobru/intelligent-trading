"""SynFutures sospeso (exploit 21/12/2026): nessun deposito o apertura, ritiri e chiusure attivi."""
import os
import subprocess
import sys
from unittest.mock import MagicMock

import pytest

import config
from base_client import BaseChainError, BaseClient
from synfutures_trader import SynFuturesTrader

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def trader(monkeypatch):
    monkeypatch.setattr(config, "SYNFUTURES_ENABLED", False)
    t = SynFuturesTrader.__new__(SynFuturesTrader)
    t.client = MagicMock()
    t._make_request = MagicMock(return_value={"txHash": "0x1"})
    t.get_tradable_markets = MagicMock(return_value={"BTC": "BTC-USDC-LINK"})
    t.normalize_symbol = MagicMock(return_value="BTC-USDC-LINK")
    t._forget_position_meta = MagicMock()
    return t


def test_env_cannot_reenable_deposits():
    out = subprocess.run([sys.executable, "-c", "import config; print(config.SYNFUTURES_ENABLED, config.AUTO_DEPOSIT_GATE)"],
                         cwd=ROOT, env={**os.environ, "AUTO_DEPOSIT_GATE": "true", "SYNFUTURES_ENABLED": "true"},
                         capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["False", "False"]


def test_deposit_blocked_before_any_call(trader):
    with pytest.raises(RuntimeError, match="SynFutures sospeso"):
        trader.deposit_usdc(23.0)
    trader._make_request.assert_not_called()
    trader.client.deposit_to_gate.assert_not_called()
    with pytest.raises(BaseChainError, match="SynFutures sospeso"):
        BaseClient.deposit_to_gate(MagicMock(), config.USDC, 23.0)


def test_open_rejected_close_and_withdraw_allowed(trader):
    order = {"operation": "open", "symbol": "BTC", "direction": "long",
             "target_portion_of_balance": 0.5, "leverage": 2, "reason": "test"}
    assert trader.execute_signal(order)["status"] == "rejected"
    trader._make_request.assert_not_called()

    trader.execute_signal({**order, "operation": "close", "force": True})
    assert trader._make_request.call_args.args[1] == "/order/close"
    trader.withdraw_usdc(23.0)
    assert trader._make_request.call_args.args[1] == "/gate/withdraw"
