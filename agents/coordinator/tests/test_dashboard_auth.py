import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import config
import dashboard


def _post(port, path, token=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=b"{}", method="POST",
                                 headers={"X-Run-Token": token} if token else {})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_commands_need_the_run_token(monkeypatch):
    monkeypatch.setattr(config, "DASHBOARD_RUN_TOKEN", "secret")
    monkeypatch.setattr(dashboard.MasterDashboardHandler, "coordinator", None)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.MasterDashboardHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        # a same-origin browser request used to bypass the check
        assert _post(port, "/api/emergency_stop")[0] == 403
        assert _post(port, "/api/run", token="wrong")[0] == 403
        assert _post(port, "/api/chat")[0] == 403
        assert _post(port, "/api/strategy/apply")[0] == 403
        assert _post(port, "/api/chat", token="secret")[0] == 422
        assert _post(port, "/api/emergency_resume", token="secret") == (200, {"status": "resumed_all"})
        monkeypatch.setattr(config, "DASHBOARD_RUN_TOKEN", "")
        code, body = _post(port, "/api/emergency_resume", token="anything")
        assert code == 403 and "DASHBOARD_RUN_TOKEN" in body["message"]
    finally:
        srv.shutdown()


def test_agent_client_identifies_itself_when_reading(monkeypatch):
    import agent_client
    monkeypatch.setenv("DASHBOARD_INTERNAL_TOKEN", "internal")
    monkeypatch.setattr(config, "AGENT_RUN_TOKEN", "")
    monkeypatch.setattr(config, "AGENT_HTTP_PASS", "")
    seen = {}

    def get(url, **kwargs):
        seen.update(kwargs)
        raise OSError("stop here")

    monkeypatch.setattr(agent_client.requests, "get", get)
    client = agent_client.AgentClient()
    client.get_agent_status("perp")
    assert seen["headers"] == {"X-Internal-Token": "internal"} and seen["auth"] is None
