from types import SimpleNamespace

import wallet


def make(quote):
    w = wallet.Portfolio.__new__(wallet.Portfolio)
    calls = []
    def price_in_quote(addr, quote_token, probe_units=1.0):
        calls.append(probe_units)
        return quote
    w.uniswap = SimpleNamespace(price_in_quote=price_in_quote)
    return w, calls


def test_skewed_onchain_quote_falls_back_to_reference():
    w, calls = make(quote=0.5)
    assert w._price_usd("0xabc", 0.005) == 0.005
    assert calls == [10.0 / 0.005]  # probes ~$10 of token, not 1 unit


def test_close_quote_is_kept_and_no_reference_uses_quote():
    w, _ = make(quote=0.006)
    assert w._price_usd("0xabc", 0.005) == 0.006
    w, calls = make(quote=2.0)
    assert w._price_usd("0xnotlisted") == 2.0 and calls == [1.0]
