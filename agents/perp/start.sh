#!/usr/bin/env bash
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"

echo "========================================================"
echo " Starting Intelligent Trading Agent on CapRover / Docker"
echo "========================================================"

# 1. Start Web Dashboard on port 3000 (accessible via CapRover HTTP)
DASHBOARD_PORT="${PORT:-3000}"
echo "[1/2] Starting Web Dashboard on port ${DASHBOARD_PORT}..."
python dashboard.py &
DASHBOARD_PID=$!

# 1b. Start Telegram Bot Listener if configured
TELEGRAM_PID=""
if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ "${TELEGRAM_LISTENER:-true}" = "true" ]; then
    echo "📱 Starting Telegram Bot listener..."
    python telegram_bot.py &
    TELEGRAM_PID=$!
fi

# 1c. Stop loss e health factor tra un ciclo e l'altro (in paper se ne occupa paper.py)
WATCHDOG_PID=""
if [ "${PAPER_TRADING:-false}" != "true" ]; then
    # Se muore (es. memoria esaurita) la posizione resterebbe senza stop loss: va riavviato
    until python -u watchdog.py; do
        echo "[watchdog] 🚨 terminato con errore, riavvio tra 10s"
        sleep 10
    done &
    WATCHDOG_PID=$!
fi

# Cleanup on exit
cleanup() {
    [ -n "$WATCHDOG_PID" ] && kill $WATCHDOG_PID 2>/dev/null || true
    echo "Stopping background services..."
    kill $DASHBOARD_PID 2>/dev/null || true
    [ -n "$TELEGRAM_PID" ] && kill $TELEGRAM_PID 2>/dev/null || true
    exit 0
}
trap cleanup SIGINT SIGTERM

# 2. Execution loop for Python Trading Agent
INTERVAL="${INTERVAL_SECONDS:-900}"  # Default: 15 minutes (900 seconds)

echo "[2/2] Starting trading agent execution loop (Interval: ${INTERVAL}s)..."

if [ "${RUN_ONCE}" = "true" ]; then
    echo "Single run requested (RUN_ONCE=true)..."
    python main.py
    echo "Single execution finished. Keeping container alive for dashboard."
    wait $DASHBOARD_PID
else
    while true; do
        echo ""
        echo "⏰ [$(date -u +"%Y-%m-%dT%H:%M:%SZ")] Running trading cycle..."
        python main.py || echo "⚠️ Warning: main.py exited with an error, retrying in next cycle."
        echo "💤 Sleeping for ${INTERVAL} seconds until next cycle..."
        sleep "${INTERVAL}" &
        wait $!
    done
fi
