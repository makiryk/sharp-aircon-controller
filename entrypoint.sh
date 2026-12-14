#!/bin/bash
set -e

echo "=== sharp-aircon-controller starting ==="

# layout.json が存在しない場合は初期サンプルからコピー
if [ ! -f /app/data/layout.json ] && [ -f /app/data/layout.example.json ]; then
    echo "Creating initial layout.json from layout.example.json..."
    cp /app/data/layout.example.json /app/data/layout.json
fi

# 自動運転ループのインターバル（分、既定30分。0 で自動運転なし）
INTERVAL=${AUTO_TUNE_INTERVAL_MINUTES:-30}
MOCK_FLAG=""
if [ "${MOCK_MODE}" = "true" ] || [ "${MOCK_MODE}" = "1" ]; then
    MOCK_FLAG="--mock"
    echo "[MODE] Running in MOCK mode"
else
    echo "[MODE] Running in PRODUCTION mode (connecting to real devices/APIs)"
fi

# Web UI と自動運転を1つのプロセスで動かす。別プロセスにすると、変更履歴（チャタリング防止）・
# 制御の排他・UDP 3610 の利用・レイアウトの更新がプロセスごとに分かれてしまうため。
echo "Starting Web UI on http://${WEB_HOST:-0.0.0.0}:${WEB_PORT:-8000} with auto-tune every ${INTERVAL}m..."
exec python -m src.web.app ${MOCK_FLAG} --host "${WEB_HOST:-0.0.0.0}" --port "${WEB_PORT:-8000}" --auto-interval "${INTERVAL}"
