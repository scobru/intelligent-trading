import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import config
import dashboard
import db_utils


AGENTS_DIR = Path(__file__).resolve().parents[2]


def _post(port, path, token=None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=b"{}",
        method="POST",
        headers={"X-Run-Token": token} if token else {},
    )
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_coordinator_reset_stats_endpoint_and_db(monkeypatch, tmp_path):
    db_file = tmp_path / "coord.db"
    monkeypatch.setattr(config, "SQLITE_DB_PATH", str(db_file))
    monkeypatch.setattr(config, "DASHBOARD_RUN_TOKEN", "secret")
    monkeypatch.setattr(dashboard.MasterDashboardHandler, "coordinator", None)

    db_utils.init_db()
    snap_id = db_utils.save_portfolio_snapshot({
        "total_net_worth_usd": 1234.5,
        "regime": "BALANCED",
        "agents": {
            "dca": {"online": True, "balance_usd": 500.0, "equity_usd": 500.0, "status": "ok"}
        },
    })
    assert snap_id > 0
    db_utils.log_operation("TRANSFER_USDC", 50.0, "USDC", from_agent="master", to_agent="dca")
    db_utils.log_error("TEST_ERR", "errore di prova")
    dashboard._latest_status_cache = {"total_net_worth_usd": 1234.5}

    srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.MasterDashboardHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        assert _post(port, "/api/reset_stats")[0] == 403
        assert _post(port, "/api/reset_stats", token="wrong")[0] == 403

        code, body = _post(port, "/api/reset_stats", token="secret")
        assert code == 200
        assert body["status"] == "success"
        assert db_utils.get_recent_snapshots() == []
        assert db_utils.get_recent_operations() == []
        assert db_utils.get_recent_errors() == []
        assert db_utils.get_agents_historical_pnl() == {}
        assert dashboard._latest_status_cache == {}
    finally:
        srv.shutdown()


def _load_agent_db_utils(agent_name: str, monkeypatch, db_path: Path):
    agent_dir = str(AGENTS_DIR / agent_name)
    monkeypatch.syspath_prepend(agent_dir)
    # Remove cached modules from previous agents in the same test process
    for mod_name in ("db_utils", "config"):
        sys.modules.pop(mod_name, None)

    cfg_spec = importlib.util.spec_from_file_location("config", str(AGENTS_DIR / agent_name / "config.py"))
    cfg_mod = importlib.util.module_from_spec(cfg_spec)
    sys.modules["config"] = cfg_mod
    cfg_spec.loader.exec_module(cfg_mod)
    monkeypatch.setattr(cfg_mod, "SQLITE_DB_PATH", str(db_path), raising=False)

    db_spec = importlib.util.spec_from_file_location("db_utils", str(AGENTS_DIR / agent_name / "db_utils.py"))
    db_mod = importlib.util.module_from_spec(db_spec)
    sys.modules["db_utils"] = db_mod
    db_spec.loader.exec_module(db_mod)
    monkeypatch.setattr(db_mod, "SQLITE_DB_PATH", str(db_path), raising=False)
    return db_mod


def test_all_agents_reset_stats_preserves_bot_control(monkeypatch, tmp_path):
    agent_tables = {
        "dca": ("snapshots", "operations"),
        "degen": ("open_positions", "account_snapshots", "swaps", "bot_operations", "errors"),
        "lp": ("lp_snapshots", "lp_operations"),
        "neutral": ("snapshots", "operations", "errors"),
        "perp": ("open_positions", "account_snapshots", "bot_operations", "errors"),
        "yield": ("snapshots", "operations", "errors"),
    }

    for agent_name, tables in agent_tables.items():
        saved_config = sys.modules.get("config")
        saved_db = sys.modules.get("db_utils")
        try:
            db_file = tmp_path / f"{agent_name}.db"
            db_mod = _load_agent_db_utils(agent_name, monkeypatch, db_file)
            db_mod.init_db()
            db_mod.set_bot_paused(True, reason="Test pause")

            conn_fn = getattr(db_mod, "_connect", None) or getattr(db_mod, "get_connection")
            with conn_fn() as conn:
                if agent_name in ("degen", "perp"):
                    cur = conn.execute(
                        "INSERT INTO account_snapshots (balance_usd, raw_payload) VALUES (100.0, '{}');"
                    )
                    snap_id = cur.lastrowid
                    if agent_name == "degen":
                        conn.execute(
                            "INSERT INTO open_positions (snapshot_id, symbol, amount, value_usd, raw_payload) VALUES (?, 'AAA', 1.0, 10.0, '{}');",
                            (snap_id,),
                        )
                        conn.execute(
                            "INSERT INTO swaps (operation, symbol, usd_amount, status, raw_payload) VALUES ('BUY', 'AAA', 10.0, 'SUCCESS', '{}');"
                        )
                    else:
                        conn.execute(
                            "INSERT INTO open_positions (snapshot_id, symbol, side, size, raw_payload) VALUES (?, 'ETH-USD', 'LONG', 1.0, '{}');",
                            (snap_id,),
                        )
                    conn.execute("INSERT INTO bot_operations (operation, raw_payload) VALUES ('HOLD', '{}');")
                    conn.execute("INSERT INTO errors (error_type, error_message) VALUES ('ERR', 'msg');")
                elif agent_name == "dca":
                    conn.execute("INSERT INTO snapshots (created_at, total_value_usd) VALUES (1.0, 100.0);")
                    conn.execute("INSERT INTO operations (created_at, operation, status) VALUES (1.0, 'BUY', 'SUCCESS');")
                elif agent_name == "lp":
                    conn.execute("INSERT INTO lp_snapshots (created_at, current_price, total_equity_usd) VALUES (1.0, 2000.0, 100.0);")
                    conn.execute("INSERT INTO lp_operations (created_at, operation, status) VALUES (1.0, 'MINT', 'SUCCESS');")
                else:
                    conn.execute("INSERT INTO snapshots (created_at, total_value_usd) VALUES ('2026-01-01', 100.0);")
                    conn.execute("INSERT INTO operations (created_at, operation, status) VALUES ('2026-01-01', 'OPEN', 'SUCCESS');")
                    conn.execute("INSERT INTO errors (created_at, error_type, message) VALUES ('2026-01-01', 'ERR', 'msg');")

            deleted = db_mod.reset_stats()
            assert set(deleted.keys()) == set(tables)
            assert all(v >= 1 for v in deleted.values()), f"{agent_name}: {deleted}"
            assert db_mod.is_bot_paused() is True
            assert db_mod.get_pause_info()["reason"] == "Test pause"
        finally:
            if saved_config is not None:
                sys.modules["config"] = saved_config
            else:
                sys.modules.pop("config", None)
            if saved_db is not None:
                sys.modules["db_utils"] = saved_db
            else:
                sys.modules.pop("db_utils", None)
