"""
Provider LLM affiancati: Google Gemini e OpenRouter, entrambi con API compatibile OpenAI.

Sono attivi quelli con la chiave impostata, Gemini per primo (OpenRouter e' spesso lento o
vuoto). Chi chiama passa al successivo quando uno non risponde o da' una risposta inutilizzabile.
File identico in ogni agente (verificato da tests/test_llm_providers.py).
"""

import os
import queue
import threading
from typing import Any, Callable, Dict, List, NamedTuple

DEADLINE_SECONDS = 60.0  # attesa totale massima per provider, quando ce n'e' un altro pronto


class Provider(NamedTuple):
    name: str
    base_url: str
    api_key: str
    model: str
    params: Dict[str, Any]  # parametri della richiesta propri del provider


def get_providers(default_openrouter_model: str = "openrouter/free") -> List[Provider]:
    def env(name: str, default: str = "") -> str:
        return (os.getenv(name) or "").strip() or default

    providers = [
        # Gemini 3.x: temperature e' deprecata; il ragionamento non si spegne, "low" lo tiene breve
        Provider("Gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
                 env("GEMINI_API_KEY"), env("GEMINI_MODEL", "gemini-3.8-flash"),
                 {"reasoning_effort": "low"}),
        Provider("OpenRouter", env("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
                 env("OPENROUTER_API_KEY"), env("OPENROUTER_MODEL", default_openrouter_model),
                 {"temperature": 0.2}),
    ]
    return [p for p in providers if p.api_key]


def describe(providers: List[Provider]) -> str:
    return " + ".join(f"{p.name} ({p.model})" for p in providers) or "nessun provider AI"


def with_deadline(call: Callable[[], Any]) -> Any:
    """
    Esegue call() e smette di aspettarla dopo DEADLINE_SECONDS: i timeout HTTP valgono per singola
    lettura, quindi una risposta a goccia li supera. Thread daemon: non trattiene l'uscita del ciclo.
    """
    result = queue.Queue()

    def run():
        try:
            result.put((call(), None))
        except Exception as exc:
            result.put((None, exc))

    threading.Thread(target=run, daemon=True).start()
    try:
        value, error = result.get(timeout=DEADLINE_SECONDS)
    except queue.Empty:
        raise TimeoutError(f"nessuna risposta completa entro {DEADLINE_SECONDS:.0f} s") from None
    if error:
        raise error
    return value


def error_detail(provider: Provider, status: int, body: Any) -> str:
    """Errore HTTP su una riga con il corpo (es. quale quota e' stata superata), senza la chiave."""
    text = " ".join(str(body or "").split()).replace(provider.api_key, "***")
    return f"HTTP {status}: {text[:1500] or 'nessun dettaglio'}"


def chat(provider: Provider, messages: List[Dict[str, str]], has_backup: bool = False, **kwargs):
    """Una richiesta a un provider. Con un altro provider pronto non insiste: niente retry e attesa limitata."""
    from openai import APIStatusError, OpenAI  # il coordinator usa requests e non installa openai

    client_options = {"timeout": DEADLINE_SECONDS, "max_retries": 0} if has_backup else {}
    if "timeout" in kwargs:
        client_options["timeout"] = kwargs.pop("timeout")
    client = OpenAI(base_url=provider.base_url, api_key=provider.api_key, **client_options)

    def call():
        try:
            return client.chat.completions.create(
                model=provider.model, messages=messages, extra_body=provider.params, **kwargs)
        except APIStatusError as exc:  # il suo messaggio riporta solo il codice
            raise RuntimeError(error_detail(provider, exc.status_code, exc.body)) from exc

    return with_deadline(call) if has_backup else call()
