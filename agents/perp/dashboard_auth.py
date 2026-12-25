"""
Modulo di autenticazione condiviso per le dashboard HTTP dei bot della suite ITA.

Identico in tutti i repo della suite (coordinator, yield, neutral, lp, dca, perp,
degen): un fix qui va copiato invariato negli altri, cosi' non si ripete il gap
per cui /api/release_funds su LP era rimasto senza controllo del token mentre gli
altri bot lo richiedevano.
"""

import hashlib
import hmac
import os
from email.message import Message
from http.server import BaseHTTPRequestHandler
from typing import Union
from urllib.parse import parse_qs, urlparse

READ_COOKIE = "ita_dash"
READ_COOKIE_MAX_AGE = 30 * 24 * 3600

_LOGIN_PAGE = """<!DOCTYPE html>
<html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Accesso dashboard</title>
<style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0f17;color:#e5e9f0;font:16px system-ui,sans-serif}
form{width:min(320px,88vw);display:grid;gap:12px}
h1{font-size:20px;margin:0}p{margin:0;color:#fca5a5}
input,button{font:inherit;padding:10px 12px;border-radius:8px;border:1px solid #475569;background:#111827;color:inherit}
button{background:#2563eb;border-color:#2563eb;cursor:pointer}
</style></head><body><form method="post" action="/login">
<h1>Accesso dashboard</h1>%s
<label for="token">Token (DASHBOARD_RUN_TOKEN)</label>
<input id="token" name="token" type="password" autocomplete="current-password" required autofocus>
<button>Entra</button></form></body></html>"""


def is_run_token_valid(headers: Union[Message, dict], run_token: str) -> bool:
    """
    Verifica il token di autorizzazione per le chiamate POST della dashboard.
    Accetta il token via header X-Run-Token, X-Admin-Token, o Authorization
    (con o senza prefisso "Bearer "). Confronto a tempo costante con hmac.
    """
    if not run_token:
        return False

    provided = headers.get("X-Run-Token", "") or headers.get("X-Admin-Token", "")
    if not provided and "Authorization" in headers:
        auth = headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            provided = auth[7:].strip()
        else:
            provided = auth.strip()

    return bool(provided and hmac.compare_digest(provided, run_token))


def _read_cookie_value(run_token: str) -> str:
    """Derivato dal token: chi ruba il cookie legge ma non comanda, e cambiare token lo revoca."""
    return hmac.new(run_token.strip().encode(), b"dashboard-read", hashlib.sha256).hexdigest()


def is_read_allowed(headers: Union[Message, dict], run_token: str) -> bool:
    """Lettura consentita con il token, con il cookie di /login o con il token interno di run.py.
    Cookie e token interno valgono solo qui: i POST usano is_run_token_valid."""
    internal = os.getenv("DASHBOARD_INTERNAL_TOKEN", "")
    if internal and hmac.compare_digest(headers.get("X-Internal-Token", "").encode(), internal.encode()):
        return True
    if not run_token.strip():
        return False
    expected = _read_cookie_value(run_token).encode()
    for part in headers.get("Cookie", "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == READ_COOKIE and hmac.compare_digest(value.encode(), expected):
            return True
    return is_run_token_valid(headers, run_token)


def _send(handler: BaseHTTPRequestHandler, code: int, body: str, content_type: str) -> None:
    raw = body.encode("utf-8")
    try:
        handler.send_response(code)
        handler.send_header("Content-Type", f"{content_type}; charset=utf-8")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)
    except (BrokenPipeError, ConnectionResetError):
        pass


def _send_login(handler: BaseHTTPRequestHandler, run_token: str, message: str = "") -> None:
    if not run_token.strip():
        message = "Accesso disattivato: imposta DASHBOARD_RUN_TOKEN e riavvia."
    _send(handler, 401, _LOGIN_PAGE % (f'<p role="alert">{message}</p>' if message else ""), "text/html")


def deny_read(handler: BaseHTTPRequestHandler, run_token: str) -> bool:
    """Prima riga di ogni do_GET: se True la risposta e' gia' partita. Aperti solo /health e gli asset."""
    path = urlparse(handler.path).path
    if path in ("/health", "/favicon.ico") or path.startswith("/static/"):
        return False
    if is_read_allowed(handler.headers, run_token):
        return False
    if path in ("/", "/index.html", "/login"):
        _send_login(handler, run_token)
    else:
        # Testo e non JSON: la pagina aperta mostra "non raggiungibile" invece di saldi a zero.
        _send(handler, 401, "Accesso richiesto: ricarica la pagina.", "text/plain")
    return True


def handle_login(handler: BaseHTTPRequestHandler, run_token: str) -> bool:
    """Prima riga di ogni do_POST: gestisce il form di /login. True se la richiesta era sua."""
    if urlparse(handler.path).path != "/login":
        return False
    try:
        length = int(handler.headers.get("Content-Length", 0))
    except ValueError:
        length = 0
    body = handler.rfile.read(length) if 0 < length <= 4096 else b""
    token = parse_qs(body.decode("utf-8", "replace")).get("token", [""])[0].strip()
    if not run_token.strip() or not hmac.compare_digest(token.encode(), run_token.strip().encode()):
        _send_login(handler, run_token, "Token errato.")
        return True
    is_https = (handler.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() == "https")
    secure_attr = "; Secure" if is_https else ""
    handler.send_response(303)
    handler.send_header("Location", "/")
    handler.send_header("Set-Cookie", f"{READ_COOKIE}={_read_cookie_value(run_token)}; Path=/; "
                                      f"Max-Age={READ_COOKIE_MAX_AGE}; HttpOnly; SameSite=Lax{secure_attr}")
    handler.send_header("Content-Length", "0")
    handler.end_headers()
    return True
