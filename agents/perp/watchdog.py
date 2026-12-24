"""
Watchdog: Aave non ha ordini di stop on-chain, quindi tra un ciclo dell'agente (15 min) e
l'altro la posizione non sarebbe protetta. Ogni WATCHDOG_INTERVAL_SECONDS controlla stop
loss e health factor e, se serve, chiude; poi riallinea lo snapshot del conto. Resta attivo anche con il bot in pausa.
"""
import time

import config
import db_utils
from aave_trader import AaveTrader

HEARTBEAT_SECONDS = 3600
SNAPSHOT_MAX_AGE_SECONDS = 1200  # oltre un ciclo (15 min) piu' la sua durata


def sync_snapshot(trader) -> bool:
    """
    Dashboard e Coordinator leggono l'ultimo snapshot, che main.py scrive solo a fine ciclo: se il
    ciclo fallisce, o un nodo RPC in ritardo risponde 0, la posizione aperta resterebbe invisibile.
    """
    last = db_utils.last_snapshot()
    if last and last["age_seconds"] <= SNAPSHOT_MAX_AGE_SECONDS and (
            [(p["symbol"], p["side"]) for p in last["open_positions"]] == trader.held()):
        return False
    db_utils.log_account_status(trader.get_account_status())
    return True


def heartbeat(trader) -> str:
    """Riga periodica nel log: senza, un watchdog morto non si distingue da uno che non ha nulla da fare."""
    positions = trader.get_account_status()["open_positions"]
    if not positions:
        return "attivo, nessuna posizione aperta"
    return "; ".join(f"attivo su {p['symbol']} {p['side']}: prezzo {p['mark_price']}, stop {p['stop_loss_price']}, "
                     f"HF {p['health_factor']}" for p in positions)


def main():
    interval = config.WATCHDOG_INTERVAL_SECONDS
    if interval <= 0:
        print("[watchdog] disattivato (WATCHDOG_INTERVAL_SECONDS=0)")
        return
    print(f"[watchdog] attivo, controllo stop loss e health factor ogni {interval}s")
    next_heartbeat = 0.0
    while True:
        try:
            trader = AaveTrader()
            closed = trader.enforce_stops()
            if closed:
                print(f"[watchdog] 🛑 chiusa {closed['symbol']} ({closed['side']}): {closed['reason']}, "
                      f"PnL ${closed['pnl_usd']}")
            if sync_snapshot(trader):
                print("[watchdog] snapshot del conto riallineato alla chain")
            if time.monotonic() >= next_heartbeat:
                print(f"[watchdog] {heartbeat(trader)}")
                next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS
        except Exception as exc:
            print(f"[watchdog] errore: {exc}")
        time.sleep(interval)


if __name__ == "__main__":
    main()
