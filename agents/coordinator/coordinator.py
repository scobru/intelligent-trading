"""
Master Coordinator Loop: Il cervello orchestratore dell'ecosistema ITA su Base.
Esegue periodicamente i controlli di telemetria, regime macro, gestione del rischio,
gas balancing, ribilanciamento dei capitali e trigger dei cicli degli agenti.
"""

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict

import config
import db_utils
from agent_client import AgentClient
from ai_strategist import AiStrategist
from capital_allocator import CapitalAllocator
from gas_balancer import GasBalancer
from regime_detector import RegimeDetector
from risk_engine import RiskEngine
from treasury import Treasury

# Configurazione UTF-8 universale (Windows e Linux Docker)
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Configurazione logging con flush immediato su sys.stdout
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger("coordinator")

class Coordinator:
    def __init__(self):
        db_utils.init_db()
        self.treasury = Treasury()
        self.agent_client = AgentClient()
        self.treasury.agent_client = self.agent_client
        self.regime_detector = RegimeDetector()
        self.ai_strategist = AiStrategist()
        self.capital_allocator = CapitalAllocator()
        self.risk_engine = RiskEngine()
        self.gas_balancer = GasBalancer(w3=self.treasury.w3)

    @staticmethod
    def _fallback_eth_price(agents_status: Dict[str, Dict[str, Any]]) -> float:
        """Recupera l'ultimo prezzo ETH noto dagli agenti o dall'ultimo snapshot SQLite."""
        for aid in ("dca", "lp", "perp", "degen"):
            raw = (agents_status.get(aid) or {}).get("raw") or {}
            if not isinstance(raw, dict):
                continue
            prices = raw.get("prices") if isinstance(raw.get("prices"), dict) else {}
            for key in ("ETH", "WETH"):
                val = float(prices.get(key) or 0.0)
                if val > 0:
                    return val
            # LP: the pool may not be WETH, and on RPC errors its price is a placeholder
            token0 = (raw.get("pool") or {}).get("token0") or "WETH"
            if token0 == "WETH" and not raw.get("error") and float(raw.get("current_price") or 0.0) > 0:
                return float(raw["current_price"])
            for ind in raw.get("indicators") or []:
                if isinstance(ind, dict) and str(ind.get("ticker") or "").upper() == "ETH":
                    val = float(ind.get("price") or 0.0)
                    if val > 0:
                        return val
        try:
            conn = db_utils.get_connection()
            row = conn.execute(
                "SELECT details_json FROM portfolio_snapshots ORDER BY id DESC LIMIT 1;"
            ).fetchone()
            conn.close()
            if row and row["details_json"]:
                details = json.loads(row["details_json"])
                for section in ("regime_data", "risk_data", "treasury"):
                    val = float((details.get(section) or {}).get("eth_price") or 0.0)
                    if val > 0:
                        return val
        except Exception:
            pass
        return 0.0

    ZERO_ALLOCATION_PAUSE_REASON = "Coordinator: allocazione paper $0"

    def _sync_zero_allocation_pauses(self, agents_status: Dict[str, Dict[str, Any]]) -> None:
        """Paper: an agent with $0 in the ledger would keep simulating trades on its own book.
        Pause it; resume it once it is funded again (only pauses set here, not manual ones)."""
        for aid, st in agents_status.items():
            if not st.get("online") or "paper_allocation_usd" not in st:
                continue
            alloc = float(st.get("paper_allocation_usd") or 0.0)
            paused = bool(st.get("is_paused"))
            reason = str((st.get("pause_info") or {}).get("reason", ""))
            if alloc < 1.0 and not paused:
                logger.info("   -> %s ha allocazione $0: messo in pausa.", aid.upper())
                self.agent_client.pause_agent(aid, reason=self.ZERO_ALLOCATION_PAUSE_REASON)
            elif alloc >= 1.0 and paused and reason == self.ZERO_ALLOCATION_PAUSE_REASON:
                logger.info("   -> %s di nuovo finanziato ($%.2f): ripreso.", aid.upper(), alloc)
                self.agent_client.resume_agent(aid)

    BREAKER_CONFIRM_SECONDS = 30

    def _read_agents(self) -> Dict[str, Dict[str, Any]]:
        """Stato degli agenti; per chi non risponde valgono gli ultimi saldi noti, non $0
        (un agente in riavvio sembrerebbe una perdita e farebbe scattare il circuit breaker)."""
        statuses = self.agent_client.get_all_statuses()
        missing = [aid for aid, st in statuses.items()
                   if not st.get("online") and not st.get("equity_usd") and not st.get("gas_eth")]
        if missing:
            last_agents = db_utils.get_last_snapshot_details().get("agents") or {}
            for aid in missing:
                last = last_agents.get(aid) or {}
                for key in ("equity_usd", "balance_usd", "gas_eth", "positions", "positions_count", "raw", "paper_scale"):
                    if key in last:
                        statuses[aid][key] = last[key]
                if last.get("equity_usd") or last.get("gas_eth"):
                    logger.warning("   -> %s non risponde: uso gli ultimi saldi noti ($%.2f).",
                                   aid.upper(), float(last.get("equity_usd") or 0.0))
        return statuses

    def _evaluate_risk(self, agents_status: Dict[str, Dict[str, Any]], treasury_bals: Dict[str, Any],
                       eth_price: float) -> Dict[str, Any]:
        return self.risk_engine.evaluate_portfolio_risk(
            agents_status=agents_status,
            treasury_cash_usd=treasury_bals.get("usdc", 0.0),
            treasury_eth=treasury_bals.get("eth", 0.0),
            eth_price=eth_price
        )

    def run_cycle(self) -> Dict[str, Any]:
        """Esegue un ciclo completo di coordinamento e telemetria."""
        cycle_start = time.time()
        logger.info("==================================================================")
        logger.info("🚀 AVVIO CICLO COORDINATORE MASTER (Base L2)")
        logger.info("==================================================================")

        logger.info("Livello di rischio: %s (pausa di tutti i bot a -%.1f%% in 24h, spostamento AI max %.0f%%, "
                    "Perp con capitale piccolo %.0f-%.0f%%)", config.RISK_LEVEL.upper(),
                    config.MAX_PORTFOLIO_DRAWDOWN_24H_PCT, config.MAX_PERFORMANCE_WEIGHT_SHIFT * 100,
                    config.SMALL_CAPITAL_PERP_MIN_WEIGHT * 100, config.SMALL_CAPITAL_PERP_MAX_WEIGHT * 100)

        # 1. Recupero telemetria dai 5 agenti subordinati
        logger.info("1/8 Interrogazione dei %d agenti...", len(config.AGENTS))
        agents_status = self._read_agents()
        # Timestamp di misura delle equity pre-riallocazione (Step 7 scrive rebalance_operations dopo)
        cycle_ts = datetime.now(timezone.utc).isoformat()
        online_count = sum(1 for a in agents_status.values() if a.get("online"))
        offline = [aid for aid, a in agents_status.items() if not a.get("online")]
        logger.info("   -> %d/%d agenti online e operativi.%s", online_count, len(config.AGENTS),
                    f" Offline: {', '.join(offline)}" if offline else "")

        # 2. Analisi Macro e Regime di Mercato
        logger.info("2/8 Rilevamento Regime di Mercato e Prezzi Asset...")
        regime_data = self.regime_detector.detect_regime()
        regime = regime_data["regime"]
        eth_price = float(regime_data.get("eth_price", 0.0) or 0.0)
        if eth_price <= 0:
            eth_price = self._fallback_eth_price(agents_status)
            if eth_price > 0:
                regime_data["eth_price"] = eth_price
        if eth_price <= 0:
            eth_price = 2650.0
        logger.info("   -> Regime: %s (Fear & Greed: %d, %s) | Prezzo ETH: $%.2f",
                    regime, regime_data["fear_and_greed"], regime_data["fear_and_greed_label"], eth_price)

        # Pre-popola il target_pct di base (matrice di regime, pre-AI/pruning) su ogni agente:
        # il Gas Balancer (step 4) ne ha bisogno per riconoscere i bot strutturalmente dormienti
        # (target 0%) e non sprecare ETH di refuel su di essi, prima che il CapitalAllocator
        # (step 7) calcoli il piano definitivo con pesi dinamici AI e pruning del capitale.
        manual_weights = db_utils.get_manual_weights()
        if manual_weights:
            logger.info("   -> Quote scelte dall'utente: %s", manual_weights)
        base_regime_weights = manual_weights or config.REGIME_TARGET_WEIGHTS.get(regime, config.REGIME_TARGET_WEIGHTS["BALANCED"])
        for agent_id, agent_st in agents_status.items():
            agent_st["target_pct"] = base_regime_weights.get(agent_id, 1.0)

        # 3. Lettura saldi Master Treasury con controvalore totale
        logger.info("3/8 Calcolo saldi Master Treasury con controvalore ETH...")
        treasury_bals = self.treasury.get_treasury_balances(eth_price=eth_price)
        treasury_usdc = treasury_bals.get("usdc", 0.0)
        treasury_eth = treasury_bals.get("eth", 0.0)
        treasury_eth_usd = treasury_bals.get("eth_usd", 0.0)
        self.treasury.eth_price = eth_price
        treasury_total_usd = treasury_bals.get("total_usd", treasury_usdc + treasury_eth_usd)
        logger.info("   -> Master Treasury: $%.2f USDC + %.4f ETH ($%.2f) = Valore Totale $%.2f",
                    treasury_usdc, treasury_eth, treasury_eth_usd, treasury_total_usd)

        # 4. Gas Balancing & Refuel automatico
        logger.info("4/8 Verifica riserve Gas ETH su Base...")
        gas_report = self.gas_balancer.check_wallets_gas(agents_status, treasury_executor=self.treasury)
        if gas_report["refuels_performed"] > 0:
            logger.info("   -> Eseguiti %d refuel di gas (Totale: %.4f ETH).",
                        gas_report["refuels_performed"], gas_report["total_eth_sent"])

        # 5. Valutazione Rischio Globale, Delta Netto e Circuit Breaker
        logger.info("5/8 Valutazione del Rischio e Delta Netto (inclusi ETH fee di tutti i bot)...")
        risk_data = self._evaluate_risk(agents_status, treasury_bals, eth_price)
        if risk_data["circuit_breaker_active"]:
            # Una lettura RPC sbagliata non e' una perdita: si ferma tutto solo se la seconda conferma
            logger.warning("   -> Drawdown 24h %.2f%%: rileggo i saldi tra %ds prima di fermare i bot.",
                           risk_data["pnl_24h_pct"], self.BREAKER_CONFIRM_SECONDS)
            time.sleep(self.BREAKER_CONFIRM_SECONDS)
            cycle_ts = datetime.now(timezone.utc).isoformat()
            agents_status = self._read_agents()
            treasury_bals = self.treasury.get_treasury_balances(eth_price=eth_price)
            treasury_usdc = treasury_bals["usdc"]
            risk_data = self._evaluate_risk(agents_status, treasury_bals, eth_price)
            online_count = sum(1 for a in agents_status.values() if a.get("online"))
            logger.warning("   -> Seconda lettura: treasury $%.2f; %s", treasury_bals["total_usd"],
                           "; ".join(f"{aid.upper()} ${st['total_val_usd']:.2f}" for aid, st in agents_status.items()))
        logger.info("   -> Net Worth Totale: $%.2f (Fondi + Gas ETH: %.4f ETH) | PnL 24h: $%.2f (%.2f%%)",
                    risk_data["total_net_worth_usd"], risk_data.get("total_gas_eth", 0.0), risk_data["pnl_24h_usd"], risk_data["pnl_24h_pct"])
        logger.info("   -> Delta Netto: $%.2f (Ratio: %.1f%%) | Rischio: %s",
                    risk_data["net_delta_usd"], risk_data["net_delta_ratio"] * 100, risk_data["risk_level"])

        if risk_data["warnings"]:
            for w in risk_data["warnings"]:
                logger.warning("   [ALERT] %s", w)

        # Se il Circuit Breaker e' scattato, arresto precauzionale di tutti i bot
        if risk_data.get("circuit_breaker_active"):
            logger.warning("🚨 [CIRCUIT BREAKER ATTIVO] Drawdown critico: invio STOP di emergenza a tutti i bot.")
            self.agent_client.emergency_stop_all(
                reason=f"Circuit Breaker attivato dal Coordinator (drawdown 24h: {risk_data.get('pnl_24h_pct', 0.0):.2f}%)"
            )

        # 6. Analisi AI Strategist & Performance Ranking
        logger.info("6/8 Analisi AI Strategist (OpenRouter / Gemini / Fallback Deterministico)...")
        ai_report = self.ai_strategist.analyze_and_optimize(
            regime_data=regime_data,
            agents_status=agents_status,
            treasury_balances=treasury_bals,
            risk_data=risk_data
        )
        if ai_report.get("best_strategy") and ai_report.get("worst_strategy"):
            logger.info("   -> AI Performance Ranking: Best '%s' | Worst '%s'",
                        ai_report.get("best_strategy"), ai_report.get("worst_strategy"))
        if ai_report.get("reasoning"):
            brief = ai_report.get("reasoning").split("\n")[0][:120]
            logger.info("   -> AI Briefing: %s", brief)

        # 6b. Arricchimento agenti con PnL storico (percentuale di guadagno)
        try:
            agents_pnl = db_utils.get_agents_historical_pnl()
            for agent_id, pnl_data in agents_pnl.items():
                if agent_id in agents_status:
                    agents_status[agent_id]["pnl_usd"] = pnl_data.get("pnl_usd", 0.0)
                    agents_status[agent_id]["pnl_pct"] = pnl_data.get("pnl_pct")
                    agents_status[agent_id]["initial_equity_usd"] = pnl_data.get("initial_equity_usd", 0.0)
                    agents_status[agent_id]["snapshots_count"] = pnl_data.get("snapshots_count", 0)
        except Exception as exc:
            logger.debug("PnL storico agenti non disponibile: %s", exc)

        # 7. Calcolo Allocazione Capitale e Piani di Ribilanciamento
        logger.info("7/8 Calcolo allocazione capitale per regime %s...", regime)
        alloc_plan = self.capital_allocator.compute_allocation_plan(
            regime=regime,
            agents_status=agents_status,
            treasury_cash_usd=treasury_usdc,
            dynamic_weights=ai_report.get("dynamic_weights"),
            manual_weights=manual_weights
        )

        if alloc_plan.get("pruned_notes"):
            for p_note in alloc_plan["pruned_notes"]:
                logger.info("   -> [Soglia Minima] %s", p_note)

        executed_actions = 0
        if not alloc_plan["rebalance_needed"]:
            # Senza questa riga un drift sotto soglia (es. Perp da finanziare) non lascia traccia nel log
            gaps = [
                f"{aid.upper()} target ${a['target_usd']:.2f} / attuale ${a['actual_usd']:.2f}"
                for aid, a in alloc_plan.get("allocations", {}).items() if abs(a.get("drift_usd", 0.0)) >= 1.0
            ]
            logger.info("   -> Nessuna azione di ribilanciamento (soglie: drift >= $%.2f e >= %.1f%%). %s",
                        config.MIN_REBALANCE_USD, config.REBALANCE_THRESHOLD_PCT, "; ".join(gaps) or "Allocazioni in linea.")
        if alloc_plan["rebalance_needed"]:
            logger.info("   -> Rilevate %d azioni di ribilanciamento consigliate:", len(alloc_plan["actions"]))
            for act in alloc_plan["actions"]:
                logger.info("      • %s: $%.2f (%s -> %s): %s",
                            act.get("action"), act.get("amount_usd"), act.get("from_agent"), act.get("to_agent"), act.get("reason"))

            # Esecuzione se abilitato AUTO_REBALANCE e non in blocco di emergenza
            if config.AUTO_REBALANCE and online_count < len(config.AGENTS):
                # An agent that is down or still starting reads as $0 and would be "funded".
                logger.warning("   -> AUTO_REBALANCE sospeso: %d/%d agenti online, dati incompleti.",
                               online_count, len(config.AGENTS))
            elif config.AUTO_REBALANCE and treasury_bals.get("stale"):
                logger.warning("   -> AUTO_REBALANCE sospeso: saldi della Master Treasury non leggibili.")
            elif config.AUTO_REBALANCE and not risk_data["circuit_breaker_active"]:
                logger.info("   -> AUTO_REBALANCE attivo. Esecuzione trasferimenti...")
                for act in alloc_plan["actions"]:
                    ok = self.treasury.execute_rebalance_action(act, agents_status, agent_client=self.agent_client)
                    if ok:
                        executed_actions += 1
            else:
                logger.info("   -> AUTO_REBALANCE disattivato (modalita' solo monitoraggio).")

        if executed_actions:
            # Re-read after this cycle's transfers: otherwise the snapshot keeps the pre-transfer
            # allocations while the agent dashboards already show the new ones. The timestamp moves
            # too, so the PnL sees these transfers as already reflected in the snapshot equity.
            cycle_ts = datetime.now(timezone.utc).isoformat()
            agents_status = self._read_agents()
            treasury_bals = self.treasury.get_treasury_balances(eth_price=eth_price)
            risk_data = self._evaluate_risk(agents_status, treasury_bals, eth_price)

        if config.PAPER_TRADING:
            self._sync_zero_allocation_pauses(agents_status)

        if executed_actions:
            # Shares and drift after the transfers; the actions stay the ones just executed
            alloc_plan["allocations"] = self.capital_allocator.compute_allocation_plan(
                regime=regime,
                agents_status=agents_status,
                treasury_cash_usd=treasury_bals.get("usdc", 0.0),
                dynamic_weights=ai_report.get("dynamic_weights"),
                manual_weights=manual_weights
            )["allocations"]

        # 8. Salvataggio snapshot SQLite
        logger.info("8/8 Archiviazione snapshot di portafoglio...")
        consolidated_snapshot = {
            "timestamp": cycle_ts,
            "total_net_worth_usd": risk_data["total_net_worth_usd"],
            "regime": regime,
            "fear_and_greed": regime_data["fear_and_greed"],
            "circuit_breaker_active": risk_data["circuit_breaker_active"],
            "pnl_24h_usd": risk_data["pnl_24h_usd"],
            "pnl_24h_pct": risk_data["pnl_24h_pct"],
            "risk_data": risk_data,
            "regime_data": regime_data,
            "treasury": treasury_bals,
            "agents": agents_status,
            "allocation_plan": alloc_plan,
            "gas_report": gas_report,
            "ai_strategist": ai_report,
            "cycle_duration_seconds": round(time.time() - cycle_start, 2)
        }
        snap_id = db_utils.save_portfolio_snapshot(consolidated_snapshot)
        logger.info("   -> Snapshot #%d archiviato con successo in SQLite.", snap_id)

        # Notifica Telegram se configurato
        try:
            from telegram_bot import send_cycle_summary
            send_cycle_summary(consolidated_snapshot)
        except Exception as e:
            logger.debug("Telegram notification skipped: %s", e)

        logger.info("✅ CICLO COORDINATORE COMPLETATO IN %.2f SECONDI.\n", time.time() - cycle_start)
        return consolidated_snapshot

    def start_loop(self):
        """Avvia il demone a intervalli regolari."""
        logger.info("Avvio demone Coordinator a intervalli di %d secondi...", config.INTERVAL_SECONDS)
        while True:
            try:
                self.run_cycle()
            except Exception as exc:
                logger.error("Errore critico durante il ciclo: %s", exc, exc_info=True)
                db_utils.log_error("CRITICAL_CYCLE_ERROR", str(exc), source="coordinator_loop")

            logger.info("Prossimo ciclo tra %d secondi. In attesa...", config.INTERVAL_SECONDS)
            time.sleep(config.INTERVAL_SECONDS)

    def pause_agent(self, agent_id: str, reason: str = "") -> Dict[str, Any]:
        """Mette in pausa un agente subordinato."""
        return self.agent_client.pause_agent(agent_id, reason)

    def resume_agent(self, agent_id: str) -> Dict[str, Any]:
        """Riattiva un agente subordinato."""
        return self.agent_client.resume_agent(agent_id)

    def emergency_stop(self, reason: str = "Blocco di emergenza manuale dal Coordinator") -> Dict[str, Any]:
        """Blocco di emergenza: mette in pausa tutti i 5 agenti."""
        return self.agent_client.emergency_stop_all(reason)

    def resume_all(self) -> Dict[str, Any]:
        """Ripresa globale: riattiva tutti i 5 agenti."""
        return self.agent_client.resume_all()

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Master Coordinator per la suite ITA.")
    parser.add_argument("--once", action="store_true", help="Esegue un solo ciclo e termina.")
    args = parser.parse_args()

    coord = Coordinator()
    if args.once:
        coord.run_cycle()
    else:
        coord.start_loop()
