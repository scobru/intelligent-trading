"""
Modulo AI Macro Strategist & Performance Optimizer.
Analizza in tempo reale le performance dei 6 bot subordinati, il regime macroeconomico
e le riserve di cassa per determinare dinamicamente:
1. Quali strategie stanno performando meglio e quali peggio;
2. Lo spostamento di capitale consigliato dalle strategie deboli a quelle vincenti;
3. Un executive briefing in italiano (via OpenRouter o fallback quantitativo);
4. Direttive di protezione del capitale (profit sweep / safe-haven parking).
"""

import json
import logging
import re
import time
from typing import Any, Dict, List, Optional
import requests

import config
import db_utils

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 12.0
MAX_ATTEMPTS = 2
RETRY_BUDGET_SECONDS = 60.0  # il timeout vale per singola lettura: una risposta lenta puo' durare minuti


def _is_real_text(value: Any) -> bool:
    """False per testo vuoto, "..." o i segnaposto dello schema copiati dal prompt."""
    return (isinstance(value, str) and len(re.sub(r"[\W_]", "", value)) >= 10
            and not re.search(r"\(max \d+ caratteri\)", value))


def parse_strategy_json(text: str) -> Dict[str, Any]:
    """
    Ultimo oggetto JSON completo con un briefing vero. I modelli aggiungono testo o graffe
    prima e dopo il JSON, o ripetono lo schema del prompt prima della risposta.
    """
    decoder = json.JSONDecoder()
    found, pos = None, text.find("{")
    while pos != -1:
        try:
            obj, end = decoder.raw_decode(text, pos)
        except ValueError:
            end = pos + 1
        else:
            if _is_real_text(obj.get("market_briefing")) and _is_real_text(obj.get("reallocation_rationale")):
                found = obj
        pos = text.find("{", end)
    if found is None:
        raise ValueError(f"nessun JSON utilizzabile in: {text[:150]}")
    return found

class AiStrategist:
    # Etichette brevi per il system prompt (label di visualizzazione, non chiavi di config)
    _MIN_CAP_LABELS = {
        "neutral": "Neutral (spot 1x + short SynFutures)",
        "lp": "LP",
        "perp": "Perp (con leva)",
        "dca": "DCA",
        "degen": "Degen",
        "yield": "Yield",
    }
    _MIN_CAP_ORDER = ["neutral", "lp", "perp", "dca", "degen", "yield"]

    def __init__(self):
        self.api_key = config.OPENROUTER_API_KEY
        self.model = config.OPENROUTER_MODEL or "deepseek/deepseek-chat"
        self.dynamic_rebalance_enabled = getattr(config, "DYNAMIC_PERFORMANCE_REBALANCE", True)
        self.max_shift = getattr(config, "MAX_PERFORMANCE_WEIGHT_SHIFT", 0.10)
        self.last_analysis: Dict[str, Any] = {}

    def _format_min_viable_thresholds(self) -> str:
        """
        Genera la stringa delle soglie minime operative direttamente da
        config.AGENT_MIN_VIABLE_CAPITAL, cosi' il system prompt inviato all'LLM
        resta sempre sincronizzato con i valori realmente configurati (anche
        se sovrascritti via .env) invece di un testo statico che puo' disallinearsi.
        """
        caps = getattr(config, "AGENT_MIN_VIABLE_CAPITAL", {})
        parts = []
        for agent_id in self._MIN_CAP_ORDER:
            if agent_id in caps:
                label = self._MIN_CAP_LABELS.get(agent_id, agent_id.capitalize())
                parts.append(f"{label} >= ${float(caps[agent_id]):.0f}")
        return ", ".join(parts)

    def evaluate_performances_quantitatively(
        self,
        agents_status: Dict[str, Dict[str, Any]],
        regime: str
    ) -> Dict[str, Any]:
        """Calcola uno score quantitativo di performance (1-10) per ciascun bot."""
        history = db_utils.get_agents_historical_pnl()
        scores = {}

        for aid, st in agents_status.items():
            eq = float(st.get("equity_usd", 0.0) or 0.0)
            hist = history.get(aid, {})
            # pnl_pct is None (N/A) when there is no valid baseline yet: score it as flat
            pnl_usd = float(hist.get("pnl_usd") or 0.0)
            pnl_pct = float(hist.get("pnl_pct") or 0.0)
            pos_cnt = int(st.get("positions_count", 0))

            # Base score neutrale
            score = 5.0

            # 1. PnL % impatto (+/- fino a 3.0 punti)
            if pnl_pct > 10.0:
                score += 3.0
            elif pnl_pct > 2.0:
                score += 1.5
            elif pnl_pct > 0.0:
                score += 0.5
            elif pnl_pct < -8.0:
                score -= 3.0
            elif pnl_pct < -2.0:
                score -= 1.5
            elif pnl_pct < 0.0:
                score -= 0.5

            # 2. Allineamento con il regime di mercato
            if regime in ("BEAR_PANIC", "HIGH_VOLATILITY"):
                if aid == "dca":
                    score += 2.0  # DCA accumulo a forte sconto
                elif aid == "degen":
                    score += 0.5  # Reattività sui rimbalzi
                elif aid == "perp":
                    score -= 1.0  # Rischio leva
                elif aid == "lp":
                    score -= 2.5  # Rischio impermanent loss elevatissimo
            elif regime == "BULL_MOMENTUM":
                if aid in ("degen", "perp"):
                    score += 2.0  # Catturano il rally rialzista (alpha e leva)
                elif aid == "dca":
                    score += 1.0
            elif regime == "RANGE_CHOP":
                if aid == "degen":
                    score += 1.5  # Breakout su meme/altcoin indipendenti
                elif aid == "dca":
                    score += 1.5  # Accumulo nei minimi del range

            # 3. Attività e vitalità
            if not st.get("online"):
                score = 1.0
            elif pos_cnt > 0 and pnl_usd >= 0:
                score += 0.5

            # Normalizza punteggio tra 1.0 e 10.0
            final_score = max(1.0, min(10.0, round(score, 1)))

            # Trend classification
            if final_score >= 7.5:
                trend = "OUTPERFORMING 🚀"
            elif final_score >= 5.5:
                trend = "STEADY / POSITIVE 🟢"
            elif final_score >= 4.0:
                trend = "NEUTRAL / MODERATE 🟡"
            else:
                trend = "UNDERPERFORMING / AT RISK ⚠️"

            scores[aid] = {
                "agent_id": aid,
                "name": st.get("name", aid),
                "score": final_score,
                "trend": trend,
                "equity_usd": eq,
                "pnl_usd": pnl_usd,
                "pnl_pct": pnl_pct,
                "positions_count": pos_cnt
            }

        # Ordina per score decrescente
        sorted_ranks = sorted(scores.values(), key=lambda x: x["score"], reverse=True)
        best = sorted_ranks[0]["agent_id"] if sorted_ranks else "degen"
        worst = sorted_ranks[-1]["agent_id"] if sorted_ranks else "lp"

        return {
            "rankings": sorted_ranks,
            "best_strategy": best,
            "worst_strategy": worst,
            "scores_dict": scores
        }

    def _call_openrouter(self, prompt: str) -> Optional[Dict[str, Any]]:
        """Interroga l'API di OpenRouter per ottenere una valutazione strategica."""
        if not self.api_key:
            return None

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "HTTP-Referer": "https://intelligent-trading-agent-coordinator.scobrudot.dev",
            "X-Title": "Intelligent Trading Agent Coordinator",
            "Content-Type": "application/json"
        }

        min_viable_line = self._format_min_viable_thresholds()

        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Sei il Chief Investment Officer e Portfolio Manager dell'ecosistema di trading autonomo su Base L2. "
                        "Analizza la situazione macro e la performance dei 6 bot subordinati (Perp, Yield, Neutral, LP, DCA, Degen). "
                        "Il tuo obiettivo prioritario è proteggere il capitale, ottimizzare l'allocazione e far crescere il portafoglio. "
                        "IMPORTANTE: I bot con equity a $0 e 0 posizioni NON sono falliti né liquidati: sono nodi operativi appena avviati in attesa di primo finanziamento. "
                        "Se il regime lo consente, raccomanda di capitalizzarli attingendo dalla Master Treasury o dal surplus di strategie con peso in eccesso. "
                        "Non considerare 'peggiore' o 'liquidata' una strategia solo perché la sua equity è attualmente a 0 per assenza di fondi iniziali. "
                        f"SOGLIE MINIME OPERATIVE: Ciascun bot ha una soglia minima per poter operare: {min_viable_line}. Se il capitale totale è ridotto, evita di frammentarlo sotto-soglia e concentralo sui bot che possono aprire posizioni reali. "
                        "Rispondi ESCLUSIVAMENTE in formato JSON valido senza codice markdown o testo introduttivo con questo schema esatto:\n"
                        "{\n"
                        '  "market_briefing": "Breve sintesi macro e di portafoglio in italiano (max 250 caratteri)",\n'
                        '  "best_strategy": "id_agente_migliore",\n'
                        '  "worst_strategy": "id_agente_peggiore",\n'
                        '  "reallocation_rationale": "Perché spostare capitale (max 200 caratteri)",\n'
                        '  "suggested_actions": ["Azione 1", "Azione 2"]\n'
                        "}"
                    )
                },
                {"role": "user", "content": prompt}
            ],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "max_tokens": 4000  # 1000 truncated the JSON with reasoning models
        }

        started = time.monotonic()
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = requests.post("https://openrouter.ai/api/v1/chat/completions", headers=headers, json=payload, timeout=TIMEOUT_SECONDS)
                if resp.status_code != 200:
                    raise ValueError(f"OpenRouter API error (status {resp.status_code}): {resp.text[:200]}")
                data = resp.json()
                choices = data.get("choices") or []
                if not choices:
                    raise ValueError(f"risposta priva di choices: {str(data)[:200]}")
                # "reasoning" non si usa: e' il ragionamento del modello, non la risposta
                content = (choices[0].get("message") or {}).get("content")
                if not content:
                    raise ValueError(f"risposta vuota (finish_reason={choices[0].get('finish_reason')})")
                return parse_strategy_json(re.sub(r"<think>.*?</think>", "", str(content), flags=re.DOTALL))
            except Exception as exc:
                logger.warning("Chiamata OpenRouter non riuscita (tentativo %d/%d): %s", attempt, MAX_ATTEMPTS, exc)
            if time.monotonic() - started > RETRY_BUDGET_SECONDS:
                break
        logger.warning("OpenRouter senza risposta utilizzabile: uso fallback quantitativo.")
        return None

    def analyze_and_optimize(
        self,
        regime_data: Dict[str, Any],
        agents_status: Dict[str, Dict[str, Any]],
        treasury_balances: Optional[Dict[str, float]] = None,
        risk_data: Optional[Dict[str, Any]] = None,
        treasury_bals: Optional[Dict[str, float]] = None,
        **kwargs
    ) -> Dict[str, Any]:
        """Esegue l'analisi strategica completa combinando quantitativo e LLM."""
        tbals = treasury_balances if treasury_balances is not None else (treasury_bals or {})
        rdata = risk_data or {}

        regime = regime_data.get("regime", "BALANCED")
        fg_val = regime_data.get("fear_and_greed", 50)
        fg_label = regime_data.get("fear_and_greed_label", "Neutral")

        # 1. Valutazione quantitativa
        q_eval = self.evaluate_performances_quantitatively(agents_status, regime)
        best_strat = q_eval["best_strategy"]
        worst_strat = q_eval["worst_strategy"]
        rankings = q_eval["rankings"]

        # 2. Prepara prompt per OpenRouter (se disponibile)
        prompt_data = {
            "macro_regime": regime,
            "fear_and_greed": f"{fg_val} ({fg_label})",
            "total_net_worth_usd": rdata.get("total_net_worth_usd", 0.0),
            "portfolio_pnl_24h_pct": rdata.get("pnl_24h_pct", 0.0),
            "master_treasury": {
                "usdc": tbals.get("usdc", 0.0),
                "eth": tbals.get("eth", 0.0),
                "eth_usd": tbals.get("eth_usd", 0.0),
                "total_usd": tbals.get("total_usd", 0.0)
            },
            "strategies_ranking": [
                {
                    "id": r["agent_id"],
                    "name": r["name"],
                    "score": r["score"],
                    "equity": f"${r['equity_usd']:.2f}",
                    "gas_eth": f"{agents_status.get(r['agent_id'], {}).get('gas_eth', 0.0):.4f} ETH",
                    "pnl": f"{r['pnl_pct']:+.1f}%",
                    "status": "In attesa di primo finanziamento" if r['equity_usd'] == 0 and r.get('positions_count', 0) == 0 else "Operativo"
                }
                for r in rankings
            ]
        }

        ai_response = None
        if self.api_key:
            ai_response = self._call_openrouter(json.dumps(prompt_data, indent=2))

        # 3. Composizione del report finale
        if ai_response and isinstance(ai_response, dict):
            briefing = ai_response.get("market_briefing", "")
            if ai_response.get("best_strategy") in config.AGENTS:
                best_strat = ai_response["best_strategy"]
            if ai_response.get("worst_strategy") in config.AGENTS:
                worst_strat = ai_response["worst_strategy"]
            rationale = ai_response.get("reallocation_rationale", "")
            actions = ai_response.get("suggested_actions", [])
            ai_engine = f"OpenRouter ({self.model})"
        else:
            # Fallback deterministico / quantitativo
            best_info = q_eval["scores_dict"].get(best_strat, {})
            worst_info = q_eval["scores_dict"].get(worst_strat, {})
            briefing = (
                f"Regime {regime} (F&G: {fg_val}). "
                f"Top strategy: {best_info.get('name', best_strat)} (Score: {best_info.get('score', 0)}). "
                f"Sotto pressione: {worst_info.get('name', worst_strat)} (Score: {worst_info.get('score', 0)})."
            )
            rationale = (
                f"Spostamento quote di capitale da {worst_strat.upper()} (de-allocazione difensiva) "
                f"a favore di {best_strat.upper()} / YIELD per massimizzare il rendimento risk-adjusted."
            )
            actions = [
                f"Riduci esposizione su {worst_strat.upper()} se il trend negativo persiste",
                f"Aumenta liquidità allocata verso {best_strat.upper()}"
            ]
            ai_engine = "Deterministic Quantitative Engine (Rules & Performance)"

        # 4. Calcolo Pesi Target Dinamici (Dynamic Weights)
        # Prende i pesi base del regime corrente e sposta una quota da worst_strat a best_strat
        base_weights = dict(config.REGIME_TARGET_WEIGHTS.get(regime, config.REGIME_TARGET_WEIGHTS["BALANCED"]))
        dynamic_weights = dict(base_weights)

        if self.dynamic_rebalance_enabled and best_strat != worst_strat:
            shift = min(self.max_shift, base_weights.get(worst_strat, 0.0) * 0.5)
            if shift >= 0.02:
                dynamic_weights[worst_strat] = max(0.0, round(dynamic_weights[worst_strat] - shift, 4))
                # Se siamo in panic, il surplus va a dca, altrimenti alla migliore strategia
                target_beneficiary = "dca" if regime in ("BEAR_PANIC", "HIGH_VOLATILITY") else best_strat
                dynamic_weights[target_beneficiary] = round(dynamic_weights.get(target_beneficiary, 0.0) + shift, 4)

        result = {
            "timestamp": time.time(),
            "source": "openrouter_ai" if "OpenRouter" in ai_engine else "deterministic",
            "ai_engine": ai_engine,
            "market_briefing": briefing,
            "reasoning": f"{briefing} {rationale}".strip(),
            "best_strategy": best_strat,
            "best_strategy_name": config.AGENTS.get(best_strat, {}).get("name", best_strat),
            "worst_strategy": worst_strat,
            "worst_strategy_name": config.AGENTS.get(worst_strat, {}).get("name", worst_strat),
            "rationale": rationale,
            "suggested_actions": actions,
            "rankings": rankings,
            "base_weights": base_weights,
            "dynamic_weights": dynamic_weights
        }

        self.last_result = result
        return result
