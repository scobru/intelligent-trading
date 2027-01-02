"""
Persistenza SQLite per il bot DCA e Ribilanciatore.
Salva storico dei ribilanciamenti, acquisti DCA, snapshot dell'equity e sentiment.
"""

import json
import logging
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional

import config

logger = logging.getLogger(__name__)


def _connect():
    os.makedirs(os.path.dirname(os.path.abspath(config.SQLITE_DB_PATH)), exist_ok=True)
    conn = sqlite3.connect(config.SQLITE_DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                total_value_usd REAL NOT NULL,
                fng_value INTEGER,
                fng_class TEXT,
                balances_json TEXT,
                weights_json TEXT,
                raw_json TEXT
            );

            CREATE TABLE IF NOT EXISTS operations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                operation TEXT NOT NULL,
                amount_usd REAL,
                details_json TEXT,
                result_json TEXT,
                status TEXT,
                reason TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_snapshots_created ON snapshots(created_at);
            CREATE INDEX IF NOT EXISTS idx_operations_created ON operations(created_at);

            CREATE TABLE IF NOT EXISTS bot_control (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
        """)
        try:
            conn.execute("ALTER TABLE snapshots ADD COLUMN raw_json TEXT")
        except Exception:
            pass


def log_snapshot(status: Dict[str, Any]):
    try:
        init_db()
        now = time.time()
        fng = status.get("sentiment") or {}
        portfolio = status.get("portfolio") or {}
        assets = portfolio.get("assets", {})

        with _connect() as conn:
            conn.execute("""
                INSERT INTO snapshots (created_at, total_value_usd, fng_value, fng_class, balances_json, weights_json, raw_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                now,
                float(status.get("total_value_usd", 0.0)),
                int(fng.get("value", 50)) if fng.get("value") is not None else None,
                str(fng.get("classification", "")),
                json.dumps(status.get("balances", {}), default=str),
                json.dumps({s: a.get("current_weight") for s, a in assets.items()}, default=str),
                json.dumps(status, default=str),
            ))
    except Exception as exc:
        logger.warning("Errore salvataggio snapshot a DB: %s", exc)


def fetch_latest_status() -> Optional[Dict[str, Any]]:
    """Restituisce l'ultimo stato salvato dal ciclo in SQLite.
    Se disponibile, evita chiamate RPC dirette da dashboard o Coordinator."""
    try:
        init_db()
        with _connect() as conn:
            row = conn.execute(
                "SELECT raw_json FROM snapshots WHERE raw_json IS NOT NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row and row["raw_json"]:
                return json.loads(row["raw_json"])
    except Exception as exc:
        logger.debug("Impossibile recuperare ultimo status DCA da DB: %s", exc)
    return None


def get_price_peaks(hours: float) -> Dict[str, float]:
    """Prezzo massimo di ogni token negli snapshot delle ultime `hours` ore."""
    peaks: Dict[str, float] = {}
    try:
        init_db()
        with _connect() as conn:
            rows = conn.execute(
                "SELECT raw_json FROM snapshots WHERE raw_json IS NOT NULL AND created_at >= ?",
                (time.time() - hours * 3600.0,),
            ).fetchall()
        for row in rows:
            for sym, price in (json.loads(row["raw_json"]).get("prices") or {}).items():
                peaks[sym] = max(peaks.get(sym, 0.0), float(price or 0.0))
    except Exception as exc:
        logger.warning("Massimi dei prezzi non leggibili: %s", exc)
    return peaks


def log_operation(action: Dict[str, Any], result: Dict[str, Any]):
    try:
        init_db()
        now = time.time()
        op = action.get("operation", "unknown")
        amt = float(action.get("amount_usd", action.get("total_usd", 0.0)))
        status = result.get("status", "unknown")
        reason = action.get("reason", "")

        with _connect() as conn:
            conn.execute("""
                INSERT INTO operations (created_at, operation, amount_usd, details_json, result_json, status, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                now, op, amt,
                json.dumps(action, default=str),
                json.dumps(result, default=str),
                status, reason
            ))
    except Exception as exc:
        logger.warning("Errore salvataggio operazione a DB: %s", exc)


def get_recent_snapshots(limit: int = 100) -> List[Dict[str, Any]]:
    try:
        init_db()
        with _connect() as conn:
            rows = conn.execute(
                "SELECT * FROM snapshots ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in reversed(rows)]
    except Exception:
        return []


def get_recent_operations(limit: int = 50) -> List[Dict[str, Any]]:
    try:
        init_db()
        with _connect() as conn:
            rows = conn.execute(
                "SELECT * FROM operations ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception:
        return []


def is_bot_paused() -> bool:
    """Verifica se il bot DCA e' in stato di pausa."""
    try:
        init_db()
        with _connect() as conn:
            row = conn.execute("SELECT value FROM bot_control WHERE key = 'is_paused'").fetchone()
            if row:
                return str(row["value"]).lower() in ("1", "true", "yes")
    except Exception:
        pass
    return False


def get_pause_info() -> Dict[str, Any]:
    """Recupera dettagli sullo stato di pausa del bot."""
    info = {"is_paused": False, "reason": "", "updated_at": ""}
    try:
        init_db()
        with _connect() as conn:
            rows = conn.execute("SELECT key, value, updated_at FROM bot_control WHERE key IN ('is_paused', 'pause_reason')").fetchall()
            for row in rows:
                if row["key"] == "is_paused":
                    info["is_paused"] = str(row["value"]).lower() in ("1", "true", "yes")
                    info["updated_at"] = row["updated_at"]
                elif row["key"] == "pause_reason":
                    info["reason"] = row["value"]
    except Exception:
        pass
    return info


def set_bot_paused(paused: bool, reason: str = "") -> None:
    """Imposta o rimuove lo stato di pausa del bot DCA."""
    init_db()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    val = "1" if paused else "0"
    with _connect() as conn:
        conn.execute("""
            INSERT INTO bot_control (key, value, updated_at) VALUES ('is_paused', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;
        """, (val, now))
        conn.execute("""
            INSERT INTO bot_control (key, value, updated_at) VALUES ('pause_reason', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;
        """, (reason or ("Pausa da Coordinatore/Operatore" if paused else "Operativo"), now))


def get_manual_weights() -> Optional[Dict[str, float]]:
    """Pesi target scelti dall'utente, None se decide l'AI. Un errore di lettura risale:
    il ciclo si ferma, invece di operare con pesi diversi da quelli scelti."""
    init_db()
    with _connect() as conn:
        row = conn.execute("SELECT value FROM bot_control WHERE key = 'manual_weights'").fetchone()
    return json.loads(row["value"]) if row else None


def set_manual_weights(weights: Optional[Dict[str, float]]) -> None:
    """Fissa i pesi scelti dall'utente; None li toglie e l'AI torna a decidere.
    Stanno qui e non nel file di stato, che il ciclo in corso riscriverebbe per intero."""
    init_db()
    with _connect() as conn:
        if weights is None:
            conn.execute("DELETE FROM bot_control WHERE key = 'manual_weights'")
        else:
            conn.execute("INSERT OR REPLACE INTO bot_control (key, value, updated_at) VALUES ('manual_weights', ?, ?)",
                         (json.dumps(weights), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))


def reset_stats() -> Dict[str, int]:
    """Azzera snapshot e storico operazioni mantenendo stato e controlli."""
    init_db()
    deleted: Dict[str, int] = {}
    with _connect() as conn:
        for table in ("snapshots", "operations"):
            cur = conn.execute(f"DELETE FROM {table};")
            deleted[table] = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
    return deleted
