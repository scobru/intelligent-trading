#!/usr/bin/env bash
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"

echo "========================================================"
echo " Starting Intelligent Trading Agent on CapRover / Docker"
echo "========================================================"

# 1-2. In paper trading il conto e' virtuale: il microservizio non serve
SERVICE_PID=""
if [ "${PAPER_TRADING:-false}" = "true" ]; then
    echo "📝 PAPER attivo: conto virtuale, synfutures-service non avviato."
else
    # 1. Start SynFutures Node.js Microservice in background
    # the multi-agent runner gives each agent its own port via SYNFUTURES_SERVICE_URL
    SF_URL="${SYNFUTURES_SERVICE_URL:-http://localhost:3100}"
    export SYNFUTURES_PORT="${SYNFUTURES_PORT:-${SF_URL##*:}}"
    echo "[1/4] Starting SynFutures Node.js microservice on port ${SYNFUTURES_PORT}..."
    cd "$DIR/synfutures-service"
    export SYNFUTURES_SERVICE_URL="$SF_URL"
    # Il servizio Node firma solo con SYNFUTURES_PRIVATE_KEY: il runner passa AGENT_PERP_PRIVATE_KEY come PRIVATE_KEY
    export SYNFUTURES_PRIVATE_KEY="${SYNFUTURES_PRIVATE_KEY:-${PRIVATE_KEY:-}}"
    if [ -d "dist" ]; then
        node dist/index.js &
    else
        npx ts-node src/index.ts &
    fi
    SERVICE_PID=$!
    cd "$DIR"

    # 2. Wait for synfutures-service /health endpoint
    echo "[2/4] Waiting for SynFutures microservice on http://localhost:${SYNFUTURES_PORT:-3100}/health..."
    MAX_TRIES=30
    COUNT=0
    until curl -s http://localhost:${SYNFUTURES_PORT:-3100}/health > /dev/null 2>&1 || [ $COUNT -eq $MAX_TRIES ]; do
        sleep 1
        COUNT=$((COUNT + 1))
    done

    if [ $COUNT -eq $MAX_TRIES ]; then
        echo "⚠️ Warning: synfutures-service did not respond in time, proceeding anyway..."
    else
        echo "✅ SynFutures microservice is ready!"
    fi
fi

# 3. Start Web Dashboard on port 3000 (accessible via CapRover HTTP)
DASHBOARD_PORT="${PORT:-3000}"
echo "[3/4] Starting Web Dashboard on port ${DASHBOARD_PORT}..."
python dashboard.py &
DASHBOARD_PID=$!

# 3b. Start Telegram Bot Listener if configured
TELEGRAM_PID=""
if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ "${TELEGRAM_LISTENER:-true}" = "true" ]; then
    echo "📱 Starting Telegram Bot listener..."
    python telegram_bot.py &
    TELEGRAM_PID=$!
fi

# 3c. Stop loss watchdog (solo live: in paper lo stop loss e' gestito da paper.py)
WATCHDOG_PID=""
if [ "${PAPER_TRADING:-false}" != "true" ]; then
    python watchdog.py &
    WATCHDOG_PID=$!
fi

# Cleanup on exit
cleanup() {
    [ -n "$WATCHDOG_PID" ] && kill $WATCHDOG_PID 2>/dev/null || true
    echo "Stopping background services..."
    [ -n "$SERVICE_PID" ] && kill $SERVICE_PID 2>/dev/null || true
    kill $DASHBOARD_PID 2>/dev/null || true
    [ -n "$TELEGRAM_PID" ] && kill $TELEGRAM_PID 2>/dev/null || true
    exit 0
}
trap cleanup SIGINT SIGTERM

# 4. Execution loop for Python Trading Agent
INTERVAL="${INTERVAL_SECONDS:-900}"  # Default: 15 minutes (900 seconds)

echo "[4/4] Starting trading agent execution loop (Interval: ${INTERVAL}s)..."

if [ "${RUN_ONCE}" = "true" ]; then
    echo "Single run requested (RUN_ONCE=true)..."
    python main.py
    echo "Single execution finished. Keeping container alive for dashboard and microservice."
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
