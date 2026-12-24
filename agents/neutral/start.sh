#!/bin/bash
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"

echo "========================================================"
echo "Starting Neutral Agent (Base delta-neutral) on Docker"
echo "========================================================"

# Il funding cambia lentamente: un ciclo ogni 30 minuti basta
INTERVAL="${TRADING_INTERVAL:-1800}"

echo "[1/2] Starting Web Dashboard on port ${PORT:-3000}..."
python dashboard.py &

if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ "${TELEGRAM_LISTENER:-true}" = "true" ]; then
    echo "📱 Starting Telegram Bot listener..."
    python telegram_bot.py &
fi

echo "[2/2] Starting neutral loop (interval: ${INTERVAL}s)..."
if [ "${PAPER_TRADING:-false}" = "true" ]; then
    echo "📝 PAPER attivo: portafoglio virtuale."
elif [ "${DRY_RUN:-true}" = "true" ]; then
    echo "🧪 DRY-RUN attivo: nessuna transazione verrà firmata."
fi
echo ""

while true; do
    echo "⏰ [$(date -u +%Y-%m-%dT%H:%M:%SZ)] Running neutral cycle..."
    python main.py
    echo "💤 Sleeping for ${INTERVAL} seconds until next cycle..."
    sleep "${INTERVAL}"
done
