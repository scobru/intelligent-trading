import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
import db_utils


def _seed(tmp):
    config.SQLITE_DB_PATH = os.path.join(tmp, "t.db")
    db_utils.init_db()
    conn = db_utils.get_connection()
    t0 = datetime.now(timezone.utc) - timedelta(hours=30)
    equities = [100.0, 110.0, 160.0, 165.0]  # +10 gain, +50 deposit, +5 gain
    for i, eq in enumerate(equities):
        ts = (t0 + timedelta(hours=10 * i)).isoformat()
        conn.execute(
            "INSERT INTO agent_snapshots (created_at, agent_id, online, balance_usd, equity_usd) VALUES (?, 'perp', 1, 0, ?)",
            (ts, eq),
        )
    # deposito eseguito nel ciclo dello snapshot #2, visibile nell'equity dello snapshot #3
    dep_ts = (t0 + timedelta(hours=19)).isoformat()
    conn.execute(
        "INSERT INTO rebalance_operations (created_at, operation_type, from_agent, to_agent, amount, asset, status)"
        " VALUES (?, 'REBALANCE_FUND', 'yield', 'perp', 50.0, 'USDC', 'SUCCESS')",
        (dep_ts,),
    )
    conn.commit()
    conn.close()


def test_performance_excludes_capital_transfers():
    with tempfile.TemporaryDirectory() as tmp:
        old = config.SQLITE_DB_PATH
        try:
            _seed(tmp)
            perf = db_utils.get_agents_adjusted_performance(window_hours=24)["perp"]
        finally:
            config.SQLITE_DB_PATH = old
    assert perf["pnl_usd"] == 15.0  # 165 - 100 - 50
    assert perf["pnl_pct"] == 10.0  # 15 / (100 + 50)
    assert perf["pnl_window_usd"] > 0


def test_performance_includes_simulated_and_cycle1_transfers():
    with tempfile.TemporaryDirectory() as tmp:
        old = config.SQLITE_DB_PATH
        try:
            config.SQLITE_DB_PATH = os.path.join(tmp, "t.db")
            db_utils.init_db()
            conn = db_utils.get_connection()
            t0 = datetime.now(timezone.utc) - timedelta(hours=2)
            # Cycle 1 rebalance logged right before Snapshot #1, which (re-read after the
            # transfers) already includes it: 2500 + 3500
            conn.execute(
                "INSERT INTO rebalance_operations (created_at, operation_type, from_agent, to_agent, amount, asset, status)"
                " VALUES (?, 'REBALANCE_FUND', 'master_treasury', 'dca', 3500.0, 'USDC', 'SIMULATED')",
                ((t0 - timedelta(milliseconds=50)).isoformat(),),
            )
            conn.execute(
                "INSERT INTO agent_snapshots (created_at, agent_id, online, balance_usd, equity_usd) VALUES (?, 'dca', 1, 6000, 6000)",
                (t0.isoformat(),),
            )
            conn.execute(
                "INSERT INTO agent_snapshots (created_at, agent_id, online, balance_usd, equity_usd) VALUES (?, 'dca', 1, 5922.32, 5922.32)",
                ((t0 + timedelta(minutes=15)).isoformat(),),
            )
            conn.commit()
            conn.close()
            perf = db_utils.get_agents_adjusted_performance(window_hours=24)["dca"]
        finally:
            config.SQLITE_DB_PATH = old
    assert perf["pnl_usd"] == -77.68
    assert perf["pnl_pct"] == -1.29


def test_window_counts_transfer_reflected_in_reference_snapshot_once():
    # Snapshot after a sweep already shows the lower equity: the sweep must not be
    # subtracted again for a window that starts at that snapshot.
    with tempfile.TemporaryDirectory() as tmp:
        old = config.SQLITE_DB_PATH
        try:
            config.SQLITE_DB_PATH = os.path.join(tmp, "t.db")
            db_utils.init_db()
            conn = db_utils.get_connection()
            t0 = datetime.now(timezone.utc) - timedelta(hours=30)
            conn.execute("INSERT INTO agent_snapshots (created_at, agent_id, online, balance_usd, equity_usd) VALUES (?, 'perp', 1, 0, 1185)", ((t0).isoformat(),))
            conn.execute("INSERT INTO rebalance_operations (created_at, operation_type, from_agent, to_agent, amount, asset, status) VALUES (?, 'SWEEP_PROFIT', 'perp', 'dca', 675.0, 'USDC', 'SIMULATED')", ((t0 + timedelta(hours=1)).isoformat(),))
            conn.execute("INSERT INTO agent_snapshots (created_at, agent_id, online, balance_usd, equity_usd) VALUES (?, 'perp', 1, 0, 510)", ((t0 + timedelta(hours=1, seconds=5)).isoformat(),))
            conn.execute("INSERT INTO agent_snapshots (created_at, agent_id, online, balance_usd, equity_usd) VALUES (?, 'perp', 1, 0, 520)", ((t0 + timedelta(hours=20)).isoformat(),))
            conn.commit()
            conn.close()
            perf = db_utils.get_agents_adjusted_performance(window_hours=24)["perp"]
        finally:
            config.SQLITE_DB_PATH = old
    assert perf["pnl_usd"] == 10.0           # 520 - 1185 + 675
    assert perf["pnl_window_usd"] == 10.0    # window ref = snapshot at t0+1h (510): 520 - 510, sweep not counted again
