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

    cur.execute("CREATE TABLE IF NOT EXISTS strategy_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);")

    conn.commit()
    try:
        _repair_degen_gas(conn)
    except Exception as exc:
        conn.rollback()
        logger.error("Correzione storico Degen non riuscita: %s", exc)
    conn.close()
    logger.info("Database SQLite coordinator inizializzato: %s", config.SQLITE_DB_PATH)

def _repair_degen_gas(conn: sqlite3.Connection) -> None:
    """Una volta sola: toglie dallo storico live il gas ETH di Degen, contato sia nell'equity sia nel
    net worth. Senza, il primo ciclo con i valori corretti sembrerebbe una perdita nelle 24 ore."""
    conn.execute("BEGIN IMMEDIATE")  # coordinator e dashboard avviano init_db insieme
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 1:
        conn.rollback()
        return
    rows = conn.execute("""
        SELECT a.id, a.snapshot_id, a.equity_usd, p.details_json
        FROM agent_snapshots a JOIN portfolio_snapshots p ON p.id = a.snapshot_id
        WHERE a.agent_id = 'degen' AND a.online = 1 AND a.equity_usd > 0 ORDER BY a.id
    """)
    fixes = []
    for r in rows:
        try:
            raw = json.loads(r["details_json"])["agents"]["degen"]["raw"]
            if raw["meta"]["mode"] == "paper":
                continue
            equity = float(raw["usdc_balance"]) + float(raw["tokens_value_usd"])
        except (KeyError, TypeError, ValueError):
            continue
        if r["equity_usd"] - equity > 0.005:
            fixes.append((equity, r["equity_usd"] - equity, r["id"], r["snapshot_id"]))
    for equity, gas, agent_row, snapshot_id in fixes:
        conn.execute("UPDATE agent_snapshots SET equity_usd = ? WHERE id = ?", (equity, agent_row))
        conn.execute("UPDATE portfolio_snapshots SET total_net_worth_usd = total_net_worth_usd - ? WHERE id = ?",
                     (gas, snapshot_id))
    latest = conn.execute("SELECT id, total_net_worth_usd, details_json FROM portfolio_snapshots "
                          "ORDER BY id DESC LIMIT 1").fetchone()
    if fixes and latest["id"] == fixes[-1][3]:
        # The dashboard shows this one until the next cycle
        details = json.loads(latest["details_json"])
        details["agents"]["degen"]["equity_usd"] = fixes[-1][0]
        details["total_net_worth_usd"] = latest["total_net_worth_usd"]
        conn.execute("UPDATE portfolio_snapshots SET details_json = ? WHERE id = ?", (json.dumps(details), latest["id"]))
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    if fixes:
        logger.info("Storico corretto: gas ETH di Degen tolto da %d snapshot.", len(fixes))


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

def _agent_series(conn: sqlite3.Connection) -> Dict[str, List[Any]]:
    """Per agente, (created_at, equity) dal primo snapshot finanziato. Gli snapshot offline valgono
    $0 per mancanza di dati, non per una perdita: restano fuori."""
    series: Dict[str, List[Any]] = {}
    for r in conn.execute("SELECT agent_id, online, created_at, equity_usd FROM agent_snapshots ORDER BY id ASC;"):
        rows = series.setdefault(r["agent_id"], [])
        equity = float(r["equity_usd"] or 0.0)
        if r["online"] and (rows or equity > 0):
            rows.append((r["created_at"], equity))
    return series


def _usdc_transfers(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    return [dict(r) for r in conn.execute("""
        SELECT created_at, from_agent, to_agent, amount FROM rebalance_operations
        WHERE status IN ('SUCCESS', 'SIMULATED') AND asset = 'USDC' ORDER BY id ASC;
    """)]


def _flow_adjusted_pnl(aid: str, rows: List[Any], transfers: List[Dict[str, Any]], ref: int = 0) -> Dict[str, Any]:
    """PnL tra rows[ref] e l'ultimo snapshot, al netto dei trasferimenti. Ogni snapshot riflette gia' i
    trasferimenti precedenti: contano solo quelli successivi al riferimento.
    La percentuale e' sul massimo capitale versato insieme: sui soli flussi netti un bot finanziato e poi
    svuotato divide per quasi zero, sulla somma degli ingressi lo stesso capitale conta piu' volte."""
    start_ts, start_eq = rows[ref]
    end_ts, end_eq = rows[-1]
    net = peak = 0.0
    for t in transfers:
        if start_ts < t["created_at"] <= end_ts:
            net += float(t["amount"]) * ((t["to_agent"] == aid) - (t["from_agent"] == aid))
            peak = max(peak, net)
    pnl = end_eq - start_eq - net
    base = start_eq + peak
    return {"pnl_usd": round(pnl, 2), "pnl_pct": round(pnl / base * 100.0, 2) if base > 0 else 0.0,
            "net_flows_usd": round(net, 2)}


def get_agents_historical_pnl() -> Dict[str, Dict[str, Any]]:
    """Rendimento totale di ciascun agente dal primo finanziamento, al netto dei trasferimenti.
    Senza una baseline valida pnl_pct e' None (N/A)."""
    conn = get_connection()
    performance: Dict[str, Dict[str, Any]] = {}
    try:
        transfers = _usdc_transfers(conn)
        for aid, rows in _agent_series(conn).items():
            pnl = (_flow_adjusted_pnl(aid, rows, transfers) if rows
                   else {"pnl_usd": 0.0, "pnl_pct": None, "net_flows_usd": 0.0})
            performance[aid] = {
                "initial_equity_usd": round(rows[0][1], 2) if rows else 0.0,
                "current_equity_usd": round(rows[-1][1], 2) if rows else 0.0,
                "snapshots_count": len(rows),
                **pnl,
            }
    except Exception as exc:
        logger.debug("Errore calcolo PnL storico agenti: %s", exc)
    finally:
        conn.close()
    return performance


def get_agents_adjusted_performance(window_hours: float = 24.0) -> Dict[str, Dict[str, Any]]:
    """Come get_agents_historical_pnl, con in piu' il rendimento sulla finestra `window_hours`.
    Gli agenti mai finanziati non compaiono."""
    conn = get_connection()
    result: Dict[str, Dict[str, Any]] = {}
    try:
        transfers = _usdc_transfers(conn)
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=window_hours)).isoformat()
        for aid, rows in _agent_series(conn).items():
            if not rows:
                continue
            total = _flow_adjusted_pnl(aid, rows, transfers)
            ref = next((i for i in range(len(rows) - 1, -1, -1) if rows[i][0] <= cutoff), 0)
            win = _flow_adjusted_pnl(aid, rows, transfers, ref)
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


def get_manual_weights() -> Optional[Dict[str, float]]:
    """Quote fra i bot scelte dall'utente, None se decidono regime e AI. Un errore di lettura risale:
    il ciclo si ferma, invece di spostare capitale contro la scelta dell'utente."""
    conn = get_connection()
    try:
        row = conn.execute("SELECT value FROM strategy_settings WHERE key = 'manual_weights'").fetchone()
        weights = json.loads(row["value"]) if row else {}
    finally:
        conn.close()

    # Un bot tolto da STRATEGIES dopo la scelta non va piu' finanziato
    weights = {aid: w for aid, w in weights.items() if aid in config.AGENTS}
    return weights if any(weights.values()) else None

def set_manual_weights(weights: Optional[Dict[str, float]]) -> None:
    """Fissa le quote fra i bot scelte dall'utente; None torna alla gestione automatica."""
    conn = get_connection()
    try:
        if weights is None:
            conn.execute("DELETE FROM strategy_settings WHERE key = 'manual_weights'")
        else:
            conn.execute("INSERT OR REPLACE INTO strategy_settings (key, value) VALUES ('manual_weights', ?)",
                         (json.dumps(weights),))
        conn.commit()
    finally:
        conn.close()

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
