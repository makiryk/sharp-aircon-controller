#!/bin/bash
set -e

echo "=== sharp-aircon-controller starting ==="

# layout.json が存在しない場合は初期サンプルからコピー
if [ ! -f /app/data/layout.json ] && [ -f /app/data/layout.example.json ]; then
    echo "Creating initial layout.json from layout.example.json..."
    cp /app/data/layout.example.json /app/data/layout.json
fi

# 自動運転ループのインターバル（分、既定10分）
INTERVAL=${AUTO_TUNE_INTERVAL_MINUTES:-10}
MOCK_FLAG=""
if [ "${MOCK_MODE}" = "true" ] || [ "${MOCK_MODE}" = "1" ]; then
    MOCK_FLAG="--mock"
    echo "[MODE] Running in MOCK mode"
else
    echo "[MODE] Running in PRODUCTION mode (connecting to real devices/APIs)"
fi

# バックグラウンドで自動運転デーモンを起動
echo "Starting background auto-tune daemon (interval: ${INTERVAL}m)..."
python -m src.cli ${MOCK_FLAG} daemon --interval ${INTERVAL} &
DAEMON_PID=$!

# フォアグラウンドで FastAPI Web UI サーバーを起動
echo "Starting FastAPI Web UI on http://${WEB_HOST:-0.0.0.0}:${WEB_PORT:-8000}..."
exec uvicorn src.web.app:app --host "${WEB_HOST:-0.0.0.0}" --port "${WEB_PORT:-8000}"
