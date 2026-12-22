"""
Watchdog: Aave non ha ordini di stop on-chain, quindi tra un ciclo dell'agente (15 min) e
l'altro la posizione non sarebbe protetta. Ogni WATCHDOG_INTERVAL_SECONDS controlla stop
loss e health factor e, se serve, chiude. Resta attivo anche con il bot in pausa.
"""
import time

import config
from aave_trader import AaveTrader


def main():
    interval = config.WATCHDOG_INTERVAL_SECONDS
    if interval <= 0:
        print("[watchdog] disattivato (WATCHDOG_INTERVAL_SECONDS=0)")
        return
    print(f"[watchdog] attivo, controllo stop loss e health factor ogni {interval}s")
    while True:
        try:
            closed = AaveTrader().enforce_stops()
            if closed:
                print(f"[watchdog] 🛑 chiusa {closed['symbol']} ({closed['side']}): {closed['reason']}, "
                      f"PnL ${closed['pnl_usd']}")
        except Exception as exc:
            print(f"[watchdog] errore: {exc}")
        time.sleep(interval)


if __name__ == "__main__":
    main()
