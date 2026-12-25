"""Every dashboard, with its real handler: nothing private is readable without logging in."""

import http.client
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode

import pytest

AGENTS = Path(__file__).resolve().parent.parent / "agents"
HANDLERS = {
    "coordinator": ("MasterDashboardHandler", ["/api/status", "/api/snapshots", "/api/operations"]),
    "perp": ("DashboardHandler", ["/api/status"]),
    "yield": ("Handler", ["/api/status", "/api/data"]),
    "lp": ("DashboardHandler", ["/api/status", "/api/data", "/api/pools", "/api/operations", "/api/snapshots"]),
    "dca": ("DashboardHandler", ["/api/status", "/api/operations", "/api/snapshots"]),
    "degen": ("DashboardHandler", ["/api/status", "/api/data"]),
}
SERVE = """
import sys, dashboard, db_utils
db_utils.init_db()
from http.server import ThreadingHTTPServer
srv = ThreadingHTTPServer(("127.0.0.1", 0), getattr(dashboard, sys.argv[1]))
print("PORT", srv.server_address[1], flush=True)
srv.serve_forever()
"""


def _start(agent, tmp_path, token):
    env = {**os.environ, "DASHBOARD_RUN_TOKEN": token, "DASHBOARD_INTERNAL_TOKEN": "internal",
           "SQLITE_DB_PATH": str(tmp_path / "t.db"), "PAPER_TRADING": "true", "PYTHONPATH": "."}
    proc = subprocess.Popen([sys.executable, "-c", SERVE, HANDLERS[agent][0]], cwd=AGENTS / agent, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    for line in proc.stdout:
        if line.startswith("PORT "):
            return proc, int(line.split()[1])
    raise AssertionError(f"{agent} dashboard did not start")


def _request(port, method, path, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        return r.status, r.getheader("Set-Cookie") or "", r.read().decode("utf-8", "replace")
    finally:
        conn.close()


@pytest.mark.parametrize("agent", HANDLERS)
def test_reads_need_login(agent, tmp_path):
    proc, port = _start(agent, tmp_path, "secret")
    try:
        for path in HANDLERS[agent][1]:
            for headers in ({}, {"X-Run-Token": "wrong"}, {"X-Internal-Token": "wrong"}, {"Cookie": "ita_dash=x"}):
                code, _, body = _request(port, "GET", path, headers)
                assert code == 401 and "{" not in body, (path, headers)
        code, _, page = _request(port, "GET", "/")
        assert code == 401 and 'action="/login"' in page
        assert _request(port, "GET", "/static/dashboard.css")[0] == 200

        assert _request(port, "POST", "/login", body=urlencode({"token": "wrong"}))[:2] == (401, "")
        code, set_cookie, _ = _request(port, "POST", "/login", body=urlencode({"token": "secret"}))
        assert code == 303 and "HttpOnly" in set_cookie and "secret" not in set_cookie
        cookie = {"Cookie": "other=1; " + set_cookie.split(";")[0]}
        code, _, page = _request(port, "GET", "/", cookie)
        assert code == 200 and 'action="/login"' not in page
        # operations is local data everywhere; the live status paths may need the network
        data_path = "/api/operations" if "/api/operations" in HANDLERS[agent][1] else "/api/status"
        for headers in (cookie, {"X-Run-Token": "secret"}, {"X-Internal-Token": "internal"}):
            assert _request(port, "GET", data_path, headers)[0] == 200
        # reading is not commanding
        for headers in (cookie, {"X-Internal-Token": "internal"}):
            assert _request(port, "POST", "/api/resume", headers, body="{}")[0] in (403, 404)
            assert _request(port, "POST", "/api/run", headers, body="{}")[0] == 403
    finally:
        proc.kill()
        proc.wait()


def test_without_a_token_only_the_coordinator_reads(tmp_path):
    proc, port = _start("perp", tmp_path, "")
    try:
        code, _, page = _request(port, "GET", "/")
        assert code == 401 and "imposta DASHBOARD_RUN_TOKEN" in page
        assert _request(port, "POST", "/login", body="token=")[0] == 401
        assert _request(port, "GET", "/api/status", {"X-Run-Token": ""})[0] == 401
        assert _request(port, "GET", "/api/status", {"X-Internal-Token": "internal"})[0] == 200
    finally:
        proc.kill()
        proc.wait()


def test_shared_auth_module_is_identical():
    assert len({(AGENTS / a / "dashboard_auth.py").read_bytes() for a in HANDLERS}) == 1
