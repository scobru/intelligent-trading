import http.server
import importlib.util
import json
import threading
import time
from pathlib import Path

import pytest

AGENTS = Path(__file__).resolve().parent.parent / "agents"
SOURCE = AGENTS / "coordinator" / "llm_providers.py"
spec = importlib.util.spec_from_file_location("llm_providers", SOURCE)
llm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(llm)


def test_every_agent_has_the_same_copy():
    copies = list(AGENTS.glob("*/llm_providers.py"))
    assert len(copies) == 7
    assert {c.read_bytes() for c in copies} == {SOURCE.read_bytes()}


@pytest.mark.parametrize("openrouter, gemini, names", [
    ("a", "b", ["Gemini", "OpenRouter"]), ("a", "", ["OpenRouter"]), ("", " b ", ["Gemini"]), ("", "", [])])
def test_active_providers_are_those_with_a_key(monkeypatch, openrouter, gemini, names):
    monkeypatch.setenv("OPENROUTER_API_KEY", openrouter)
    monkeypatch.setenv("GEMINI_API_KEY", gemini)
    assert [p.name for p in llm.get_providers()] == names


def test_deadline_stops_waiting_for_a_slow_answer(monkeypatch):
    assert llm.with_deadline(lambda: "ok") == "ok"
    with pytest.raises(ZeroDivisionError):
        llm.with_deadline(lambda: 1 / 0)
    monkeypatch.setattr(llm, "DEADLINE_SECONDS", 0.05)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        llm.with_deadline(lambda: time.sleep(2))
    assert time.monotonic() - started < 1


@pytest.mark.parametrize("has_backup", [True, False])
def test_http_error_shows_the_quota_but_not_the_key(monkeypatch, has_backup):
    body = [{"error": {"code": 429, "message": "Quota exceeded, limit: 0\nkey s3cret",
                       "details": [{"violations": [{"quotaId": "RequestsPerDay"}]}]}}]

    class Refuse(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            data = json.dumps(body).encode()
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("x-should-retry", "false")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Refuse) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        provider = llm.Provider("Gemini", f"http://127.0.0.1:{server.server_port}", "s3cret", "m", {})
        with pytest.raises(RuntimeError) as error:
            llm.chat(provider, [{"role": "user", "content": "x"}], has_backup=has_backup)
        server.shutdown()
    text = str(error.value)
    assert text.startswith("HTTP 429") and "limit: 0" in text and "RequestsPerDay" in text
    assert "s3cret" not in text
