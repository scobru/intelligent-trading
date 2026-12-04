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


def test_pool_price_uses_the_tokens_own_side(monkeypatch):
    import market_data
    weth = "0x4200000000000000000000000000000000000006"
    pool = {"attributes": {"address": "0xpool", "reserve_in_usd": "1000",
                           "base_token_price_usd": "1.85", "quote_token_price_usd": "1550"},
            "relationships": {"base_token": {"data": {"id": "base_0xvirtual"}}}}
    monkeypatch.setattr(market_data, "_get_json", lambda *a, **k: {"data": [pool]})
    monkeypatch.setitem(market_data._REGISTRY, weth, {"symbol": "WETH", "address": weth})
    market_data._POOL_CACHE.pop(weth, None)
    market_data.get_pool_address(weth)
    assert market_data._REGISTRY[weth]["price_usd"] == 1550.0


def test_legacy_book_without_initial_uses_global_start(tmp_path, monkeypatch):
    import json
    import paper
    path = tmp_path / "paper_portfolio.json"
    path.write_text(json.dumps({"usdc": 7815.0, "tokens": {}}))
    monkeypatch.setenv("PAPER_LEGACY_START_USDC", "10000")
    w = paper.PaperWallet(path=str(path), start_usdc=300)
    assert w.summary()["initial_usdc"] == 10000.0
    assert json.loads(path.read_text())["initial_usdc"] == 10000.0
