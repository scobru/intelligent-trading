"""
Gestione del database SQLite per il Coordinator.
Traccia snapshot di portafoglio, metriche degli agenti, storico dei ribilanciamenti ed errori.
"""

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import config

logger = logging.getLogger(__name__)

def get_connection() -> sqlite3.Connection:
    db_path = config.Path(config.SQLITE_DB_PATH) if hasattr(config, "Path") else None
    if not db_path:
        from pathlib import Path
        db_path = Path(config.SQLITE_DB_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    return conn

def init_db() -> None:
    """Inizializza le tabelle del database se non esistono."""
    conn = get_connection()
    cur = conn.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS portfolio_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        total_net_worth_usd REAL NOT NULL,
        regime TEXT NOT NULL,
        fear_and_greed INTEGER,
        circuit_breaker_active INTEGER DEFAULT 0,
        pnl_24h_usd REAL DEFAULT 0.0,
        pnl_24h_pct REAL DEFAULT 0.0,
        details_json TEXT
    );
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS agent_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        snapshot_id INTEGER,
        created_at TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        online INTEGER NOT NULL,
        balance_usd REAL NOT NULL,
        equity_usd REAL NOT NULL,
        gas_eth REAL,
        target_pct REAL,
        actual_pct REAL,
        status TEXT,
        FOREIGN KEY (snapshot_id) REFERENCES portfolio_snapshots(id)
    );
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS rebalance_operations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        operation_type TEXT NOT NULL, -- 'TRANSFER_USDC', 'REFUEL_ETH', 'SWEEP_PROFIT'
        from_agent TEXT,
        to_agent TEXT,
        amount REAL NOT NULL,
        asset TEXT NOT NULL,          -- 'USDC', 'ETH'
        tx_hash TEXT,
        status TEXT NOT NULL,         -- 'SUCCESS', 'SIMULATED', 'FAILED'
        reason TEXT
    );
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS coordinator_errors (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        error_type TEXT NOT NULL,
        error_message TEXT NOT NULL,
        source TEXT
    );
    """)

    conn.commit()
    conn.close()
    logger.info("Database SQLite coordinator inizializzato: %s", config.SQLITE_DB_PATH)

def save_portfolio_snapshot(data: Dict[str, Any]) -> int:
    """Salva uno snapshot globale e gli stati individuali dei bot."""
    conn = get_connection()
    cur = conn.cursor()
    now_iso = str(data.get("timestamp") or datetime.now(timezone.utc).isoformat())

    try:
        cur.execute("""
        INSERT INTO portfolio_snapshots (
            created_at, total_net_worth_usd, regime, fear_and_greed,
            circuit_breaker_active, pnl_24h_usd, pnl_24h_pct, details_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
        """, (
            now_iso,
            float(data.get("total_net_worth_usd", 0.0)),
            data.get("regime", "BALANCED"),
            data.get("fear_and_greed", 50),
            1 if data.get("circuit_breaker_active", False) else 0,
            float(data.get("pnl_24h_usd", 0.0)),
            float(data.get("pnl_24h_pct", 0.0)),
            json.dumps(data, default=str)
        ))
        snapshot_id = cur.lastrowid

        agents_data = data.get("agents", {})
        for agent_id, a in agents_data.items():
            cur.execute("""
            INSERT INTO agent_snapshots (
                snapshot_id, created_at, agent_id, online,
                balance_usd, equity_usd, gas_eth, target_pct, actual_pct, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                snapshot_id,
                now_iso,
                agent_id,
                1 if a.get("online", False) else 0,
                float(a.get("balance_usd", 0.0)),
                float(a.get("equity_usd", 0.0)),
                float(a.get("gas_eth", 0.0)) if a.get("gas_eth") is not None else None,
                float(a.get("target_pct", 0.0)),
                float(a.get("actual_pct", 0.0)),
                a.get("status", "unknown")
            ))

        conn.commit()
        return snapshot_id
    except Exception as exc:
        conn.rollback()
        logger.error("Errore salvataggio snapshot portfolio: %s", exc)
        return -1
    finally:
        conn.close()

def log_operation(
    op_type: str,
    amount: float,
    asset: str,
    from_agent: Optional[str] = None,
    to_agent: Optional[str] = None,
    tx_hash: Optional[str] = None,
    status: str = "SUCCESS",
    reason: Optional[str] = None
) -> None:
    """Registra una transazione o riallocazione eseguita."""
    conn = get_connection()
    cur = conn.cursor()
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        cur.execute("""
        INSERT INTO rebalance_operations (
            created_at, operation_type, from_agent, to_agent, amount, asset, tx_hash, status, reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
        """, (now_iso, op_type, from_agent, to_agent, amount, asset, tx_hash, status, reason))
        conn.commit()
    except Exception as exc:
        logger.error("Errore salvataggio operazione: %s", exc)
    finally:
        conn.close()

def log_error(error_type: str, message: str, source: str = "coordinator") -> None:
    """Registra un errore rilevato."""
    conn = get_connection()
    cur = conn.cursor()
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        cur.execute("""
        INSERT INTO coordinator_errors (created_at, error_type, error_message, source)
        VALUES (?, ?, ?, ?);
        """, (now_iso, error_type, message, source))
        conn.commit()
    except Exception as exc:
        logger.error("Errore logging errore: %s", exc)
    finally:
        conn.close()

def get_recent_snapshots(limit: int = 100) -> List[Dict[str, Any]]:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
    SELECT id, created_at, total_net_worth_usd, regime, fear_and_greed,
           circuit_breaker_active, pnl_24h_usd, pnl_24h_pct
    FROM portfolio_snapshots
    ORDER BY id DESC LIMIT ?;
    """, (limit,))
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return list(reversed(rows))

def get_last_snapshot_details() -> Dict[str, Any]:
    """Contenuto completo dell'ultimo snapshot, {} se non ce ne sono."""
    conn = get_connection()
    try:
        row = conn.execute("SELECT details_json FROM portfolio_snapshots ORDER BY id DESC LIMIT 1;").fetchone()
        return json.loads(row["details_json"] or "{}") if row else {}
    finally:
        conn.close()

def get_recent_operations(limit: int = 50) -> List[Dict[str, Any]]:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
    SELECT id, created_at, operation_type, from_agent, to_agent, amount, asset, tx_hash, status, reason
    FROM rebalance_operations
    ORDER BY id DESC LIMIT ?;
    """, (limit,))
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows

def get_recent_errors(limit: int = 20) -> List[Dict[str, Any]]:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
    SELECT id, created_at, error_type, error_message, source
    FROM coordinator_errors
    ORDER BY id DESC LIMIT ?;
    """, (limit,))
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows

def get_agents_historical_pnl() -> Dict[str, Dict[str, Any]]:
    """Calcola PnL e variazione percentuale dell'equity per ciascun agente.

    La baseline è il primo snapshot con equity > 0 (prima del finanziamento l'equity è 0
    e la percentuale non sarebbe calcolabile). I trasferimenti USDC eseguiti dopo la
    baseline (depositi/prelievi del coordinator) vengono sottratti, così il PnL riflette
    solo il rendimento reale. Se non esiste una baseline valida, pnl_pct è None (N/A).
    """
    conn = get_connection()
    cur = conn.cursor()
    performance: Dict[str, Dict[str, Any]] = {}
    try:
        cur.execute("SELECT DISTINCT agent_id FROM agent_snapshots;")
        agent_ids = [r["agent_id"] for r in cur.fetchall()]
        for aid in agent_ids:
            cur.execute(
                "SELECT id, created_at, equity_usd FROM agent_snapshots "
                "WHERE agent_id = ? AND equity_usd > 0 ORDER BY id ASC LIMIT 1;", (aid,))
            first_row = cur.fetchone()
            cur.execute(
                "SELECT id, created_at, equity_usd FROM agent_snapshots WHERE agent_id = ? ORDER BY id DESC LIMIT 1;",
                (aid,))
            last_row = cur.fetchone()

            if not first_row or not last_row:
                performance[aid] = {
                    "initial_equity_usd": 0.0,
                    "current_equity_usd": round(float(last_row["equity_usd"] or 0.0), 2) if last_row else 0.0,
                    "net_flows_usd": 0.0,
                    "pnl_usd": 0.0,
                    "pnl_pct": None,
                    "snapshots_count": 0,
                }
                continue

            initial_eq = float(first_row["equity_usd"])
            current_eq = float(last_row["equity_usd"] or 0.0)

            cur.execute(
                "SELECT COUNT(*) AS cnt FROM agent_snapshots WHERE agent_id = ? AND id >= ?;",
                (aid, first_row["id"]))
            snaps_count = int(cur.fetchone()["cnt"] or 1)

            if last_row["id"] <= first_row["id"]:
                net_flows = 0.0
            else:
                # Each snapshot already reflects the transfers made before it: count only later ones.
                cur.execute(
                    "SELECT COALESCE(SUM(CASE WHEN to_agent = ? THEN amount ELSE 0 END), 0) "
                    "     - COALESCE(SUM(CASE WHEN from_agent = ? THEN amount ELSE 0 END), 0) AS net "
                    "FROM rebalance_operations "
                    "WHERE asset = 'USDC' AND status IN ('SUCCESS', 'SIMULATED') "
                    "  AND created_at > ? AND created_at <= ?;",
                    (aid, aid, first_row["created_at"], last_row["created_at"]))
                net_flows = float(cur.fetchone()["net"] or 0.0)

            diff_usd = current_eq - initial_eq - net_flows
            invested = initial_eq + max(net_flows, 0.0)
            diff_pct = (diff_usd / invested * 100.0) if invested > 0.0 else None
            performance[aid] = {
                "initial_equity_usd": round(initial_eq, 2),
                "current_equity_usd": round(current_eq, 2),
                "net_flows_usd": round(net_flows, 2),
                "pnl_usd": round(diff_usd, 2),
                "pnl_pct": round(diff_pct, 2) if diff_pct is not None else None,
                "snapshots_count": snaps_count,
            }
    except Exception as exc:
        logger.debug("Errore calcolo PnL storico agenti: %s", exc)
    finally:
        conn.close()
    return performance


def get_agents_adjusted_performance(window_hours: float = 24.0) -> Dict[str, Dict[str, Any]]:
    """
    Rendimento per agente al netto dei trasferimenti di capitale (rebalance/sweep USDC eseguiti on-chain).

    PnL = equity finale - equity iniziale - flussi netti (entrate - uscite). Ogni snapshot riflette i
    trasferimenti avvenuti prima del suo timestamp (il coordinator rilegge gli agenti dopo averli eseguiti),
    quindi contano i flussi tra lo snapshot di riferimento e quello finale.
    Ritorna, per ogni agente, il rendimento totale (dal primo snapshot) e quello sulla finestra `window_hours`.
    """
    conn = get_connection()
    cur = conn.cursor()
    result: Dict[str, Dict[str, Any]] = {}
    try:
        cur.execute("SELECT agent_id, created_at, equity_usd FROM agent_snapshots ORDER BY id ASC;")
        series: Dict[str, List[Any]] = {}
        for r in cur.fetchall():
            series.setdefault(r["agent_id"], []).append((r["created_at"], float(r["equity_usd"] or 0.0)))

        cur.execute("""
            SELECT created_at, from_agent, to_agent, amount FROM rebalance_operations
            WHERE status IN ('SUCCESS', 'SIMULATED') AND asset = 'USDC' ORDER BY id ASC;
        """)
        ops = [dict(r) for r in cur.fetchall()]

        def _perf(aid: str, rows: List[Any], ref_idx: int) -> Dict[str, float]:
            last_idx = len(rows) - 1
            if last_idx <= ref_idx:
                return {"pnl_usd": 0.0, "pnl_pct": 0.0}
            ref_eq = rows[ref_idx][1]
            lo = rows[ref_idx][0]
            hi = rows[last_idx][0]
            inflow = outflow = 0.0
            for o in ops:
                if not (lo < o["created_at"] <= hi):
                    continue
                if o["to_agent"] == aid:
                    inflow += float(o["amount"])
                if o["from_agent"] == aid:
                    outflow += float(o["amount"])
            pnl = rows[last_idx][1] - ref_eq - inflow + outflow
            base = ref_eq + inflow
            return {"pnl_usd": round(pnl, 2), "pnl_pct": round(pnl / base * 100.0, 2) if base > 0 else 0.0}

        cutoff = (datetime.now(timezone.utc) - timedelta(hours=window_hours)).isoformat()
        for aid, rows in series.items():
            total = _perf(aid, rows, 0)
            ref = next((i for i in range(len(rows) - 1, -1, -1) if rows[i][0] <= cutoff), 0)
            win = _perf(aid, rows, ref)
            result[aid] = {
                "pnl_usd": total["pnl_usd"], "pnl_pct": total["pnl_pct"],
                "pnl_window_usd": win["pnl_usd"], "pnl_window_pct": win["pnl_pct"],
                "window_hours": window_hours, "since": rows[0][0], "snapshots": len(rows),
            }
    except Exception as exc:
        logger.debug("Errore calcolo performance agenti: %s", exc)
    finally:
        conn.close()
    return result


def reset_stats() -> Dict[str, int]:
    """Azzera snapshot, storico operazioni ed errori mantenendo intatto lo schema."""
    conn = get_connection()
    cur = conn.cursor()
    deleted: Dict[str, int] = {}
    try:
        for table in ("agent_snapshots", "portfolio_snapshots", "rebalance_operations", "coordinator_errors"):
            cur.execute(f"DELETE FROM {table};")
            deleted[table] = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return deleted
