"""
Algoritmo di Allocazione e Ribilanciamento del Capitale.
Determina i pesi target in base al regime di mercato e genera piani di trasferimento
tra gli agenti per riallineare le quote operative (profit sweeping, liquidity injections, safe haven).
"""

import logging
from typing import Any, Dict, List, Optional, Tuple

import config

logger = logging.getLogger(__name__)

class CapitalAllocator:
    def __init__(self):
        self.target_matrices = config.REGIME_TARGET_WEIGHTS
        self.min_rebalance_usd = config.MIN_REBALANCE_USD
        self.rebalance_threshold_pct = config.REBALANCE_THRESHOLD_PCT
        self.min_viable_caps = getattr(config, "AGENT_MIN_VIABLE_CAPITAL", {
            "lp": 50.0,
            "perp": 15.0,
            "degen": 15.0,
            "dca": 10.0,
            "yield": 50.0
        })
        self.enable_pruning = getattr(config, "ENABLE_CAPITAL_PRUNING", True)
        self.enable_idle_sweep = getattr(config, "ENABLE_IDLE_CAPITAL_SWEEP", True)
        self.liquidate_zero_target = getattr(config, "ENABLE_ZERO_TARGET_LIQUIDATION", True)
        self.small_cap_perp_boost = getattr(config, "SMALL_CAPITAL_PERP_BOOST", True)
        self.small_cap_threshold = getattr(config, "SMALL_CAPITAL_THRESHOLD_USD", 300.0)
        self.small_cap_perp_min_w = getattr(config, "SMALL_CAPITAL_PERP_MIN_WEIGHT", 0.20)
        self.small_cap_perp_max_w = getattr(config, "SMALL_CAPITAL_PERP_MAX_WEIGHT", 0.40)

    def apply_small_capital_perp_boost(
        self,
        base_weights: Dict[str, float],
        total_net_worth: float,
        agents_status: Optional[Dict[str, Dict[str, Any]]] = None
    ) -> Tuple[Dict[str, float], Optional[str]]:
        """
        Con capitale piccolo il Perp e' l'unica strategia che, grazie alla leva, raggiunge il nozionale minimo
        con pochi dollari: gli garantisce una quota minima (almeno la soglia operativa) prelevandola
        proporzionalmente dalle altre strategie, invece di lasciarlo potare e tenere tutto fermo in DCA.
        """
        weights = {k: float(v) for k, v in base_weights.items()}
        if (not self.small_cap_perp_boost or "perp" not in weights
                or total_net_worth <= 0 or total_net_worth >= self.small_cap_threshold):
            return weights, None
        st = (agents_status or {}).get("perp", {})
        if st and st.get("online") is False:
            return weights, None

        min_cap = self.min_viable_caps.get("perp", 0.0)
        min_w = min_cap / total_net_worth
        if min_w > self.small_cap_perp_max_w:
            return weights, None  # Il minimo operativo supera il tetto di rischio: decide il pruning standard
        old_w = weights["perp"]
        target_w = max(old_w, min(self.small_cap_perp_max_w, max(self.small_cap_perp_min_w, min_w)))
        if target_w <= old_w:
            return weights, None

        others_sum = sum(w for aid, w in weights.items() if aid != "perp" and w > 0)
        if others_sum > 0:
            scale = max(0.0, (1.0 - target_w)) / others_sum
            for aid in weights:
                if aid != "perp":
                    weights[aid] = weights[aid] * scale
        weights["perp"] = target_w
        note = (
            f"PERP potenziato {old_w * 100:.0f}% -> {target_w * 100:.0f}% (capitale ${total_net_worth:.2f} "
            f"< ${self.small_cap_threshold:.0f}): la leva rende operativo il capitale ridotto"
        )
        logger.info("   [SMALL CAPITAL BOOST] %s", note)
        return weights, note

    def adjust_weights_for_viability(
        self,
        base_weights: Dict[str, float],
        total_net_worth: float,
        agents_status: Optional[Dict[str, Dict[str, Any]]] = None
    ) -> Tuple[Dict[str, float], List[str]]:
        """
        Adatta i pesi target in base alle soglie minime di capitale operativo di ciascun bot.
        Se un bot riceverebbe un capitale inferiore alla sua soglia minima operativa
        (es. LP < $50), e non ha posizioni attive né saldo sufficiente,
        il suo peso viene azzerato e ridistribuito proporzionalmente sulle altre strategie attive.
        I bot già operativi con posizioni aperte o saldo >= soglia (es. Perp) vengono mantenuti attivi.
        """
        if not self.enable_pruning or total_net_worth <= 0:
            return dict(base_weights), []

        weights = {k: float(v) for k, v in base_weights.items()}
        pruned_notes: List[str] = []

        max_iterations = len(weights)
        for _ in range(max_iterations):
            below_threshold = []
            for agent_id, w in weights.items():
                if w <= 0.0:
                    continue
                min_cap = self.min_viable_caps.get(agent_id, 0.0)
                target_usd = total_net_worth * w
                if target_usd < min_cap:
                    shortfall = min_cap - target_usd
                    st = agents_status.get(agent_id, {}) if agents_status else {}
                    pos_cnt = int(st.get("positions_count", 0))
                    actual_usd = float(st.get("equity_usd", 0.0) or st.get("balance_usd", 0.0) or 0.0)
                    is_active_or_funded = (pos_cnt > 0 or actual_usd >= min_cap) and (min_cap <= total_net_worth)

                    below_threshold.append((agent_id, w, target_usd, min_cap, shortfall, is_active_or_funded))

            if not below_threshold:
                break

            active_agents = [aid for aid, w in weights.items() if w > 0.0]
            if len(active_agents) <= 1:
                break

            # Se tutti gli agenti sotto soglia sono già attivi/finanziati (es. Perp con trade aperto),
            # aumentiamo il loro peso al minimo sostenibile prelevando da Yield o altre strategie capienti
            prunable = [item for item in below_threshold if not item[5]]
            if not prunable:
                # Tutti i bot sotto soglia hanno posizioni o capitale sufficiente: adeguamento pesi
                for item in below_threshold:
                    aid, w, target_usd, min_cap, _, _ = item
                    needed_w = min_cap / total_net_worth
                    weights[aid] = max(weights[aid], needed_w)
                break

            # Chi ha un min_cap > total_net_worth non potrà mai essere finanziato dal portafoglio attuale
            impossible = [item for item in prunable if item[3] > total_net_worth]
            if impossible:
                target_to_prune = sorted(impossible, key=lambda x: x[3], reverse=True)[0]
            else:
                target_to_prune = sorted(prunable, key=lambda x: x[2] / max(x[3], 0.01))[0]

            agent_to_prune = target_to_prune[0]
            pruned_w = weights[agent_to_prune]
            weights[agent_to_prune] = 0.0
            note = (
                f"{agent_to_prune.upper()} disattivato: target ${target_to_prune[2]:.2f} "
                f"< minimo operativo ${target_to_prune[3]:.0f} (portafoglio: ${total_net_worth:.2f})"
            )
            pruned_notes.append(note)
            logger.info("   [CAPITAL PRUNING] %s", note)

            # Ridistribuisci proporzionalmente tra i rimanenti con peso > 0
            remaining_sum = sum(w for aid, w in weights.items() if aid != agent_to_prune and w > 0.0)
            if remaining_sum > 0:
                for aid in weights:
                    if weights[aid] > 0.0:
                        weights[aid] += (weights[aid] / remaining_sum) * pruned_w
            elif "degen" in weights and weights.get("degen", 0.0) > 0:
                weights["degen"] = 1.0
            elif "dca" in weights:
                weights["dca"] = 1.0
            elif "yield" in weights:
                weights["yield"] = 1.0

        total_w = sum(weights.values())
        if total_w > 0:
            for aid in weights:
                weights[aid] = round(weights[aid] / total_w, 4)

        return weights, pruned_notes

    @staticmethod
    def _sweepable_usd(st: Dict[str, Any], fallback: float) -> float:
        """USDC effettivamente trasferibili da un bot: senza posizioni aperte non c'e' nulla da svincolare,
        quindi conta solo il saldo USDC liquido (l'equity puo' includere gas ETH o residui non trasferibili
        e generare sweep che il Treasury salta a ogni ciclo)."""
        if int(st.get("positions_count", 0)) == 0 and "balance_usd" in st:
            return float(st.get("balance_usd") or 0.0)
        return fallback

    def compute_allocation_plan(
        self,
        regime: str,
        agents_status: Dict[str, Dict[str, Any]],
        treasury_cash_usd: float = 0.0,
        dynamic_weights: Optional[Dict[str, float]] = None,
        manual_weights: Optional[Dict[str, float]] = None
    ) -> Dict[str, Any]:
        """Calcola l'allocazione target, gli scostamenti correnti e le azioni di ribilanciamento.
        manual_weights: quote scelte dall'utente, al posto di quelle AI e senza la quota minima Perp."""
        raw_weights = manual_weights or dynamic_weights or self.target_matrices.get(regime, self.target_matrices["BALANCED"])
        if regime == "BEAR_PANIC":
            # degen/lp are never funded in panic (rule below): a target > 0 would be a drift that never closes
            raw_weights = {k: (0.0 if k in ("degen", "lp") else v) for k, v in raw_weights.items()}
            tot = sum(raw_weights.values())
            if tot > 0:
                raw_weights = {k: v / tot for k, v in raw_weights.items()}
            elif manual_weights:  # scelti solo degen/lp: tutti a zero farebbe liquidare ogni bot
                return self.compute_allocation_plan(regime, agents_status, treasury_cash_usd, dynamic_weights)

        # Net Worth allocabile: solo USDC/equity operativa dei bot + cassa USDC del master.
        # Il gas ETH e' escluso: i transfer muovono solo USDC, includerlo gonfia il drift
        # e genera rebalance che non possono mai chiudersi.
        agents_equity = {}
        total_agents_equity = 0.0
        for agent_id, st in agents_status.items():
            tot_agent = float(st.get("equity_usd", 0.0) or st.get("balance_usd", 0.0) or 0.0)
            agents_equity[agent_id] = tot_agent
            total_agents_equity += tot_agent

        total_net_worth = total_agents_equity + treasury_cash_usd

        # Se il portafoglio e' a zero (primo avvio), evitiamo divisioni per zero
        if total_net_worth <= 0:
            return {
                "regime": regime,
                "total_net_worth_usd": 0.0,
                "rebalance_needed": False,
                "allocations": {},
                "actions": [],
                "pruned_notes": []
            }

        # Applica il filtro di sostenibilità operativa / pruning del capitale (con awareness dello stato attivo)
        boosted_weights, boost_note = (raw_weights, None) if manual_weights else (
            self.apply_small_capital_perp_boost(raw_weights, total_net_worth, agents_status))
        weights, pruned_notes = self.adjust_weights_for_viability(boosted_weights, total_net_worth, agents_status=agents_status)
        if boost_note:
            pruned_notes.insert(0, boost_note)

        allocations = {}
        overweight = []
        underweight = []
        min_sweep_idle = getattr(config, "MIN_SWEEP_IDLE_USD", 1.0)

        for agent_id, target_pct in weights.items():
            actual_usd = agents_equity.get(agent_id, 0.0)
            actual_pct = actual_usd / total_net_worth if total_net_worth > 0 else 0.0
            target_usd = total_net_worth * target_pct
            drift_usd = actual_usd - target_usd
            drift_pct = (actual_pct - target_pct) * 100.0

            min_cap = self.min_viable_caps.get(agent_id, 0.0)
            is_pruned = (target_pct == 0.0 and raw_weights.get(agent_id, 0.0) > 0.0)
            is_viable = (target_usd >= min_cap or target_usd == 0.0)

            allocations[agent_id] = {
                "target_pct": round(target_pct, 4),
                "actual_pct": round(actual_pct, 4),
                "target_usd": round(target_usd, 2),
                "actual_usd": round(actual_usd, 2),
                "drift_usd": round(drift_usd, 2),
                "drift_pct": round(drift_pct, 2),
                "min_viable_usd": min_cap,
                "pruned": is_pruned,
                "is_viable": is_viable
            }

            is_zero_target_with_funds = (target_pct == 0.0 and actual_usd >= min_sweep_idle)

            if drift_usd > self.min_rebalance_usd and drift_pct > self.rebalance_threshold_pct:
                overweight.append((agent_id, drift_usd))
            elif is_zero_target_with_funds:
                overweight.append((agent_id, actual_usd))
            elif drift_usd < -self.min_rebalance_usd and drift_pct < -self.rebalance_threshold_pct:
                underweight.append((agent_id, abs(drift_usd)))

        def largest_other(source: str) -> str:
            """Destinazione quando ne' degen ne' dca hanno una quota."""
            return max((aid for aid in weights if aid != source), key=lambda aid: weights[aid], default="yield")

        actions: List[Dict[str, Any]] = []
        handled_overweight = set()

        # 1. Regola Speciale per Alta Volatilita' / Panic: Svuota LP verso Degen o DCA
        dest_safe = "degen" if weights.get("degen", 0.0) > 0 else ("dca" if weights.get("dca", 0.0) > 0 else largest_other("lp"))
        if regime in ("HIGH_VOLATILITY", "BEAR_PANIC") and agents_equity.get("lp", 0.0) > min_sweep_idle:
            lp_bal = agents_equity.get("lp", 0.0)
            st_lp = agents_status.get("lp", {})
            amount_lp = min(lp_bal, self._sweepable_usd(st_lp, lp_bal))
            if amount_lp >= min_sweep_idle:
                actions.append({
                    "action": "WITHDRAW_TO_SAFE_HAVEN",
                    "from_agent": "lp",
                    "to_agent": dest_safe,
                    "amount_usd": round(amount_lp, 2),
                    "asset": "USDC",
                    "reason": f"Regime {regime}: Ritiro liquidita' LP concentrata per azzerare Impermanent Loss verso {dest_safe.upper()}."
                })
                handled_overweight.add("lp")

        # 2. Sweeping di profitti o recupero di capitale inerte (Idle Capital Recovery)
        # Se un bot è sovrappesato:
        # a) se il suo target è 0.0 o se è inattivo con capitale sotto la soglia minima -> SWEEP_IDLE_FUNDS
        # b) se è degen o perp in surplus di profitto -> SWEEP_PROFIT
        for agent_id, surplus in overweight:
            if agent_id in handled_overweight:
                continue

            st = agents_status.get(agent_id, {})
            pos_cnt = int(st.get("positions_count", 0))
            actual_usd = agents_equity.get(agent_id, 0.0)
            min_cap = self.min_viable_caps.get(agent_id, 0.0)
            tgt_usd = allocations.get(agent_id, {}).get("target_usd", 0.0)

            is_idle_sub_threshold = (pos_cnt == 0 and actual_usd < min_cap)
            is_zero_target_idle = (tgt_usd == 0.0 and pos_cnt == 0)

            # Bot a target 0% con posizioni aperte (es. Yield con un deposito lending): le posizioni restano,
            # ma la liquidita' USDC libera va comunque spostata verso i bot sottopesati.
            liquid_usdc = float(st.get("balance_usd", 0.0) or 0.0)
            # Con ENABLE_ZERO_TARGET_LIQUIDATION si chiede al bot anche di chiudere le posizioni (release_funds):
            # l'importo e' l'intero valore del bot, il Treasury svincola la parte non liquida prima del transfer.
            sweep_base = surplus if self.liquidate_zero_target else liquid_usdc
            is_zero_target_liquid = (tgt_usd == 0.0 and pos_cnt > 0 and sweep_base >= min_sweep_idle)

            if is_zero_target_liquid and not (is_zero_target_idle or is_idle_sub_threshold):
                target_dest = "degen" if weights.get("degen", 0.0) > 0 else ("dca" if weights.get("dca", 0.0) > 0 else largest_other(agent_id))
                valid_under = [u for u in underweight if allocations.get(u[0], {}).get("target_usd", 0.0) > 0]
                if valid_under:
                    target_dest = sorted(valid_under, key=lambda x: x[1], reverse=True)[0][0]
                amount_to_sweep = min(surplus, sweep_base)
                if self.liquidate_zero_target:
                    reason = (
                        f"Liquidazione {agent_id.upper()} (target $0): chiusura {pos_cnt} posizioni e recupero "
                        f"${amount_to_sweep:.2f} (di cui ${liquid_usdc:.2f} liquidi). Spostamento a {target_dest.upper()}."
                    )
                else:
                    reason = (
                        f"Recupero USDC liquidi da {agent_id.upper()} (target $0, {pos_cnt} posizioni aperte mantenute): "
                        f"${liquid_usdc:.2f} liberi. Spostamento a {target_dest.upper()}."
                    )
                actions.append({
                    "action": "SWEEP_IDLE_FUNDS",
                    "from_agent": agent_id,
                    "to_agent": target_dest,
                    "amount_usd": round(amount_to_sweep, 2),
                    "asset": "USDC",
                    "reason": reason
                })
                handled_overweight.add(agent_id)
            elif is_zero_target_idle or is_idle_sub_threshold:
                # Destinazione: bot con il deficit più elevato tra quelli attivi, altrimenti Degen, DCA o Master Treasury
                target_dest = "degen" if weights.get("degen", 0.0) > 0 else ("dca" if weights.get("dca", 0.0) > 0 else largest_other(agent_id))
                if underweight:
                    valid_under = [u for u in underweight if allocations.get(u[0], {}).get("target_usd", 0.0) > 0]
                    if valid_under:
                        target_dest = sorted(valid_under, key=lambda x: x[1], reverse=True)[0][0]

                op_usdc = self._sweepable_usd(st, surplus)
                amount_to_sweep = min(surplus, op_usdc)

                if amount_to_sweep >= min_sweep_idle:
                    actions.append({
                        "action": "SWEEP_IDLE_FUNDS",
                        "from_agent": agent_id,
                        "to_agent": target_dest,
                        "amount_usd": round(amount_to_sweep, 2),
                        "asset": "USDC",
                        "reason": (
                            f"Recupero capitale inerte da {agent_id.upper()}: saldo attuale ${actual_usd:.2f} "
                            f"(operativo: ${op_usdc:.2f}, target $0). Spostamento a {target_dest.upper()}."
                        )
                    })
                # Anche senza USDC liquidi non va usato come sorgente nel ribilanciamento standard
                handled_overweight.add(agent_id)
            elif agent_id in ("degen", "perp"):
                target_dest = "dca" if weights.get("dca", 0.0) > 0 else largest_other(agent_id)
                actions.append({
                    "action": "SWEEP_PROFIT",
                    "from_agent": agent_id,
                    "to_agent": target_dest,
                    "amount_usd": round(surplus, 2),
                    "asset": "USDC",
                    "reason": f"Sweep dei profitti in eccesso da {agent_id.upper()} verso {target_dest.upper()}."
                })
                handled_overweight.add(agent_id)

        # 3. Rebalancing standard tra surplus e deficit
        # Se abbiamo liquidita' inattiva in Master Treasury o in bot in surplus non ancora gestiti, finanziamo i bot sottopesati
        avail_treasury = float(treasury_cash_usd)
        avail_overweight = {
            aid: float(surplus) for aid, surplus in overweight if aid not in handled_overweight
        }
        for agent_id, deficit in underweight:
            # Calcola quanto deficit è già stato coperto da sweep precedenti destinati a questo agente
            already_funded = sum(a.get("amount_usd", 0.0) for a in actions if a.get("to_agent") == agent_id)
            remaining_deficit = max(0.0, deficit - already_funded)
            if remaining_deficit < self.min_rebalance_usd:
                continue

            # Non finanziare bot a rischio se siamo in Panic
            if regime == "BEAR_PANIC" and agent_id in ("degen", "lp"):
                continue

            # Non finanziare bot che sono stati potati a target 0
            if allocations.get(agent_id, {}).get("target_usd", 0.0) <= 0.0:
                continue

            # Priorità della sorgente:
            # 1. Master Treasury se ha saldo disponibile
            # 2. Altrimenti, l'agente con il surplus più cospicuo tra quelli non ancora gestiti
            source = None
            remaining_overweight = [
                (aid, amt) for aid, amt in avail_overweight.items()
                if aid not in handled_overweight and amt >= self.min_rebalance_usd
            ]

            if avail_treasury >= 5.0:
                source = "master_treasury"
                amount_to_fund = min(remaining_deficit, avail_treasury)
            elif remaining_overweight:
                sorted_over = sorted(remaining_overweight, key=lambda x: x[1], reverse=True)
                source = sorted_over[0][0]
                amount_to_fund = min(remaining_deficit, sorted_over[0][1])
            else:
                # Nessuna sorgente con liquidità disponibile per finanziare questo deficit
                continue

            min_threshold = min(self.min_rebalance_usd, 5.0) if source == "master_treasury" else self.min_rebalance_usd
            if amount_to_fund >= min_threshold:
                actions.append({
                    "action": "REBALANCE_FUND",
                    "from_agent": source,
                    "to_agent": agent_id,
                    "amount_usd": round(amount_to_fund, 2),
                    "asset": "USDC",
                    "reason": f"Ribilanciamento capitale: {source.upper()} finanzia {agent_id.upper()} (deficit residuo: ${remaining_deficit:.2f})."
                })
                if source == "master_treasury":
                    avail_treasury = max(0.0, avail_treasury - amount_to_fund)
                else:
                    avail_overweight[source] = max(0.0, avail_overweight[source] - amount_to_fund)
                    if avail_overweight[source] < self.min_rebalance_usd:
                        handled_overweight.add(source)

        rebalance_needed = len(actions) > 0

        return {
            "regime": regime,
            "total_net_worth_usd": round(total_net_worth, 2),
            "rebalance_needed": rebalance_needed,
            "allocations": allocations,
            "actions": actions,
            "pruned_notes": pruned_notes
        }
