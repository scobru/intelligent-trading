"""
Gestore e coordinatore strategico delle operazioni LP a Liquidita' Concentrata.

Esegue:
  - Recupero del prezzo e del tick corrente dal pool Uniswap V3 (WETH/USDC);
  - Monitoraggio costante della posizione (in-range, out-of-range, impermanent loss);
  - Pianificazione ed esecuzione delle operazioni (mint iniziale, re-centering, fee collection);
  - Supporto trasparente per modalita' Paper, Dry-run e Live on-chain.
"""

import logging
import threading
import time
from typing import Any, Dict, Optional, Tuple

import config
import uniswap_v3_lp as lp_math
from base_client import BaseChainError, BaseClient
from paper import PaperLpBook
from positions import PositionTracker
from uniswap import UniswapV3
from uniswap_v3_lp import UniswapV3Lp

logger = logging.getLogger(__name__)


class LpManager:
    def __init__(self, client: BaseClient):
        self.client = client
        self.uniswap = UniswapV3(client)
        self.v3_lp = UniswapV3Lp(client)
        self.tracker = PositionTracker()
        self.paper = PaperLpBook() if config.PAPER_TRADING else None

        active_cfg = config.get_active_pool_config()
        self.token0_symbol = active_cfg.get("token0", config.POOL_TOKEN0_SYMBOL).upper()
        self.token1_symbol = active_cfg.get("token1", config.POOL_TOKEN1_SYMBOL).upper()
        self.fee_tier = int(active_cfg.get("fee", config.POOL_FEE))
        self.token0_decimals = config.get_token_decimals(self.token0_symbol, 18)
        self.token1_decimals = config.get_token_decimals(self.token1_symbol, 6)

        self._pool_address: Optional[str] = None
        self._cached_price: Optional[float] = None
        self.last_tick: int = 0
        self._last_price_time: float = 0.0
        self._status_cache: Optional[Dict[str, Any]] = None
        self._status_cache_time: float = 0.0
        self._status_lock = threading.Lock()

    @property
    def _is_live(self) -> bool:
        return not self.paper and not config.DRY_RUN and bool(self.client and self.client.address)

    def _sync_live_position(self, price: float) -> None:
        """
        Allinea il registro alla chain, che e' l'unica fonte: trova l'NFT della coppia attiva (anche se il
        registro e' andato perso o il mint non e' stato salvato) e ne legge liquidita' e fee.
        Solleva se la chain non risponde: "nessuna posizione" farebbe aprirne una seconda.
        """
        token0 = config.get_token_address(self.token0_symbol).lower()
        token1 = config.get_token_address(self.token1_symbol).lower()
        tracked = self.tracker.active_position or {}
        ids = self.v3_lp.get_user_positions(self.client.address)
        for tid in sorted(ids, key=lambda t: (t == tracked.get("token_id"), t), reverse=True):
            d = self.v3_lp.get_position_details(tid)
            if not (d["liquidity"] or d["tokensOwed0"] or d["tokensOwed1"]):
                continue  # NFT gia' svuotato
            if (d["token0"].lower(), d["token1"].lower(), d["fee"]) != (token0, token1, self.fee_tier):
                logger.warning("NFT LP %s con fondi su un'altra pool: non gestito.", tid)
                continue
            break
        else:
            if tracked:
                logger.warning("Posizione %s non piu' on-chain: tolta dal registro.", tracked.get("token_id"))
                self.tracker.set_active_position(None)
            return

        dec0, dec1 = self.token0_decimals, self.token1_decimals
        pos = tracked
        if tracked.get("token_id") != tid:
            raw0, raw1 = lp_math.get_amounts_for_liquidity(
                lp_math.human_price_to_sqrt_price_x96(price, decimals0=dec0, decimals1=dec1),
                lp_math.tick_to_sqrt_price_x96(d["tickLower"]), lp_math.tick_to_sqrt_price_x96(d["tickUpper"]),
                d["liquidity"])
            amount0, amount1 = raw0 / 10 ** dec0, raw1 / 10 ** dec1
            pos = {
                "token_id": tid, "token0": self.token0_symbol, "token1": self.token1_symbol,
                "decimals0": dec0, "decimals1": dec1, "fee": self.fee_tier,
                "tick_lower": d["tickLower"], "tick_upper": d["tickUpper"],
                "price_lower": lp_math.tick_to_human_price(d["tickLower"], dec0, dec1),
                "price_upper": lp_math.tick_to_human_price(d["tickUpper"], dec0, dec1),
                "entry_price": price, "entry_time": time.time(),
                "entry_amount0": amount0, "entry_amount1": amount1,
                "entry_value_usd": amount0 * price + amount1, "fees_collected_usd": 0.0,
            }
            logger.info("Posizione LP %s registrata: $%.2f", tid, pos["entry_value_usd"])
        owed0, owed1 = self.v3_lp.get_uncollected_amounts(tid)
        self.tracker.set_active_position(dict(
            pos, liquidity=d["liquidity"],
            uncollected_fees_usd=owed0 / 10 ** dec0 * price + owed1 / 10 ** dec1))

    @staticmethod
    def _fees_of(pos: Dict[str, Any]) -> float:
        # A liquidita' zero il riscuotibile e' soprattutto capitale gia' ritirato, non commissioni
        return float(pos.get("uncollected_fees_usd", 0.0)) if pos.get("liquidity") else 0.0

    def _withdraw_all(self, tid: int) -> Dict[str, Any]:
        liquidity = self.v3_lp.get_position_details(tid)["liquidity"]
        if liquidity > 0:
            self.v3_lp.decrease_liquidity(tid, liquidity)
        return self.v3_lp.collect_fees(tid)

    # ------------------------------------------------------------ pool & prezzo
    def get_pool_address(self) -> str:
        if self._pool_address is None:
            token0 = config.get_token_address(self.token0_symbol)
            token1 = config.get_token_address(self.token1_symbol)
            try:
                self._pool_address = self.v3_lp.get_pool_address(token0, token1, self.fee_tier)
            except Exception as exc:
                logger.warning("Impossibile recuperare pool address da Factory: %s", exc)
        return self._pool_address or "0x0000000000000000000000000000000000000000"

    def get_current_price_and_tick(self) -> Tuple[float, int]:
        """
        Recupera il prezzo human readable (token1 per token0) e il tick corrente.
        Usa cache di 15 secondi per ottimizzare le chiamate RPC.
        """
        now = time.time()
        if self._cached_price and (now - self._last_price_time < 15.0):
            return self._cached_price, self.last_tick

        try:
            pool_addr = self.get_pool_address()
            state = self.v3_lp.get_pool_state(pool_addr)
            sqrt_p = state["sqrtPriceX96"]
            tick = state["tick"]
            price = lp_math.sqrt_price_x96_to_human_price(sqrt_p, decimals0=self.token0_decimals, decimals1=self.token1_decimals)
            self._cached_price = price
            self.last_tick = tick
            self._last_price_time = now
            return price, tick
        except Exception as exc:
            logger.warning("Errore lettura slot0 dal pool: %s. Tento tramite Uniswap Quoter...", exc)
            try:
                addr0 = config.get_token_address(self.token0_symbol)
                addr1 = config.get_token_address(self.token1_symbol)
                probe = 0.01 if self.token0_decimals == 18 else 1.0
                price = self.uniswap.price_in_quote(addr0, addr1, probe_units=probe)
                if price:
                    tick = lp_math.human_price_to_tick(price, self.token0_decimals, self.token1_decimals)
                    self._cached_price = price
                    self.last_tick = tick
                    self._last_price_time = now
                    return price, tick
            except Exception as exc2:
                logger.warning("Anche quoter fallito: %s", exc2)

        if self._is_live and not self._cached_price:
            # Un prezzo inventato farebbe aprire o spostare il range nel posto sbagliato
            raise BaseChainError("prezzo del pool non disponibile")

        # Fallback se offline/mock
        fallback_price = self._cached_price or 2500.0
        fallback_tick = lp_math.human_price_to_tick(fallback_price, self.token0_decimals, self.token1_decimals)
        return fallback_price, fallback_tick

    def switch_pool(self, token0_sym: str, token1_sym: str, fee_tier: Optional[int] = None) -> Dict[str, Any]:
        """
        Cambia dinamicamente la pool attiva su cui l'agente opera.
        """
        t0 = token0_sym.strip().upper()
        t1 = token1_sym.strip().upper()
        if not t0 or not t1 or t0 == t1:
            return {"status": "error", "reason": f"Coppia token non valida: {t0}/{t1}"}

        if self._is_live:
            try:
                self._sync_live_position(self.get_current_price_and_tick()[0])
            except Exception as exc:
                return {"status": "error", "reason": f"Posizioni on-chain non leggibili: {exc}"}
            if self.tracker.active_position:
                return {"status": "error", "reason": "Posizione LP aperta: usa 'Libera USDC' nel Coordinator prima di cambiare pool"}

        fee = int(fee_tier or self.fee_tier or 500)
        logger.info("Switching LP pool to %s/%s (fee: %d)...", t0, t1, fee)

        config.save_active_pool_config(t0, t1, fee)
        self.token0_symbol = t0
        self.token1_symbol = t1
        self.fee_tier = fee
        self.token0_decimals = config.get_token_decimals(t0, 18)
        self.token1_decimals = config.get_token_decimals(t1, 6)

        # Invalida cache
        self._pool_address = None
        self._cached_price = None
        self._last_price_time = 0.0
        self._status_cache = None

        # Se in paper mode e c'era una posizione aperta su altra coppia, chiudila
        if self.paper and self.paper.active_position:
            old_p = self.paper.active_position
            old_t0 = old_p.get("token0")
            old_t1 = old_p.get("token1")
            if old_t0 != t0 or old_t1 != t1:
                logger.info("Chiusura automatica posizione precedente su %s/%s per switch a %s/%s", old_t0, old_t1, t0, t1)
                curr_price, _ = self.get_current_price_and_tick()
                self.paper.close_and_recenter(curr_price, config.RANGE_WIDTH_PCT)

        price, tick = self.get_current_price_and_tick()
        pool_addr = self.get_pool_address()

        return {
            "status": "success",
            "pair": f"{t0}/{t1}",
            "token0": t0,
            "token1": t1,
            "fee_tier": fee,
            "pool_address": pool_addr,
            "current_price": price,
            "current_tick": tick,
        }

    # ------------------------------------------------------------ stato complessivo
    def get_status(self, max_age: float = 0.0) -> Dict[str, Any]:
        """
        Stato complessivo. Con max_age > 0 riusa il risultato recente (dashboard,
        Telegram) e, se l'RPC fallisce, serve l'ultimo stato noto in cache invece di errore.
        In assenza di cache, restituisce uno stato di fallback sicuro evitando crash.
        """
        with self._status_lock:
            now = time.time()
            cached = self._status_cache
            if cached is not None and max_age > 0 and (now - self._status_cache_time < max_age):
                return cached
            try:
                status = self._compute_status()
                self._status_cache = status
                self._status_cache_time = time.time()
                return status
            except Exception as exc:
                if cached is not None:
                    logger.warning(
                        "Stato non aggiornabile (%s): uso l'ultimo stato in cache (eta %.1fs)",
                        exc, now - self._status_cache_time
                    )
                    return cached
                logger.error("Errore calcolo stato e nessuna cache disponibile: %s", exc)
                return self._fallback_status(str(exc))

    def _fallback_status(self, error_msg: str = "") -> Dict[str, Any]:
        """Restituisce uno stato minimale sicuro in caso di errore totale RPC e assenza di cache."""
        price, tick = self._cached_price or 2500.0, self.last_tick or 0
        return {
            "mode": "paper" if self.paper else ("dry_run" if config.DRY_RUN else "live"),
            "wallet": self.client.address if self.client else "",
            "total_equity_usd": 0.0,
            "total_value_usd": 0.0,
            "pool": {
                "address": self.get_pool_address(),
                "pair": f"{self.token0_symbol}/{self.token1_symbol}",
                "fee_tier": self.fee_tier,
                "token0": self.token0_symbol,
                "token1": self.token1_symbol,
            },
            "current_price": price,
            "current_tick": tick,
            "position": {"has_position": False, "is_strictly_in_range": False},
            "balances": {self.token1_symbol: 0.0, self.token0_symbol: 0.0, "ETH": 0.0},
            "needs_mint": False,
            "needs_recenter": False,
            "needs_collect": False,
            "range_width_pct": config.RANGE_WIDTH_PCT,
            "total_recenters": self.tracker.state.get("total_recenters", 0),
            "total_fees_collected_usd": self.tracker.state.get("total_fees_collected_usd", 0.0),
            "error": error_msg,
        }

    def _compute_status(self) -> Dict[str, Any]:
        price, tick = self.get_current_price_and_tick()
        prices = {
            self.token1_symbol: 1.0,
            self.token0_symbol: price,
            "USDC": 1.0,
            "WETH": price if self.token0_symbol == "WETH" else 2500.0,
            "ETH": price if self.token0_symbol == "WETH" else 2500.0,
        }

        if self.paper:
            # Sincronizza lo stato della posizione attiva nel tracker
            paper_pos = self.paper.active_position
            if paper_pos:
                self.tracker.set_active_position(paper_pos)
            pos_eval = self.tracker.evaluate(price, tick, prices)
            paper_summary = self.paper.summary(price)
            mode = "paper"
            balances = dict(self.paper.balances)
        else:
            mode = "dry_run" if config.DRY_RUN else "live"
            if self._is_live:
                self._sync_live_position(price)

            pos_eval = self.tracker.evaluate(price, tick, prices)
            t0_addr = config.get_token_address(self.token0_symbol)
            t1_addr = config.get_token_address(self.token1_symbol)

            cached_b = (self._status_cache or {}).get("balances", {})
            try:
                b1 = self.client.balance_of_float(t1_addr) if self.client.address else 0.0
            except Exception as exc:
                logger.warning("Impossibile leggere saldo %s on-chain (%s): uso cache", self.token1_symbol, exc)
                b1 = float(cached_b.get(self.token1_symbol, 0.0))

            try:
                b0 = self.client.balance_of_float(t0_addr) if self.client.address else 0.0
            except Exception as exc:
                logger.warning("Impossibile leggere saldo %s on-chain (%s): uso cache", self.token0_symbol, exc)
                b0 = float(cached_b.get(self.token0_symbol, 0.0))

            try:
                b_eth = self.client.eth_balance() if self.client.address else 0.0
            except Exception as exc:
                logger.warning("Impossibile leggere saldo ETH on-chain (%s): uso cache", exc)
                b_eth = float(cached_b.get("ETH", 0.0))

            balances = {
                self.token1_symbol: b1,
                self.token0_symbol: b0,
                "ETH": b_eth,
            }
            paper_summary = None

        # Condizioni operative
        needs_mint = not pos_eval.get("has_position")
        needs_recenter = pos_eval.get("needs_recenter", False)
        uncoll_fees = float(pos_eval.get("uncollected_fees_usd", 0.0))
        needs_collect = config.AUTO_COLLECT_FEES and (uncoll_fees >= config.MIN_FEE_COLLECT_USD)

        # Calcolo Equity Complessiva (wallet + LP attiva reale)
        pos_val = float(pos_eval.get("current_lp_value_usd", 0.0) if pos_eval.get("has_position") else 0.0)
        u_bal = float(balances.get(self.token1_symbol, 0.0) or 0.0)
        w_bal = float(balances.get(self.token0_symbol, 0.0) or 0.0) * price
        total_eq = float(paper_summary.get("total_equity_usd", 0.0)) if paper_summary else (u_bal + w_bal + pos_val + uncoll_fees)

        status = {
            "mode": mode,
            "wallet": self.client.address if self.client else "",
            "total_equity_usd": round(total_eq, 2),
            "total_value_usd": round(total_eq, 2),
            "pool": {
                "address": self.get_pool_address(),
                "pair": f"{self.token0_symbol}/{self.token1_symbol}",
                "fee_tier": self.fee_tier,
                "token0": self.token0_symbol,
                "token1": self.token1_symbol,
            },
            "current_price": price,
            "current_tick": tick,
            "position": pos_eval,
            "balances": balances,
            "needs_mint": needs_mint,
            "needs_recenter": needs_recenter,
            "needs_collect": needs_collect,
            "range_width_pct": config.RANGE_WIDTH_PCT,
            "total_recenters": self.tracker.state.get("total_recenters", 0),
            "total_fees_collected_usd": self.tracker.state.get("total_fees_collected_usd", 0.0),
        }

        if paper_summary:
            status["paper"] = paper_summary

        return status

    # ------------------------------------------------------------ pianificazione
    def plan_action(self, status: Dict[str, Any]) -> Dict[str, Any]:
        price = status["current_price"]
        pos = status.get("position", {})

        if status.get("needs_mint"):
            bals = status.get("balances", {})
            u_bal = float(bals.get(self.token1_symbol, 0.0) or 0.0)
            w_bal = float(bals.get(self.token0_symbol, 0.0) or 0.0) * price
            total_liquid = u_bal + w_bal
            min_cap = getattr(config, "MIN_LP_CAPITAL_USD", 5.0)

            if not self.paper and total_liquid < min_cap:
                return {
                    "operation": "hold",
                    "price": price,
                    "reason": f"Nessuna posizione LP attiva ma capitale insufficiente (${total_liquid:.2f} < ${min_cap:.2f}). In attesa di fondi.",
                }

            return {
                "operation": "mint",
                "price": price,
                "range_width_pct": config.RANGE_WIDTH_PCT,
                "reason": f"Apertura prima posizione LP: range +/- {config.RANGE_WIDTH_PCT / 2:.1f}% centrato su ${price:.2f}",
            }

        if status.get("needs_recenter"):
            p_l = pos.get("price_lower")
            p_u = pos.get("price_upper")
            return {
                "operation": "recenter",
                "price": price,
                "old_range": f"${p_l:.2f} - ${p_u:.2f}",
                "new_range_width_pct": config.RANGE_WIDTH_PCT,
                "reason": (
                    f"Prezzo (${price:.2f}) uscito dal range [${p_l:.2f} - ${p_u:.2f}]. "
                    f"Ribilanciamento e riposizionamento LP centrato su ${price:.2f}."
                ),
            }

        if status.get("needs_collect"):
            return {
                "operation": "collect_fees",
                "price": price,
                "amount_usd": pos.get("uncollected_fees_usd", 0.0),
                "reason": f"Riscossione commissioni accumulate (${pos.get('uncollected_fees_usd', 0.0):.2f})",
            }

        return {
            "operation": "hold",
            "price": price,
            "reason": (
                f"Posizione in-range (${pos.get('price_lower'):.2f} <= ${price:.2f} <= ${pos.get('price_upper'):.2f}) - "
                f"Progresso {pos.get('range_progress_pct', 50.0):.1f}%, accumulo commissioni attivo."
            ),
        }

    # ------------------------------------------------------------ esecuzione
    def execute_action(self, action: Dict[str, Any], status: Dict[str, Any]) -> Dict[str, Any]:
        op = action.get("operation", "hold")
        if op == "hold":
            return {"status": "hold", "operation": "hold", "reason": action.get("reason", "")}

        self._status_cache = None  # dopo un'operazione lo stato precedente non vale piu'
        if op == "mint":
            return self._execute_mint(action, status)
        elif op == "recenter":
            return self._execute_recenter(action, status)
        elif op == "collect_fees":
            return self._execute_collect(action, status)

        return {"status": "rejected", "operation": op, "reason": f"Operazione '{op}' non supportata"}

    def _execute_mint(self, action: Dict[str, Any], status: Dict[str, Any]) -> Dict[str, Any]:
        price = status["current_price"]
        w = action.get("range_width_pct", config.RANGE_WIDTH_PCT)

        if self.paper:
            res = self.paper.mint_position(
                price, w,
                token0_sym=self.token0_symbol,
                token1_sym=self.token1_symbol,
                fee_tier=self.fee_tier,
            )
            if res.get("status") == "success":
                self.tracker.set_active_position(res["position"])
            return res

        if config.DRY_RUN:
            tick_l, tick_u, p_l, p_u = lp_math.calculate_range_ticks(
                price, w, self.fee_tier,
                decimals0=self.token0_decimals, decimals1=self.token1_decimals
            )
            plan = f"mint Uniswap V3 LP NFT: range [${p_l:.2f} - ${p_u:.2f}], tick [{tick_l} - {tick_u}]"
            sim_pos = {
                "token_id": 999999,
                "token0": self.token0_symbol,
                "token1": self.token1_symbol,
                "decimals0": self.token0_decimals,
                "decimals1": self.token1_decimals,
                "fee": self.fee_tier,
                "tick_lower": tick_l,
                "tick_upper": tick_u,
                "price_lower": p_l,
                "price_upper": p_u,
                "liquidity": 1000000,
                "entry_price": price,
                "entry_time": time.time(),
                "entry_value_usd": 500.0,
                "fees_collected_usd": 0.0,
            }
            self.tracker.set_active_position(sim_pos)
            return {"status": "dry_run", "operation": "mint", "plan": plan, "position": sim_pos}

        # Live mint on-chain
        token0 = config.get_token_address(self.token0_symbol)
        token1 = config.get_token_address(self.token1_symbol)
        if int(token0, 16) > int(token1, 16):
            return {"status": "skipped", "operation": "mint",
                    "reason": f"Coppia {self.token0_symbol}/{self.token1_symbol} nell'ordine inverso a quello del pool: non supportata"}
        try:
            pool = self.v3_lp.get_pool_state(self.get_pool_address())
            price = lp_math.sqrt_price_x96_to_human_price(
                pool["sqrtPriceX96"], decimals0=self.token0_decimals, decimals1=self.token1_decimals)
            self._sync_live_position(price)
        except Exception as exc:
            return {"status": "error", "operation": "mint", "message": f"Pool o posizioni non leggibili: {exc}"}
        if self.tracker.active_position:
            return {"status": "skipped", "operation": "mint", "reason": "Posizione LP gia' aperta"}

        t1_bal = self.client.balance_of_float(token1)
        t0_bal = self.client.balance_of_float(token0)
        total_liquid = t1_bal + (t0_bal * price)
        min_cap = getattr(config, "MIN_LP_CAPITAL_USD", 5.0)

        if total_liquid < min_cap:
            logger.warning("Fondi insufficienti per mint LP on-chain: $%.2f USDC, %.4f WETH (totale: $%.2f < $%.2f)",
                           t1_bal, t0_bal, total_liquid, min_cap)
            return {
                "status": "skipped",
                "operation": "mint",
                "reason": f"Fondi insufficienti (${total_liquid:.2f} < ${min_cap:.2f})"
            }

        tick_l, tick_u, p_l, p_u = lp_math.calculate_range_ticks(
            price, w, self.fee_tier,
            decimals0=self.token0_decimals, decimals1=self.token1_decimals
        )

        try:
            # Porta i due token circa a meta': dopo un'uscita dal range il wallet ne ha uno solo
            excess = t1_bal - t0_bal * price
            if abs(excess) > total_liquid * 0.2:
                if excess > 0:
                    raw_in = int(excess / 2 * (10 ** self.token1_decimals))
                    route = self.uniswap.best_route(token1, token0, raw_in)
                else:
                    raw_in = int(-excess / 2 / price * (10 ** self.token0_decimals))
                    route = self.uniswap.best_route(token0, token1, raw_in)
                if route and route.amount_out > 0:
                    logger.info("Swappo circa $%.2f per comporre la coppia LP...", abs(excess) / 2)
                    self.uniswap.swap(route, slippage_bps=config.DEFAULT_SLIPPAGE_BPS)
                    time.sleep(2)
                    t1_bal = self.client.balance_of_float(token1)
                    t0_bal = self.client.balance_of_float(token0)

            # Senza rotta, o con saldi letti in ritardo dopo lo swap, si aprirebbe una posizione minuscola
            if min(t1_bal, t0_bal * price) < total_liquid * 0.2:
                raise BaseChainError("coppia LP non bilanciata, riprovo al prossimo ciclo")

            use_t1 = min(t1_bal * 0.95, 1000.0)
            use_t0 = min(t0_bal * 0.95, 1000.0 / price if price > 0 else 0.0)

            amt1_desired = int(use_t1 * (10 ** self.token1_decimals))
            amt0_desired = int(use_t0 * (10 ** self.token0_decimals))

            if amt0_desired <= 0 and amt1_desired <= 0:
                return {"status": "skipped", "operation": "mint", "reason": "Ammontari LP calcolati pari a 0"}

            tx = self.v3_lp.mint_position(
                token0=token0,
                token1=token1,
                fee=self.fee_tier,
                tick_lower=tick_l,
                tick_upper=tick_u,
                amount0_desired=amt0_desired,
                amount1_desired=amt1_desired,
            )
            # Il nodo RPC puo' vedere il nuovo NFT con ritardo; se non basta, lo registra il ciclo successivo
            for _ in range(5):
                try:
                    self._sync_live_position(price)
                except Exception as exc:
                    logger.warning("Nuova posizione non ancora leggibile: %s", exc)
                if self.tracker.active_position:
                    break
                time.sleep(2)
            return {
                "status": "success",
                "operation": "mint",
                "tx_hash": tx["tx_hash"],
                "range": [p_l, p_u],
                "position": self.tracker.active_position,
            }
        except Exception as exc:
            logger.error("Errore durante mint LP on-chain: %s", exc)
            return {
                "status": "error",
                "operation": "mint",
                "message": str(exc),
            }

    def _execute_recenter(self, action: Dict[str, Any], status: Dict[str, Any]) -> Dict[str, Any]:
        price = status["current_price"]
        w = action.get("new_range_width_pct", config.RANGE_WIDTH_PCT)
        old_pos = self.tracker.active_position or {}

        if self.paper:
            res = self.paper.close_and_recenter(price, w)
            if res.get("status") == "success":
                self.tracker.record_recenter(old_pos, res["new_position"])
            return res

        if config.DRY_RUN:
            tick_l, tick_u, p_l, p_u = lp_math.calculate_range_ticks(
                price, w, self.fee_tier,
                decimals0=self.token0_decimals, decimals1=self.token1_decimals
            )
            plan = f"decreaseLiquidity + collect old NFT -> swap balances -> mint new NFT [${p_l:.2f} - ${p_u:.2f}]"
            new_pos = dict(old_pos, price_lower=p_l, price_upper=p_u, tick_lower=tick_l, tick_upper=tick_u, entry_price=price)
            self.tracker.record_recenter(old_pos, new_pos)
            return {"status": "dry_run", "operation": "recenter", "plan": plan, "new_position": new_pos}

        # Live on-chain recenter
        tid = old_pos.get("token_id")
        if not tid:
            return {"status": "error", "reason": "Nessun tokenId registrato per la posizione attiva"}

        fees = self._fees_of(old_pos)
        old_pos = dict(old_pos)
        tx_col = self._withdraw_all(tid)
        self.tracker.record_fee_collected(fees)
        self.tracker.set_active_position(None)

        mint_res = self._execute_mint(dict(action, range_width_pct=w), status)
        if mint_res.get("status") != "success":
            return {
                "status": "error",
                "operation": "recenter",
                "message": "Posizione chiusa, fondi nel wallet, nuova posizione non aperta: "
                           f"{mint_res.get('message') or mint_res.get('reason')}",
            }
        self.tracker.record_recenter(old_pos, self.tracker.active_position)
        return {
            "status": "success",
            "operation": "recenter",
            "collect_tx": tx_col,
            "fees_collected_usd": fees,
            "new_position": self.tracker.active_position,
        }

    def _execute_collect(self, action: Dict[str, Any], status: Dict[str, Any]) -> Dict[str, Any]:
        price = status["current_price"]
        if self.paper:
            res = self.paper.collect_fees_only(price)
            if res.get("status") == "success":
                self.tracker.record_fee_collected(res.get("amount_usd", 0.0))
            return res

        if config.DRY_RUN:
            amt = action.get("amount_usd", 0.0)
            self.tracker.record_fee_collected(amt)
            return {"status": "dry_run", "operation": "collect_fees", "amount_usd": amt}

        pos = self.tracker.active_position or {}
        tid = pos.get("token_id")
        if not tid:
            return {"status": "error", "reason": "Nessun tokenId attivo"}

        fees = self._fees_of(pos)
        tx_col = self.v3_lp.collect_fees(tid)
        self.tracker.record_fee_collected(fees)
        return {"status": "success", "operation": "collect_fees", "tx": tx_col, "amount_usd": fees}

    def release_funds(self, target_usdc: float = 0.0) -> Dict[str, Any]:
        """
        Chiude la posizione LP e converte in USDC quello che ne esce. Chiude sempre tutto,
        anche se `target_usdc` e' piu' basso.
        """
        self._status_cache = None
        if self.paper:
            before = float(self.paper.balances.get("USDC", 0.0))
            price, _ = self.get_current_price_and_tick()
            if self.paper.active_position:
                self.tracker.record_fee_collected(self.paper.close_position(price))
                self.tracker.set_active_position(None)
            sold = float(self.paper.balances.get(self.token0_symbol, 0.0))
            self.paper.balances[self.token0_symbol] = 0.0
            usdc = float(self.paper.balances.get("USDC", 0.0)) + sold * price
            self.paper.balances["USDC"] = usdc
            self.paper.save()
            return {
                "status": "success",
                "message": f"Posizione LP virtuale chiusa. Saldo USDC: ${usdc:.2f}",
                "usdc_balance": round(usdc, 2),
                "released_usd": round(usdc - before, 2),
            }

        if config.DRY_RUN:
            return {"status": "dry_run", "message": "DRY_RUN attivo: nessuna transazione inviata", "released_usd": 0.0}

        before = self.client.balance_of_float(config.USDC)
        try:
            self._sync_live_position(self.get_current_price_and_tick()[0])
            pos = self.tracker.active_position
            if pos:
                self._withdraw_all(pos["token_id"])
                self.tracker.record_fee_collected(self._fees_of(pos))
                self.tracker.set_active_position(None)

            for sym in (self.token0_symbol, self.token1_symbol):
                token = config.get_token_address(sym)
                raw = self.client.balance_of(token) if sym != "USDC" else 0
                if raw <= 0:
                    continue
                route = self.uniswap.best_route(token, config.USDC, raw)
                if not route:
                    raise BaseChainError(f"nessuna rotta {sym} -> USDC")
                if route.amount_out >= 1_000_000:  # sotto $1 il gas non vale lo swap
                    self.uniswap.swap(route, slippage_bps=config.DEFAULT_SLIPPAGE_BPS)
        except Exception as exc:
            logger.error("Svincolo fondi LP non completato: %s", exc)
            return {"status": "error", "message": f"Svincolo fondi LP non completato: {exc}", "released_usd": 0.0}

        usdc = self.client.balance_of_float(config.USDC)
        return {
            "status": "success",
            "message": f"Fondi LP convertiti in USDC. Saldo attuale: ${usdc:.2f}",
            "usdc_balance": round(usdc, 2),
            "released_usd": round(usdc - before, 2),
        }
