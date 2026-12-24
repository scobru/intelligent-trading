"""Trader Aave su una chain finta che applica LTV, health factor e fee: nessuna chiamata di rete."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from aave_trader import MAX_UINT256, AaveTrader, max_leverage, parse_reserve_config
from base_client import BaseChainError, BaseClient
from paper import PaperAaveTrader, PaperPerpAccount

WALLET = "0x1111111111111111111111111111111111111111"
USDC, WETH, CBBTC = config.USDC, config.WETH, config.CBBTC
DECIMALS = {USDC: 6, WETH: 18, CBBTC: 8}


def reserve(asset, ltv=0.80, lt=0.83, **extra):
    return {"ltv": ltv, "lt": lt, "active": True, "frozen": False, "paused": False, "borrowing": True,
            "borrow_cap": 1000, "supply_cap": 0, "a_token": "a" + asset, "debt_token": "v" + asset, **extra}


class Chain(AaveTrader):
    """AaveTrader vero; sostituite solo le letture e le scritture on-chain."""

    def __init__(self, usdc=23.25, fee=0.001):
        self.client = self
        self.address = self.account_address = WALLET
        self.prices = {USDC: 1.0, WETH: 2000.0, CBBTC: 80000.0}
        self.bal = {USDC: int(usdc * 1e6)}
        self.reserves = {USDC: reserve(USDC, 0.75, 0.78, borrow_cap=0), WETH: reserve(WETH), CBBTC: reserve(CBBTC)}
        self.supplies, self.fee, self.fail_on, self.calls = {}, fee, None, []

    # client
    def decimals(self, a): return DECIMALS[a]
    def symbol(self, a): return {USDC: "USDC", WETH: "WETH", CBBTC: "cbBTC"}[a]
    def balance_of_float(self, a): return self.bal.get(a, 0) / 10 ** DECIMALS[a]
    def eth_balance(self): return 0.01
    # letture
    def _reserve(self, a): return self.reserves[a]
    def _price(self, a): return self.prices[a]
    def _balance(self, t, owner=None): return self.bal.get(t, 0)
    def _total_supply(self, t): return self.supplies.get(t, 0)

    def _account(self):
        coll = sum(self._usd(a, self.bal.get("a" + a, 0)) for a in DECIMALS)
        weighted = sum(self._usd(a, self.bal.get("a" + a, 0)) * self.reserves[a]["lt"] for a in DECIMALS)
        debt = sum(self._usd(a, self.bal.get("v" + a, 0)) for a in DECIMALS)
        return coll, debt, weighted / debt if debt else float("inf")

    # scritture
    def _move(self, name, asset, **deltas):
        self.calls.append((name, asset))
        if self.fail_on and self.fail_on(self.calls):
            raise BaseChainError("revert")
        new = dict(self.bal)
        for prefix, delta in deltas.items():
            key = asset if prefix == "wallet" else prefix + asset
            new[key] = new.get(key, 0) + delta
            assert new[key] >= 0, f"{name}: saldo negativo"
        self.bal = new

    def _supply(self, a, raw): self._move("supply", a, wallet=-raw, a=raw)

    def _borrow(self, a, raw):
        power = sum(self._usd(x, self.bal.get("a" + x, 0)) * self.reserves[x]["ltv"] for x in DECIMALS)
        assert self._account()[1] + self._usd(a, raw) <= power, "oltre l'LTV"
        self._move("borrow", a, wallet=raw, v=raw)

    def _repay(self, a, raw):
        raw = min(raw, self.bal.get("v" + a, 0))
        self._move("repay", a, wallet=-raw, v=-raw)

    def _withdraw(self, a, raw):
        raw = self.bal["a" + a] if raw == MAX_UINT256 else raw
        self._move("withdraw", a, wallet=raw, a=-raw)
        assert self._account()[2] >= 1, "HF sotto 1 dopo il ritiro"

    def _swap(self, i, o, raw, check_price=False):
        self._move("swap", i, wallet=-raw)
        got = self._raw(o, self._usd(i, raw) * (1 - self.fee))
        self.bal[o] = self.bal.get(o, 0) + got
        return got


@pytest.fixture
def chain(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "CLOSE_MIN_ABS_PNL_USD", 0.5)

    def make(**kw):
        t = Chain(**kw)
        t.state_path, t.lock_path = str(tmp_path / "pos.json"), str(tmp_path / "pos.lock")
        return t
    return make


def order(op="open", coin="ETH", side="long", portion=1.0, leverage=5, stop=2.0, **extra):
    return {"operation": op, "symbol": coin, "direction": side, "target_portion_of_balance": portion,
            "leverage": leverage, "stop_loss_percent": stop, "reason": "t", **extra}


def is_flat(t):
    return not any(v for k, v in t.bal.items() if k != USDC and (k[0] in "av" or t._usd(k, v) >= 0.05))


@pytest.mark.parametrize("coin,side,expected", [("ETH", "long", 2.24), ("BTC", "long", 2.24),
                                                ("ETH", "short", 1.08), ("BTC", "short", 1.08)])
def test_open_then_close_returns_to_usdc(chain, coin, side, expected):
    t = chain()
    res = t.execute_signal(order(coin=coin, side=side))
    assert res["status"] == "filled", res
    assert res["leverage"] == pytest.approx(expected, abs=0.03)
    assert res["health_factor"] >= 1.48
    status = t.get_account_status()
    assert status["open_positions"][0]["side"] == side and status["open_positions"][0]["symbol"] == coin
    assert status["total_value_usd"] == pytest.approx(23.25, abs=0.1)

    # prezzo a favore del 10%: il profitto segue la leva
    t.prices[WETH if coin == "ETH" else CBBTC] *= 1.1 if side == "long" else 0.9
    closed = t.execute_signal(order("close", coin))
    assert closed["status"] == "closed"
    assert closed["pnl_usd"] == pytest.approx(23.25 * expected * 0.1, abs=0.3)
    assert is_flat(t) and not os.path.exists(t.state_path)


def test_short_rejected_while_usdc_is_not_collateral(chain):
    t = chain()
    t.reserves[USDC]["ltv"] = 0.0
    res = t.execute_signal(order(side="short"))
    assert res["status"] == "rejected" and "LTV 0" in res["message"]
    assert t.calls == []
    assert t.tradable_sides() == {"BTC": ["long"], "ETH": ["long"]}
    assert t.execute_signal(order())["status"] == "filled"


def test_full_borrow_cap_blocks_only_that_side(chain):
    t = chain()
    t.supplies["v" + WETH] = 1000 * 10 ** 18
    assert t.tradable_sides() == {"BTC": ["long", "short"], "ETH": ["long"]}


def test_only_one_position_and_free_usdc_stays_out(chain):
    t = chain(usdc=100)
    assert t.execute_signal(order(portion=0.3))["status"] == "filled"
    assert t.balance_of_float(USDC) == pytest.approx(70, abs=0.01)
    assert t.execute_signal(order(coin="BTC"))["status"] == "rejected"


def test_rejections_send_nothing(chain, monkeypatch):
    assert chain(usdc=9).execute_signal(order())["status"] == "rejected"
    assert chain().execute_signal(order(coin="SOL"))["status"] == "rejected"
    t = chain()
    t.eth_balance = lambda: 0.0001
    assert "gas" in t.execute_signal(order())["message"] and t.calls == []
    monkeypatch.setattr(config, "DRY_RUN", True)
    t = chain()
    assert t.execute_signal(order())["status"] == "dry_run" and t.calls == []


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("step", range(1, 9))
def test_failure_at_any_step_goes_back_to_usdc(chain, side, step):
    t = chain()
    t.fail_on = lambda calls: len(calls) == step
    res = t.execute_signal(order(side=side))
    if res["status"] == "filled":
        return  # apertura finita prima di questo passo
    assert res["status"] == "error" and "riportati in USDC" in res["message"], res
    assert is_flat(t) and t.balance_of_float(USDC) > 23.1  # perse solo le fee di swap


def test_failed_unwind_is_reported_and_release_funds_recovers(chain):
    t = chain()
    t.fail_on = lambda calls: len(calls) >= 4
    assert "Libera USDC" in t.execute_signal(order())["message"]
    t.fail_on = None
    assert t.release_funds()["status"] == "success"
    assert is_flat(t)


@pytest.mark.parametrize("side,move,closes", [("long", 0.99, False), ("long", 0.979, True), ("long", 1.05, False),
                                              ("short", 1.01, False), ("short", 1.021, True)])
def test_stop_loss(chain, side, move, closes):
    t = chain()
    t.execute_signal(order(side=side))
    t.prices[WETH] *= move
    assert bool(t.enforce_stops()) is closes
    assert is_flat(t) is closes


@pytest.mark.parametrize("side,crash", [("long", 0.72), ("short", 1.35)])
def test_low_health_factor_closes_even_after_a_gap(chain, side, crash):
    t = chain()
    t.execute_signal(order(side=side, stop=90))
    t.prices[WETH] *= crash
    assert 1 < t._account()[2] < 1.15
    assert "health factor" in t.enforce_stops()["reason"]
    assert is_flat(t)


def test_lost_state_file_keeps_a_stop(chain):
    t = chain()
    t.execute_signal(order())
    os.remove(t.state_path)
    assert t.get_account_status()["open_positions"][0]["stop_loss_percent"] == config.DEFAULT_STOP_LOSS_PERCENT
    t.prices[WETH] *= 0.97
    assert t.enforce_stops()


def test_small_pnl_close_is_skipped_unless_forced(chain):
    t = chain()
    t.execute_signal(order())
    assert t.execute_signal(order("close"))["status"] == "hold"
    assert t.execute_signal(order("close", force=True))["status"] == "closed"


def test_release_funds_keeps_position_when_wallet_is_enough(chain):
    t = chain(usdc=100)
    t.execute_signal(order(portion=0.3))
    assert t.release_funds(50)["closed_positions"] == [] and not is_flat(t)
    assert t.release_funds(90)["closed_positions"] and is_flat(t)


def test_watchdog_realigns_a_snapshot_that_misses_the_position(chain, tmp_path, monkeypatch):
    import dashboard
    import db_utils
    import watchdog
    db = str(tmp_path / "perp.db")
    monkeypatch.setattr(db_utils, "SQLITE_DB_PATH", db)
    monkeypatch.setattr(dashboard, "SQLITE_DB_PATH", db)
    db_utils.init_db()
    t = chain()
    assert watchdog.sync_snapshot(t)       # nessuno snapshot: lo crea
    assert not watchdog.sync_snapshot(t)   # allineato: niente righe in piu'
    t.execute_signal(order())              # ciclo morto prima di salvare lo stato finale
    assert dashboard.get_db_data()["positions"] == []
    assert watchdog.sync_snapshot(t) and not watchdog.sync_snapshot(t)
    data = dashboard.get_db_data()
    assert data["positions"][0]["symbol"] == "ETH" and data["total_value"] == pytest.approx(23.2, abs=0.1)

    with db_utils.get_connection() as conn:
        conn.execute("UPDATE account_snapshots SET created_at = datetime('now', '-1 hour')")
    assert watchdog.sync_snapshot(t)       # cicli falliti da troppo tempo: valori aggiornati


def test_leverage_and_reserve_config():
    assert max_leverage("long", 0.80, 0.83) == pytest.approx(2.24, abs=0.01)
    assert max_leverage("short", 0.75, 0.78) == pytest.approx(1.083, abs=0.01)
    cfg = 8000 | 8300 << 16 | 1 << 56 | 1 << 58 | 95_000 << 80 | 120_000 << 116
    assert parse_reserve_config(cfg) == {"ltv": 0.8, "lt": 0.83, "active": True, "frozen": False, "paused": False,
                                         "borrowing": True, "borrow_cap": 95_000, "supply_cap": 120_000}


def test_calls_encode_with_the_official_selectors(tmp_path, monkeypatch):
    """Selettori di IPool / IAaveOracle: un ABI sbagliato manderebbe transazioni a vuoto."""
    monkeypatch.setattr(config, "PRIVATE_KEY", "")
    fns = AaveTrader(BaseClient(address=WALLET))._pool
    for name, args, selector in (
            ("supply", [USDC, 1, WALLET, 0], "0x617ba037"), ("withdraw", [USDC, 1, WALLET], "0x69328dec"),
            ("borrow", [USDC, 1, 2, 0, WALLET], "0xa415bcad"), ("repay", [USDC, 1, 2, WALLET], "0x573ade81"),
            ("getUserAccountData", [WALLET], "0xbf92857c"), ("getReserveData", [CBBTC], "0x35ea6a75")):
        assert fns.encode_abi(name, args=args).startswith(selector), name


def test_paper_uses_the_same_leverage_caps(tmp_path):
    def trader(name):
        return PaperAaveTrader(PaperPerpAccount(str(tmp_path / name), 1000), price_fn=lambda c: 2000.0)
    assert trader("a").execute_signal(order(portion=0.5))["leverage"] == pytest.approx(2.24, abs=0.01)
    res = trader("b").execute_signal(order(portion=0.5, side="short"))
    assert res["leverage"] == pytest.approx(1.083, abs=0.01) and res["margin_usd"] == 500


def test_watchdog_heartbeat_shows_position_and_stop(chain):
    import watchdog
    t = chain()
    assert "nessuna posizione" in watchdog.heartbeat(t)
    t.execute_signal(order())
    line = watchdog.heartbeat(t)
    assert "ETH long" in line and str(t.get_account_status()["open_positions"][0]["stop_loss_price"]) in line
