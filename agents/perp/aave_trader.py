"""
Long e short a leva su BTC ed ETH con un loop Aave V3 su Base: serve solo il wallet del bot.

  long  = deposita la coin (cbBTC/WETH), prende USDC in prestito, li ricompra in coin, ripete
  short = deposita USDC, prende la coin in prestito, la vende in USDC, ripete

Collaterale e debito di un wallet Aave sono in comune, quindi si tiene una posizione alla
volta. Lo stato on-chain e' l'unica fonte per dimensioni e lato; su file restano solo prezzo
d'ingresso, margine e stop. Aave non ha ordini di stop: li applica watchdog.py.
"""
import fcntl
import functools
import json
import logging
import math
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from web3 import Web3

import config
from base_client import MAX_UINT256, BaseChainError, BaseClient
from uniswap import UniswapV3

logger = logging.getLogger("AaveTrader")

COINS = {"BTC": config.CBBTC, "ETH": config.WETH}
DUST_USD = 0.5
SWEEP_USD = 0.05          # sotto questa cifra una rimanenza vale meno dello swap
MAX_LOOPS = 15
LTV_BUFFER = 0.97         # ogni prestito usa al massimo il 97% dell'LTV
UNWIND_HF = 1.01          # HF minimo lasciato a ogni ritiro mentre si smonta

_ADDR, _UINT = "address", "uint256"


def _fn(name, inputs, outputs=(), view=False):
    return {"type": "function", "name": name, "stateMutability": "view" if view else "nonpayable",
            "inputs": [{"name": n, "type": t} for n, t in inputs],
            "outputs": [{"name": n, "type": t} for n, t in outputs]}


POOL_ABI = [
    {"type": "function", "name": "getReserveData", "stateMutability": "view",
     "inputs": [{"name": "asset", "type": _ADDR}],
     "outputs": [{"name": "", "type": "tuple", "components": [
         {"name": n, "type": t} for n, t in (
             ("configuration", _UINT), ("liquidityIndex", "uint128"), ("currentLiquidityRate", "uint128"),
             ("variableBorrowIndex", "uint128"), ("currentVariableBorrowRate", "uint128"),
             ("currentStableBorrowRate", "uint128"), ("lastUpdateTimestamp", "uint40"), ("id", "uint16"),
             ("aTokenAddress", _ADDR), ("stableDebtTokenAddress", _ADDR), ("variableDebtTokenAddress", _ADDR),
             ("interestRateStrategyAddress", _ADDR), ("accruedToTreasury", "uint128"),
             ("unbacked", "uint128"), ("isolationModeTotalDebt", "uint128"))]}]},
    _fn("getUserAccountData", [("user", _ADDR)],
        [("totalCollateralBase", _UINT), ("totalDebtBase", _UINT), ("availableBorrowsBase", _UINT),
         ("currentLiquidationThreshold", _UINT), ("ltv", _UINT), ("healthFactor", _UINT)], view=True),
    _fn("supply", [("asset", _ADDR), ("amount", _UINT), ("onBehalfOf", _ADDR), ("referralCode", "uint16")]),
    _fn("withdraw", [("asset", _ADDR), ("amount", _UINT), ("to", _ADDR)], [("", _UINT)]),
    _fn("borrow", [("asset", _ADDR), ("amount", _UINT), ("interestRateMode", _UINT),
                   ("referralCode", "uint16"), ("onBehalfOf", _ADDR)]),
    _fn("repay", [("asset", _ADDR), ("amount", _UINT), ("interestRateMode", _UINT), ("onBehalfOf", _ADDR)],
        [("", _UINT)]),
]
ORACLE_ABI = [_fn("getAssetPrice", [("asset", _ADDR)], [("", _UINT)], view=True)]


def parse_reserve_config(cfg: int) -> Dict[str, Any]:
    """Campi della ReserveConfigurationMap di Aave V3 che servono qui."""
    def bits(start, length):
        return (int(cfg) >> start) & ((1 << length) - 1)
    return {"ltv": bits(0, 16) / 10_000, "lt": bits(16, 16) / 10_000, "active": bool(bits(56, 1)),
            "frozen": bool(bits(57, 1)), "borrowing": bool(bits(58, 1)), "paused": bool(bits(60, 1)),
            "borrow_cap": bits(80, 36), "supply_cap": bits(116, 36)}


def max_leverage(side: str, ltv: float, lt: float) -> float:
    """Esposizione / capitale massima che lascia l'health factor ad AAVE_TARGET_HF."""
    ratio = min(lt / max(config.AAVE_TARGET_HF, 1.2), ltv * LTV_BUFFER)  # debito / collaterale
    leverage = 1 / (1 - ratio) if side == "long" else ratio / (1 - ratio)
    return min(config.MAX_LEVERAGE, leverage)


def exclusive(method):
    """Ciclo, watchdog e dashboard sono processi diversi: uno solo alla volta muove la posizione."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with open(self.lock_path, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            return method(self, *args, **kwargs)
    return wrapper


class AaveTrader:
    def __init__(self, client: Optional[BaseClient] = None):
        self.client = client or BaseClient()
        self.account_address = self.client.address
        if not self.account_address:
            raise RuntimeError("PRIVATE_KEY (o WALLET_ADDRESS) mancante")
        self.state_path = config.persistent_path("aave_position.json")
        self.lock_path = config.persistent_path("aave_position.lock")
        self._uniswap: Optional[UniswapV3] = None
        self._reserves: Dict[str, Dict[str, Any]] = {}

    @property
    def uniswap(self) -> UniswapV3:
        if self._uniswap is None:
            self._uniswap = UniswapV3(self.client)
        return self._uniswap

    # ------------------------------------------------------------ simboli e validazione
    @staticmethod
    def coin_of(symbol: str) -> str:
        """'BTC', 'btc/usd', 'BTC-USDC' -> 'BTC'."""
        return str(symbol or "").strip().upper().replace("/", "-").split("-")[0]

    @staticmethod
    def _validate_order_input(order: Dict[str, Any]) -> None:
        for field in ("operation", "symbol", "target_portion_of_balance", "leverage", "reason"):
            if field not in order:
                raise ValueError(f"Missing required field: {field}")
        if not isinstance(order["symbol"], str) or not order["symbol"].strip():
            raise ValueError("symbol must be a non-empty string")

        order["operation"] = str(order["operation"] or "").strip().lower()
        if order["operation"] not in ("open", "close", "hold"):
            raise ValueError("operation must be 'open', 'close', or 'hold'")

        # La direzione conta solo per aprire: close chiude la posizione del simbolo qualunque sia il lato
        direction = str(order.get("direction") or "").strip().lower()
        if direction in ("long", "short"):
            order["direction"] = direction
        elif order["operation"] == "open":
            raise ValueError("direction must be 'long' or 'short'")

        try:
            float(order["target_portion_of_balance"])
        except (TypeError, ValueError):
            raise ValueError("target_portion_of_balance must be a number")

    # ------------------------------------------------------------ accesso alla chain
    @property
    def _pool(self):
        return self.client.w3.eth.contract(address=Web3.to_checksum_address(config.AAVE_V3_POOL), abi=POOL_ABI)

    def _reserve(self, asset: str) -> Dict[str, Any]:
        if asset not in self._reserves:
            data = self._pool.functions.getReserveData(asset).call()
            self._reserves[asset] = dict(parse_reserve_config(data[0]), a_token=data[8], debt_token=data[10])
        return self._reserves[asset]

    def _price(self, asset: str) -> float:
        oracle = self.client.w3.eth.contract(address=Web3.to_checksum_address(config.AAVE_ORACLE), abi=ORACLE_ABI)
        price = oracle.functions.getAssetPrice(asset).call() / 1e8
        if price <= 0:
            raise BaseChainError(f"prezzo Aave di {asset} non valido")
        return price

    def _account(self) -> Tuple[float, float, float]:
        """(collaterale USD, debito USD, health factor)."""
        data = self._pool.functions.getUserAccountData(self.account_address).call()
        return data[0] / 1e8, data[1] / 1e8, (data[5] / 1e18 if data[1] else math.inf)

    def _balance(self, token: str, owner: str = None) -> int:
        return self.client.balance_of(token, owner)

    def _total_supply(self, token: str) -> int:
        return int(self.client.erc20(token).functions.totalSupply().call())

    def _usd(self, asset: str, raw: int) -> float:
        return raw / 10 ** self.client.decimals(asset) * self._price(asset)

    def _raw(self, asset: str, usd: float) -> int:
        return int(usd / self._price(asset) * 10 ** self.client.decimals(asset))

    def _send(self, name: str, *args) -> str:
        tx = getattr(self._pool.functions, name)(*args).build_transaction({
            "from": self.account_address, "chainId": config.CHAIN_ID,
            "nonce": self.client.w3.eth.get_transaction_count(self.account_address)})
        tx.pop("maxFeePerGas", None)
        tx.pop("maxPriorityFeePerGas", None)
        return self._sent(self.client.send_transaction(tx, description=f"Aave {name}"))

    @staticmethod
    def _sent(result: Dict[str, Any]) -> str:
        if result.get("dry_run"):
            raise BaseChainError("DRY_RUN attivo: transazione non inviata")
        return result["tx_hash"]

    def _supply(self, asset: str, raw: int) -> str:
        self.client.ensure_allowance(asset, config.AAVE_V3_POOL, raw)
        return self._send("supply", asset, raw, self.account_address, 0)

    def _borrow(self, asset: str, raw: int) -> str:
        return self._send("borrow", asset, raw, 2, 0, self.account_address)

    def _repay(self, asset: str, raw: int) -> str:
        """raw=MAX_UINT256 rimborsa tutto il debito."""
        self.client.ensure_allowance(asset, config.AAVE_V3_POOL, self._balance(asset))
        return self._send("repay", asset, raw, 2, self.account_address)

    def _withdraw(self, asset: str, raw: int) -> str:
        return self._send("withdraw", asset, raw, self.account_address)

    def _swap(self, token_in: str, token_out: str, raw: int, check_price: bool = False) -> int:
        """Vende `raw` su Uniswap V3 e restituisce quanto e' arrivato nel wallet."""
        route = self.uniswap.best_route(token_in, token_out, raw)
        if not route:
            raise BaseChainError(f"nessuna rotta Uniswap {token_in} -> {token_out}")
        if check_price:
            sold, bought = self._usd(token_in, raw), self._usd(token_out, route.amount_out)
            if bought < sold * (1 - config.MAX_SLIPPAGE_BPS / 10_000):
                raise BaseChainError(f"prezzo Uniswap troppo lontano dall'oracolo: ${bought:.2f} per ${sold:.2f}")
        before = self._balance(token_out)
        self._sent(self.uniswap.swap(route))
        got = self._balance(token_out) - before
        if got <= 0:
            raise BaseChainError(f"lo swap {token_in} -> {token_out} non ha prodotto saldo")
        return got

    # ------------------------------------------------------------ mercati
    @staticmethod
    def _pair(coin: str, side: str) -> Tuple[str, str]:
        """(collaterale, debito)."""
        return (COINS[coin], config.USDC) if side == "long" else (config.USDC, COINS[coin])

    def unavailable_reason(self, coin: str, side: str) -> str:
        """Perche' adesso non si puo' aprire ('' = si puo')."""
        coll, debt = self._pair(coin, side)
        c, d = self._reserve(coll), self._reserve(debt)
        c_name, d_name = self.client.symbol(coll), self.client.symbol(debt)
        if not c["active"] or c["frozen"] or c["paused"]:
            return f"riserva {c_name} non attiva, congelata o in pausa su Aave"
        if c["ltv"] <= 0:
            return f"Aave non accetta {c_name} come garanzia (LTV 0)"
        if not d["active"] or d["frozen"] or d["paused"] or not d["borrowing"]:
            return f"prestiti di {d_name} sospesi su Aave"
        for reserve, asset, token, cap, name in (
                (c, coll, "a_token", "supply_cap", f"deposito di {c_name}"),
                (d, debt, "debt_token", "borrow_cap", f"prestito di {d_name}")):
            total = self._total_supply(reserve[token]) / 10 ** self.client.decimals(asset)
            if reserve[cap] and total >= reserve[cap] * 0.999:
                return f"tetto Aave al {name} raggiunto"
        return ""

    def tradable_sides(self) -> Dict[str, List[str]]:
        sides: Dict[str, List[str]] = {}
        for coin in COINS:
            sides[coin] = []
            for side in ("long", "short"):
                reason = self.unavailable_reason(coin, side)
                if reason:
                    logger.info("%s %s non disponibile: %s", side, coin, reason)
                else:
                    sides[coin].append(side)
        return sides

    @exclusive
    def filter_tradable(self, tickers: List[str]) -> List[str]:
        """Tiene le coin apribili in almeno un verso, piu' quella della posizione aperta."""
        held = (self._position() or {}).get("coin")
        sides = self.tradable_sides()
        print("📌 Aave: " + ", ".join(f"{c} {'/'.join(s) or 'non disponibile'}" for c, s in sides.items()))
        return [t for t in tickers if sides.get(t.upper()) or t.upper() == held]

    # ------------------------------------------------------------ posizione
    def _position(self) -> Optional[Dict[str, Any]]:
        """La posizione on-chain, unita a ingresso, margine e stop salvati all'apertura."""
        for coin, asset in COINS.items():
            reserve = self._reserve(asset)
            for side, token in (("short", "debt_token"), ("long", "a_token")):
                raw = self._balance(reserve[token], self.account_address)
                if raw and self._usd(asset, raw) >= DUST_USD:
                    collateral, debt, hf = self._account()
                    price, equity = self._price(asset), collateral - debt
                    saved = self._load_state()
                    if saved.get("coin") != coin or saved.get("side") != side:
                        # file perso: si riparte dal prezzo di adesso, cosi' lo stop resta attivo
                        saved = {"coin": coin, "side": side, "entry_price": price, "margin_usd": equity,
                                 "stop_loss_percent": config.DEFAULT_STOP_LOSS_PERCENT}
                        self._save_state(saved)
                    size = raw / 10 ** self.client.decimals(asset)
                    return dict(saved, size=size, price=price, equity=equity, hf=hf,
                                leverage=size * price / equity if equity > 0 else math.inf)
        return None

    def _load_state(self) -> Dict[str, Any]:
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def _save_state(self, state: Dict[str, Any]) -> None:
        tmp = f"{self.state_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, self.state_path)

    @staticmethod
    def _stop_price(pos: Dict[str, Any]) -> float:
        move = pos["stop_loss_percent"] / 100
        return pos["entry_price"] * (1 - move if pos["side"] == "long" else 1 + move)

    @exclusive
    def get_account_status(self) -> Dict[str, Any]:
        usdc = self.client.balance_of_float(config.USDC)
        pos = self._position()
        collateral, debt, hf = self._account()
        # coin rimaste nel wallet da un'operazione interrotta: fanno parte del valore
        loose = sum(self._usd(a, raw) for a in COINS.values() if (raw := self._balance(a)))
        open_positions = []
        if pos:
            open_positions.append({
                "symbol": pos["coin"], "side": pos["side"], "size": pos["size"],
                "entry_price": round(pos["entry_price"], 4), "mark_price": round(pos["price"], 4),
                "pnl_usd": round(pos["equity"] - pos["margin_usd"], 4),
                "leverage": f"{round(pos['leverage'], 1)}x", "margin_usd": round(pos["margin_usd"], 2),
                "stop_loss_percent": pos["stop_loss_percent"],
                "stop_loss_price": round(self._stop_price(pos), 4),
                "health_factor": round(hf, 2) if math.isfinite(hf) else None,
            })
        return {
            "balance_usd": round(usdc, 2),
            "wallet_usdc_balance": round(usdc, 2),
            "wallet_eth_balance": self.client.eth_balance(),
            "total_value_usd": round(usdc + loose + collateral - debt, 2),
            "open_positions": open_positions,
            "tradable_sides": self.tradable_sides(),
            "max_open_positions": 1,
            "mode": "live",
            "wallet_address": self.account_address,
        }

    @exclusive
    def ensure_usdc_balance(self) -> Optional[Dict[str, Any]]:
        """Se gli USDC sono sotto soglia ma c'e' ETH spendibile, lo converte su Uniswap V3."""
        return self.uniswap.auto_refuel_usdc()

    # ------------------------------------------------------------ esecuzione
    @exclusive
    def execute_signal(self, order: Dict[str, Any]) -> Dict[str, Any]:
        """Esegue l'operazione ('open', 'close', 'hold') decisa dal modello."""
        try:
            self._validate_order_input(order)
            coin = self.coin_of(order["symbol"])
            if order["operation"] == "hold":
                return {"status": "hold", "message": f"No action taken for {coin}."}
            if order["operation"] == "close":
                return self._close(coin, force=bool(order.get("force")))
            return self._open(coin, order)
        except Exception as exc:
            logger.error("Errore durante esecuzione segnale: %s", exc)
            return {"status": "error", "message": str(exc)}

    def _open(self, coin: str, order: Dict[str, Any]) -> Dict[str, Any]:
        def rejected(msg: str) -> Dict[str, Any]:
            logger.warning("Ordine %s non inviato: %s", coin, msg)
            return {"status": "rejected", "message": msg}

        side = order["direction"]
        if coin not in COINS:
            return rejected(f"{coin} non disponibile: si operano solo {', '.join(COINS)}")
        pos = self._position()
        if pos:
            return rejected(f"C'e' gia' una posizione {pos['side']} su {pos['coin']}: su Aave se ne tiene una sola.")
        reason = self.unavailable_reason(coin, side)
        if reason:
            return rejected(f"{side} {coin} non disponibile: {reason}")
        eth = self.client.eth_balance()
        if eth < config.GAS_MIN_ETH:
            return rejected(f"ETH per il gas insufficiente: {eth:.5f}, servono almeno {config.GAS_MIN_ETH}")
        if config.DRY_RUN:
            return {"status": "dry_run", "message": f"DRY_RUN attivo: {side} {coin} non inviato"}
        if self._account()[0] >= DUST_USD:
            self._unwind()  # collaterale rimasto da un'apertura interrotta

        balance = self.client.balance_of_float(config.USDC)
        margin = math.floor(balance * max(0.0, min(1.0, float(order["target_portion_of_balance"]))) * 100) / 100
        margin = max(margin, config.MIN_MARGIN_USD)
        if margin > balance:
            return rejected(f"USDC insufficienti: ${balance:.2f}, servono almeno ${config.MIN_MARGIN_USD:.2f}")

        coll, debt = self._pair(coin, side)
        reserve = self._reserve(coll)
        cap = max_leverage(side, reserve["ltv"], reserve["lt"])
        leverage = min(cap, max(1.0, float(order.get("leverage") or 1)))
        stop_pct = float(order.get("stop_loss_percent") or 0)
        if stop_pct <= 0:
            stop_pct = config.DEFAULT_STOP_LOSS_PERCENT
        state = {"coin": coin, "side": side, "entry_price": self._price(COINS[coin]), "margin_usd": margin,
                 "stop_loss_percent": stop_pct, "opened_at": time.time()}
        self._save_state(state)
        try:
            self._lever(coll, debt, margin, margin * (leverage - 1 if side == "long" else leverage), reserve["ltv"])
        except Exception as exc:
            try:
                self._unwind()
            except Exception as unwind_exc:
                raise BaseChainError(f"apertura interrotta ({exc}) e rientro in USDC non riuscito ({unwind_exc}): "
                                     f"usa 'Libera USDC' dalla dashboard") from exc
            raise BaseChainError(f"apertura interrotta, fondi riportati in USDC: {exc}") from exc

        pos = self._position()
        if not pos:
            raise BaseChainError("posizione non visibile su Aave dopo l'apertura: verra' riletta al prossimo ciclo")
        logger.info("✅ %s %s aperto: margine $%.2f, leva %.2fx, HF %.2f", side, coin, margin, pos["leverage"], pos["hf"])
        return {"status": "filled", "symbol": coin, "side": side, "margin_usd": margin,
                "leverage": round(pos["leverage"], 2), "stop_loss_percent": stop_pct,
                "stop_loss_price": round(self._stop_price(pos), 4),
                "health_factor": round(pos["hf"], 2) if math.isfinite(pos["hf"]) else None}

    def _lever(self, coll: str, debt: str, margin: float, target_debt: float, ltv: float) -> None:
        raw = int(margin * 10 ** self.client.decimals(config.USDC))
        if coll != config.USDC:
            raw = self._swap(config.USDC, coll, raw, check_price=True)
        self._supply(coll, raw)
        for _ in range(MAX_LOOPS):
            collateral_usd, debt_usd, _hf = self._account()
            amount = min(target_debt - debt_usd, collateral_usd * ltv * LTV_BUFFER - debt_usd)
            if amount < max(DUST_USD, margin * 0.02):
                return
            raw = self._raw(debt, amount)
            self._borrow(debt, raw)
            self._supply(coll, self._swap(debt, coll, raw, check_price=True))

    def _close(self, coin: str, force: bool = False) -> Dict[str, Any]:
        pos = self._position()
        if not pos or pos["coin"] != coin:
            return {"status": "rejected", "message": f"Nessuna posizione aperta su {coin}."}
        pnl = pos["equity"] - pos["margin_usd"]
        if not force and abs(pnl) < config.CLOSE_MIN_ABS_PNL_USD:
            return {"status": "hold", "message": f"Close skipped for {coin}: |PnL| ${abs(pnl):.2f} sotto "
                                                 f"${config.CLOSE_MIN_ABS_PNL_USD:.2f}, lo stop loss resta attivo"}
        return dict(self._close_position(pos), status="closed")

    def _close_position(self, pos: Dict[str, Any]) -> Dict[str, Any]:
        before = self.client.balance_of_float(config.USDC)
        self._unwind()
        received = self.client.balance_of_float(config.USDC) - before
        return {"symbol": pos["coin"], "side": pos["side"], "pnl_usd": round(received - pos["margin_usd"], 4)}

    def _unwind(self) -> None:
        """Rimborsa tutti i debiti, ritira tutto da Aave e riporta le coin in USDC. Si puo' ripetere."""
        assets = [config.USDC, *COINS.values()]
        for debt in assets:
            for _ in range(MAX_LOOPS):
                owed = self._balance(self._reserve(debt)["debt_token"], self.account_address)
                if not owed:
                    break
                wallet = self._balance(debt)
                if wallet > owed * 1.0001:  # margine per gli interessi maturati nel frattempo
                    self._repay(debt, MAX_UINT256)
                    continue
                if self._usd(debt, wallet) >= DUST_USD:
                    self._repay(debt, wallet)
                    continue
                if not self._sell_loose(debt, assets):
                    self._free_collateral(debt, assets)
            else:
                raise BaseChainError(f"debito in {self.client.symbol(debt)} non estinto dopo {MAX_LOOPS} giri")
        for asset in assets:
            if self._balance(self._reserve(asset)["a_token"], self.account_address):
                self._withdraw(asset, MAX_UINT256)
        for asset in COINS.values():
            raw = self._balance(asset)
            if raw and self._usd(asset, raw) >= SWEEP_USD:
                self._swap(asset, config.USDC, raw)
        if os.path.exists(self.state_path):
            os.remove(self.state_path)

    def _sell_loose(self, debt: str, assets: List[str]) -> bool:
        """Converte nell'asset del debito cio' che e' gia' nel wallet, senza toccare il collaterale."""
        needed = self._account()[1] * 1.02 + 0.05
        for asset in assets:
            raw = self._balance(asset)
            if asset != debt and raw and self._usd(asset, raw) >= DUST_USD:
                self._swap(asset, debt, min(raw, self._raw(asset, needed)))
                return True
        return False

    def _free_collateral(self, debt: str, assets: List[str]) -> None:
        """Ritira il collaterale che l'health factor permette e lo converte nell'asset del debito."""
        held = {a: self._usd(a, raw) for a in assets
                if (raw := self._balance(self._reserve(a)["a_token"], self.account_address))}
        if not held:
            raise BaseChainError("debito aperto senza collaterale da ritirare")
        coll = max(held, key=held.get)
        collateral_usd, debt_usd, _hf = self._account()
        free = collateral_usd - debt_usd * UNWIND_HF / self._reserve(coll)["lt"]
        amount = min(debt_usd * 1.02 + 0.05, free, held[coll])  # 2% in piu' per fee e slippage
        if amount <= 0.01:
            raise BaseChainError("health factor troppo basso per ritirare collaterale: servono USDC nel wallet")
        raw = self._raw(coll, amount)
        self._withdraw(coll, raw)
        if coll != debt:
            self._swap(coll, debt, raw)

    # ------------------------------------------------------------ protezione e svincolo fondi
    @exclusive
    def enforce_stops(self) -> Optional[Dict[str, Any]]:
        """Chiude la posizione se il prezzo ha superato lo stop o l'health factor e' troppo basso."""
        pos = self._position()
        if not pos:
            return None
        stop = self._stop_price(pos)
        if pos["hf"] < config.AAVE_MIN_HF:
            reason = f"health factor {pos['hf']:.2f}"
        elif pos["price"] <= stop if pos["side"] == "long" else pos["price"] >= stop:
            reason = f"stop loss a {stop:.2f}"
        else:
            return None
        return dict(self._close_position(pos), reason=reason)

    @exclusive
    def held(self) -> List[Tuple[str, str]]:
        """[(coin, lato)] della posizione aperta on-chain."""
        pos = self._position()
        return [(pos["coin"], pos["side"])] if pos else []

    @exclusive
    def release_funds(self, target_usdc: float = 0.0) -> Dict[str, Any]:
        """Libera USDC nel wallet: se non bastano (o target_usdc <= 0 = tutto) chiude la posizione."""
        before = self.client.balance_of_float(config.USDC)
        closed, error = [], ""
        if target_usdc <= 0 or before < target_usdc:
            try:
                pos = self._position()
                self._unwind()
                closed = [{"symbol": pos["coin"], "side": pos["side"]}] if pos else []
            except Exception as exc:
                error = f"rientro in USDC non riuscito: {exc}"
        wallet = self.client.balance_of_float(config.USDC)
        return {
            "status": "error" if error else "success",
            "withdrawn_usd": round(max(0.0, wallet - before), 2),
            "target_requested": target_usdc,
            "closed_positions": closed,
            "wallet_usdc": round(wallet, 2),
            "message": error or f"USDC nel wallet: ${wallet:.2f}",
        }
