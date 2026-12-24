"""
Modulo di intelligenza decisionale LLM (OpenRouter e Gemini) per il bot DCA e Ribilanciatore.
"""

import json
import logging
import os
import re
from typing import Any, Dict

import llm_providers

logger = logging.getLogger(__name__)

DEFAULT_OPENROUTER_MODEL = "google/gemini-2.5-flash"


def get_providers():
    return llm_providers.get_providers(DEFAULT_OPENROUTER_MODEL)


def _clean_json(text: str) -> str:
    text = text.strip()
    match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if match:
        return match.group(1).strip()
    return text


def _ask_json(messages, parse):
    """(risultato di parse, provider) dal primo provider con una risposta valida, altrimenti None."""
    providers = get_providers()
    if not providers:
        logger.info("Nessuna chiave AI configurata (OPENROUTER_API_KEY, GEMINI_API_KEY)")
    for provider in providers:
        try:
            response = llm_providers.chat(
                provider, messages, has_backup=len(providers) > 1,
                timeout=float(os.getenv("HTTP_TIMEOUT", 30)),
                response_format={"type": "json_object"},
            )
            return parse(json.loads(_clean_json(response.choices[0].message.content or ""))), provider
        except Exception as exc:
            logger.warning("Chiamata %s non riuscita: %s", provider.name, exc)
    return None


def _parse_action(data: Dict[str, Any]) -> Dict[str, Any]:
    op = str(data.get("operation", "hold")).lower()
    data["operation"] = op if op in ("dca", "rebalance", "hold") else "hold"
    return data


def decide_action(system_prompt: str, fallback_action: Dict[str, Any] = None) -> Dict[str, Any]:
    """
    Invia lo stato del portafoglio e il sentiment all'LLM e riceve la decisione JSON.
    Se nessun provider risponde o mancano le chiavi, usa il piano deterministico.
    """
    fallback = fallback_action or {"operation": "hold", "reason": "Nessuna azione pianificata"}

    answer = _ask_json([
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": "Analizza il portafoglio, il sentiment e decidi la prossima mossa in formato JSON valido."},
    ], _parse_action)
    return answer[0] if answer else fallback


def get_quantitative_fallback_weights(fg_value: int) -> Dict[str, Any]:
    """Matrice quantitativa di fallback basata sull'indice Crypto Fear & Greed."""
    if fg_value <= 25:
        weights = {"CBBTC": 0.35, "WETH": 0.25, "USDC": 0.20, "LINK": 0.10, "UNI": 0.05, "AERO": 0.05}
        rationale = f"Extreme Fear ({fg_value}/100): sovrappeso difensivo su CBBTC e USDC; esposizione prudente su altcoin."
    elif fg_value <= 45:
        weights = {"CBBTC": 0.30, "WETH": 0.25, "USDC": 0.15, "LINK": 0.15, "UNI": 0.08, "AERO": 0.07}
        rationale = f"Fear ({fg_value}/100): accumulo moderato di CBBTC e WETH, con cassa USDC pronta per eventuali dip."
    elif fg_value <= 55:
        weights = {"CBBTC": 0.25, "WETH": 0.25, "LINK": 0.15, "UNI": 0.10, "AERO": 0.10, "USDC": 0.15}
        rationale = f"Neutral ({fg_value}/100): allocazione bilanciata standard sul basket Base."
    elif fg_value <= 75:
        weights = {"CBBTC": 0.20, "WETH": 0.25, "LINK": 0.18, "UNI": 0.15, "AERO": 0.15, "USDC": 0.07}
        rationale = f"Greed ({fg_value}/100): espansione dell'esposizione all'ecosistema DeFi (LINK, UNI, AERO)."
    else:
        weights = {"USDC": 0.25, "CBBTC": 0.25, "WETH": 0.20, "LINK": 0.12, "UNI": 0.09, "AERO": 0.09}
        rationale = f"Extreme Greed ({fg_value}/100): presa di profitto e incremento della cassa USDC per preservare i guadagni."

    return {"target_weights": weights, "rationale": rationale, "source": "quantitative_fallback"}


def recalibrate_weights_ai(
    portfolio_summary: Dict[str, Any],
    sentiment_data: Dict[str, Any],
    current_weights: Dict[str, float]
) -> Dict[str, Any]:
    """
    Ricalibra i pesi target del basket tramite AI (OpenRouter e Gemini) o motore quantitativo di fallback.
    Garantisce normalizzazione a 1.0 e rispetto dei vincoli minimi/massimi per asset.
    """
    import config

    fg_val = int(sentiment_data.get("value", 50))
    fg_label = sentiment_data.get("classification", "Neutral")
    fallback = get_quantitative_fallback_weights(fg_val)

    prompt_data = {
        "fear_and_greed": f"{fg_val}/100 ({fg_label})",
        "current_weights": current_weights,
        "portfolio_total_usd": portfolio_summary.get("total_value_usd", 0.0),
        "available_assets": list(config.KNOWN_ASSETS.keys()),
        "constraints": {
            "min_weight_per_asset": config.MIN_ASSET_WEIGHT,
            "max_weight_per_asset": config.MAX_ASSET_WEIGHT,
            "sum_weights": 1.0,
        }
    }

    system_prompt = (
        "Sei il Portfolio Manager e Asset Allocator del fondo indicizzato su Base L2.\n"
        "Il basket di investimento è composto da:\n"
        "- CBBTC: Bitcoin Store of Value\n"
        "- WETH: Ethereum Settlement & Smart Contracts\n"
        "- LINK: Chainlink Oracoli e RWA\n"
        "- UNI: Uniswap Decentralized Exchange\n"
        "- AERO: Aerodrome Base Native DEX\n"
        "- USDC: Riserva di Liquidità / Cash Buffer\n\n"
        "Regole di allocazione:\n"
        "1. In Extreme Fear / Fear (<= 45): sovrappesa CBBTC e USDC per proteggere il capitale dai ribassi.\n"
        "2. In Greed / Extreme Greed (>= 56): espandi su DeFi/altcoin (LINK, UNI, AERO) o aumenta la cassa USDC per prendere profitto.\n"
        f"3. Ciascun asset deve avere un peso compreso tra {config.MIN_ASSET_WEIGHT:.2f} e {config.MAX_ASSET_WEIGHT:.2f}.\n"
        "4. La somma dei pesi deve essere esattamente 1.00 (100%).\n"
        "Rispondi ESCLUSIVAMENTE con un oggetto JSON valido:\n"
        "{\n"
        '  "target_weights": {"CBBTC": float, "WETH": float, "LINK": float, "UNI": float, "AERO": float, "USDC": float},\n'
        '  "rationale": "Breve sintesi della decisione in italiano (max 200 caratteri)"\n'
        "}"
    )

    def parse(data: Dict[str, Any]) -> Dict[str, Any]:
        raw_weights = data.get("target_weights")
        if not raw_weights or not isinstance(raw_weights, dict):
            raise ValueError("risposta priva di target_weights validi")

        # Validazione e clamping
        clamped = {}
        for sym in config.KNOWN_ASSETS:
            val = float(raw_weights.get(sym, config.MIN_ASSET_WEIGHT))
            clamped[sym] = max(config.MIN_ASSET_WEIGHT, min(config.MAX_ASSET_WEIGHT, val))

        tot = sum(clamped.values())
        return {
            "target_weights": {k: round(v / tot, 4) for k, v in clamped.items()},
            "rationale": str(data.get("rationale", "")).strip() or fallback["rationale"],
        }

    answer = _ask_json([
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"Dati attuali di mercato:\n{json.dumps(prompt_data, indent=2)}\n\nRicalibra i pesi target."},
    ], parse)
    if not answer:
        return fallback
    result, provider = answer
    return {**result, "source": f"{provider.name.lower()}_ai ({provider.model})"}
