import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
import dashboard


class _FakeAgentHandler(BaseHTTPRequestHandler):
    seen_headers = {}

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        _FakeAgentHandler.seen_headers = dict(self.headers)
        if self.path == "/":
            body = (
                '<!doctype html><html><head><link rel="stylesheet" href="/static/dashboard.css">'
                '<script src="/static/dashboard.js"></script></head><body>OK</body></html>'
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/status?x=1":
            body = json.dumps({"ok": True, "internal": self.headers.get("X-Internal-Token")}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        clen = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(clen) if clen > 0 else b""
        body = json.dumps({
            "path": self.path,
            "token": self.headers.get("X-Run-Token"),
            "internal": self.headers.get("X-Internal-Token"),
            "body": json.loads(raw.decode("utf-8")) if raw else None,
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _req(port, method, path, headers=None, data=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=headers or {})
    opener = urllib.request.build_opener(dashboard._NoRedirect)
    try:
        with opener.open(req) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_agent_proxy_auth_rewriting_and_isolation(monkeypatch):
    agent_srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeAgentHandler)
    threading.Thread(target=agent_srv.serve_forever, daemon=True).start()
    agent_port = agent_srv.server_address[1]

    monkeypatch.setattr(config, "DASHBOARD_RUN_TOKEN", "secret")
    monkeypatch.setenv("DASHBOARD_INTERNAL_TOKEN", "internal-tok")
    monkeypatch.setattr(config, "AGENTS", {"dca": {"url": f"http://127.0.0.1:{agent_port}"}})
    monkeypatch.setattr(dashboard.MasterDashboardHandler, "coordinator", None)

    coord_srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.MasterDashboardHandler)
    threading.Thread(target=coord_srv.serve_forever, daemon=True).start()
    port = coord_srv.server_address[1]

    try:
        # Unauthenticated GET/POST blocked by coordinator auth
        assert _req(port, "GET", "/agent/dca/")[0] == 401
        assert _req(port, "POST", "/agent/dca/api/run", data=b"{}")[0] == 403

        auth = {"X-Run-Token": "secret"}

        # Missing trailing slash redirects cleanly
        code, hdrs, _ = _req(port, "GET", "/agent/dca", headers=auth)
        assert code == 302 and hdrs.get("Location") == "/agent/dca/"

        # Unknown agent returns 404 (strict allowlist)
        assert _req(port, "GET", "/agent/evil/", headers=auth)[0] == 404

        # Path traversal rejected
        assert _req(port, "GET", "/agent/dca/../../etc/passwd", headers=auth)[0] == 400

        # HTML response has static paths rewritten and fetch shim injected
        code, _, body = _req(port, "GET", "/agent/dca/", headers=auth)
        assert code == 200
        html = body.decode("utf-8")
        assert 'href="/agent/dca/static/dashboard.css"' in html
        assert 'src="/agent/dca/static/dashboard.js"' in html
        assert 'var p="/agent/dca"' in html

        # API GET forwards query string and X-Internal-Token
        code, _, body = _req(port, "GET", "/agent/dca/api/status?x=1", headers=auth)
        assert code == 200
        assert json.loads(body) == {"ok": True, "internal": "internal-tok"}

        # POST forwards body and X-Run-Token, never X-Internal-Token
        code, _, body = _req(
            port, "POST", "/agent/dca/api/run",
            headers={**auth, "Content-Type": "application/json"},
            data=b'{"force":true}',
        )
        assert code == 200
        assert json.loads(body) == {
            "path": "/api/run",
            "token": "secret",
            "internal": None,
            "body": {"force": True},
        }
    finally:
        coord_srv.shutdown()
        agent_srv.shutdown()
