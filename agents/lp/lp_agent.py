"""
Interfaccia di ragionamento AI per l'agente LP su Uniswap V3.

Interroga l'LLM (Gemini, poi OpenRouter) per la classificazione del regime di mercato
e la modulazione dell'ampiezza del range di liquidita', con fallback
immediato e deterministico alle regole matematiche di `lp_manager`.
"""

import json
import logging
import os
import re
from typing import Any, Dict, Optional

import config
import llm_providers
from lp_manager import LpManager

logger = logging.getLogger(__name__)


class LpAgent:
    def __init__(self, manager: LpManager):
        self.manager = manager
        self.providers = config.LLM_PROVIDERS
        self.system_prompt = self._load_prompt()

    def _load_prompt(self) -> str:
        prompt_path = os.path.join(os.path.dirname(__file__), "system_prompt.txt")
        try:
            with open(prompt_path, encoding="utf-8") as fh:
                return fh.read()
        except OSError:
            return "Sei un gestore di liquidità concentrata su Uniswap V3. Rispondi solo in JSON."

    def decide(self, status: Dict[str, Any]) -> Dict[str, Any]:
        """
        Produce la decisione operativa.
        Se le chiavi LLM non sono configurate o l'API fallisce, usa la logica deterministica.
        """
        deterministic_plan = self.manager.plan_action(status)

        for provider in self.providers:
            try:
                llm_decision = self._query_llm(status, provider)
                if llm_decision and "action" in llm_decision:
                    # Mappa e armonizza
                    action_name = str(llm_decision["action"]).lower()
                    if action_name in ("hold", "mint", "recenter", "collect_fees"):
                        # Se non ci sono fondi per mintare, mantieni hold
                        if action_name == "mint" and deterministic_plan.get("operation") == "hold":
                            action_name = "hold"
                        res = dict(deterministic_plan)
                        res["operation"] = action_name
                        if "range_width_pct" in llm_decision:
                            try:
                                rw = float(llm_decision["range_width_pct"])
                                if 2.0 <= rw <= 30.0:
                                    res["range_width_pct"] = rw
                                    res["new_range_width_pct"] = rw
                            except (ValueError, TypeError):
                                pass
                        res["reason"] = f"[AI] {llm_decision.get('reason', res.get('reason', ''))}"
                        res["llm_regime"] = llm_decision.get("regime", "neutral")
                        return res
                logger.warning("Risposta %s senza un'azione valida.", provider.name)
            except Exception as exc:
                logger.warning("Query %s fallita: %s", provider.name, exc)

        return deterministic_plan

    def _query_llm(self, status: Dict[str, Any], provider: llm_providers.Provider) -> Optional[Dict[str, Any]]:
        user_content = (
            f"Stato corrente del pool e della posizione LP:\n"
            f"Prezzo corrente: ${status.get('current_price', 0.0):.2f}\n"
            f"Tick: {status.get('current_tick')}\n"
            f"Stato posizione:\n{json.dumps(status.get('position', {}), indent=2)}\n"
            f"Needs Mint: {status.get('needs_mint')}\n"
            f"Needs Recenter: {status.get('needs_recenter')}\n"
            f"Needs Collect: {status.get('needs_collect')}\n"
            f"Determina l'azione ottimale tra hold, mint, recenter, collect_fees."
        )

        completion = llm_providers.chat(
            provider,
            [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user_content},
            ],
            has_backup=len(self.providers) > 1,
            max_tokens=4000,  # reasoning models spend tokens before the JSON: 300 returned empty content
        )

        raw_text = completion.choices[0].message.content or ""
        raw_clean = re.sub(r"^```(?:json)?\s*", "", raw_text.strip(), flags=re.IGNORECASE)
        raw_clean = re.sub(r"\s*```$", "", raw_clean)

        match = re.search(r"\{.*\}", raw_clean, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                pass
        try:
            return json.loads(raw_clean)
        except json.JSONDecodeError:
            logger.warning("Risposta %s non in formato JSON valido: %r", provider.name, raw_text[:120])
            return None
