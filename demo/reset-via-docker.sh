#!/usr/bin/env bash
# 重置 Docker Compose 环境：删卷重建，恢复到首启状态。
set -euo pipefail
cd "$(dirname "$0")/.."

docker compose down -v
rm -rf ./data
docker compose up --build -d
echo "等待服务就绪..."
for _ in $(seq 1 30); do
  if curl -sf http://127.0.0.1:8000/health >/dev/null; then
    echo "ready"; docker compose ps; exit 0
  fi
  sleep 1
done
echo "服务未在 30s 内就绪" >&2
docker compose logs --tail=50
exit 1
