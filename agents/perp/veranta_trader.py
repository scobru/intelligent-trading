"""
Trader per Veranta (ex Avantis), DEX perpetual su Base.

Gli ordini sono firmati in locale con una API key delegata (VERANTA_PRIVATE_KEY),
che puo' fare trading per il wallet ma non spostarne i fondi, e inviati senza gas
dal relayer di Veranta. Il collaterale resta come USDC nel wallet fino all'apertura
e lo stop loss e' registrato on-chain insieme all'ordine.
"""
import logging
import math
from typing import Any, Dict, List, Optional

from veranta_sdk import Veranta
from veranta_sdk.compute import position_net_pnl, validate_order

import config
from base_client import BaseClient
from uniswap import UniswapV3

logger = logging.getLogger("VerantaTrader")

API_KEY_URL = "https://delegate.veranta.xyz/"


class VerantaTrader:
    def __init__(self, client: Optional[BaseClient] = None, veranta: Optional[Veranta] = None):
        self.client = client or BaseClient()
        self.account_address = self.client.address
        if not self.account_address:
            raise RuntimeError("WALLET_ADDRESS (o PRIVATE_KEY) mancante: serve il wallet che possiede gli USDC")
        # La chiave del wallet non viene mai passata all'SDK: le transazioni le costruisce il server di Veranta
        self.veranta = veranta or Veranta(
            private_key=config.VERANTA_PRIVATE_KEY or None,
            trader_address=self.account_address,
            execution="relayer",
        )
        self._uniswap: Optional[UniswapV3] = None

    @property
    def uniswap(self) -> UniswapV3:
        if self._uniswap is None:
            self._uniswap = UniswapV3(self.client)
        return self._uniswap

    # ------------------------------------------------------------ simboli e mercati
    @staticmethod
    def coin_of(symbol: str) -> str:
        """'BTC', 'btc/usd', 'BTC-USDC' -> 'BTC'."""
        return str(symbol or "").strip().upper().replace("/", "-").split("-")[0]

    def filter_tradable(self, tickers: List[str]) -> List[str]:
        """Tiene solo i ticker con un perpetual aperto alle nuove posizioni."""
        listed = {
            p.from_symbol.upper()
            for p in self.veranta.markets.pairs().values()
            if p.to_symbol.upper() == "USD" and p.is_pair_listed and not p.additional_params.close_only_mode
        }
        skipped = [t for t in tickers if t.upper() not in listed]
        if skipped:
            print(f"⚠️  Nessun perpetual Veranta per {', '.join(skipped)}: esclusi dal ciclo")
        return [t for t in tickers if t.upper() in listed]

    # ------------------------------------------------------------ validazione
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

    # ------------------------------------------------------------ stato
    def _positions(self) -> list:
        return self.veranta.account.positions().positions

    def get_account_status(self) -> Dict[str, Any]:
        """Saldo USDC del wallet (il collaterale disponibile) e posizioni aperte."""
        usdc = self.client.balance_of_float(config.USDC)
        open_positions = []
        for pos in self._positions():
            info = self.veranta.markets.pair(pos.pair_index)
            mark = self.veranta.markets.price(pos.pair_index)
            open_positions.append({
                "symbol": info.from_symbol,
                "side": pos.side,
                "size": float(pos.size_in_asset),
                "entry_price": round(float(pos.open_price), 4),
                "mark_price": round(mark, 4),
                "pnl_usd": round(position_net_pnl(pos, info, mark).net, 4),
                "leverage": f"{round(float(pos.leverage), 1)}x",
                "margin_usd": round(float(pos.collateral), 2),
                "stop_loss_price": float(pos.sl) or None,
                "liquidation_price": float(pos.liquidation_price) or None,
            })

        # USDC non ancora ritirati dal vecchio Gate SynFutures: restano nel valore totale,
        # altrimenti il coordinator vedrebbe una perdita improvvisa
        stuck = self._synfutures_gate_usdc()
        total = usdc + stuck + sum(p["margin_usd"] + p["pnl_usd"] for p in open_positions)
        return {
            "balance_usd": round(usdc, 2),
            "wallet_usdc_balance": round(usdc, 2),
            "wallet_eth_balance": self.client.eth_balance(),
            "synfutures_gate_usdc": round(stuck, 2),
            "total_value_usd": round(total, 2),
            "open_positions": open_positions,
            "mode": "live",
            "wallet_address": self.account_address,
        }

    def ensure_usdc_balance(self) -> Optional[Dict[str, Any]]:
        """Se gli USDC sono sotto soglia ma c'e' ETH spendibile, lo converte su Uniswap V3."""
        return self.uniswap.auto_refuel_usdc()

    # ------------------------------------------------------------ esecuzione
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

    def _close(self, coin: str, force: bool = False) -> Dict[str, Any]:
        info = self.veranta.markets.pair(f"{coin}/USD")
        found = [p for p in self._positions() if p.pair_index == info.index]
        if not found:
            return {"status": "rejected", "message": f"Nessuna posizione aperta su {coin}."}
        pnl = sum(position_net_pnl(p, info, self.veranta.markets.price(info.index)).net for p in found)
        if not force and abs(pnl) < config.CLOSE_MIN_ABS_PNL_USD:
            return {"status": "hold", "message": f"Close skipped for {coin}: |PnL| ${abs(pnl):.2f} sotto "
                                                 f"${config.CLOSE_MIN_ABS_PNL_USD:.2f}, lo stop loss resta attivo"}
        return {"status": "closed", "symbol": coin, "pnl_usd": round(pnl, 4),
                "tx_hashes": [self._close_position(p) for p in found]}

    def _close_position(self, pos) -> Optional[str]:
        receipt = self.veranta.trade.market_close(
            pos.pair_index, pos.index, collateral_to_close=pos.collateral, open_timestamp=pos.opened_at or None)
        return receipt.tx_hash

    def _open(self, coin: str, order: Dict[str, Any]) -> Dict[str, Any]:
        def rejected(msg: str) -> Dict[str, Any]:
            logger.warning("Ordine %s non inviato: %s", coin, msg)
            return {"status": "rejected", "message": msg}

        if not config.VERANTA_PRIVATE_KEY:
            return rejected(f"VERANTA_PRIVATE_KEY mancante: crea la API key su {API_KEY_URL}")
        self.veranta.account.verify_delegation()

        info = self.veranta.markets.pair(f"{coin}/USD")
        if any(p.pair_index == info.index for p in self._positions()):
            return rejected(f"Posizione {coin} gia' aperta: una sola per coin.")

        balance = self.client.balance_of_float(config.USDC)
        sized = self.size_order(balance, float(order["target_portion_of_balance"]),
                                float(order.get("leverage") or 1), info)
        if sized is None:
            return rejected(f"USDC insufficienti (${balance:.2f}): Veranta richiede ${info.min_lev_pos_usdc:.0f} "
                            f"di nozionale su {coin}, con leva massima {config.MAX_LEVERAGE:g}x")
        margin, leverage = sized

        is_long = order["direction"] == "long"
        check = validate_order(info, self.veranta.markets.snapshot(), collateral=margin,
                               leverage=leverage, is_long=is_long)
        if not check.ok:
            return rejected("; ".join(check.errors))

        allowance = float(self.veranta.account.allowance().get("allowanceUsdc") or 0)
        if allowance < margin:
            return rejected(f"USDC non approvati per Veranta (${allowance:.2f} < ${margin:.2f}): "
                            f"approva dal wallet del bot su {API_KEY_URL}")

        stop_pct = float(order.get("stop_loss_percent") or 0)
        if stop_pct <= 0:
            stop_pct = config.DEFAULT_STOP_LOSS_PERCENT
        price = self.veranta.markets.price(info.index)
        stop_loss = price * (1 - stop_pct / 100 if is_long else 1 + stop_pct / 100)

        receipt = self.veranta.trade.market_open(
            info.index, order["direction"], collateral=margin, leverage=leverage, open_price=price,
            stop_loss=round(stop_loss, 6), slippage_percent=config.VERANTA_SLIPPAGE_PERCENT)
        logger.info("✅ %s %s aperto: margine $%.2f, leva %sx, stop %.4f",
                    order["direction"].upper(), coin, margin, leverage, stop_loss)
        return {"status": "filled", "symbol": coin, "side": order["direction"], "margin_usd": margin,
                "leverage": leverage, "stop_loss_percent": stop_pct, "stop_loss_price": round(stop_loss, 4),
                "tx_hash": receipt.tx_hash, "order_id": receipt.order_id}

    @staticmethod
    def size_order(balance: float, portion: float, leverage: float, info) -> Optional[tuple]:
        """
        (margine, leva) entro MAX_LEVERAGE e i limiti della coppia, oppure None se il saldo non
        raggiunge il nozionale minimo. Sotto il minimo alza prima la leva, poi il margine.
        """
        max_lev = min(config.MAX_LEVERAGE, info.leverages.max_leverage)
        leverage = max(1.0, info.leverages.min_leverage, min(max_lev, leverage))
        if leverage > max_lev:
            return None
        minimum = info.min_lev_pos_usdc
        margin = math.floor(balance * max(0.0, min(1.0, portion)) * 100) / 100
        if margin * leverage < minimum:
            if margin * max_lev >= minimum:
                leverage = min(max_lev, math.ceil(minimum / margin * 10) / 10)
            else:
                leverage = max_lev
                margin = math.ceil(minimum / max_lev * 100) / 100
        if margin <= 0 or margin > balance or margin * leverage < minimum:
            return None
        return margin, leverage

    # ------------------------------------------------------------ svincolo fondi
    def _synfutures_gate_usdc(self) -> float:
        try:
            return self.client.gate_balance_of_float(config.USDC)
        except Exception as exc:
            logger.warning("Saldo del vecchio Gate SynFutures non leggibile: %s", exc)
            return 0.0

    def release_funds(self, target_usdc: float = 0.0) -> Dict[str, Any]:
        """
        Libera USDC nel wallet: ritira il residuo dal vecchio Gate SynFutures e, se ancora non
        basta (o target_usdc <= 0 = tutto), chiude le posizioni Veranta.
        """
        errors: List[str] = []
        withdrawn = 0.0
        gate = self._synfutures_gate_usdc()
        if gate >= 0.5:
            try:
                self.client.withdraw_from_gate(config.USDC, gate)
                withdrawn = gate
            except Exception as exc:
                errors.append(f"ritiro di ${gate:.2f} da SynFutures non riuscito: {exc}")

        closed = []
        if target_usdc <= 0 or self.client.balance_of_float(config.USDC) < target_usdc:
            for pos in self._positions():
                try:
                    closed.append({"pair_index": pos.pair_index, "tx_hash": self._close_position(pos)})
                except Exception as exc:
                    errors.append(f"chiusura coppia {pos.pair_index} non riuscita: {exc}")

        wallet = self.client.balance_of_float(config.USDC)
        return {
            "status": "error" if errors else "success",
            "withdrawn_usd": round(withdrawn, 2),
            "target_requested": target_usdc,
            "closed_positions": closed,
            "wallet_usdc": round(wallet, 2),
            "message": "; ".join(errors) or f"USDC nel wallet: ${wallet:.2f}",
        }
