#!/usr/bin/env bash
# 冷备恢复 × 紧急下架 交错演示。
#
# 用法：
#   ./demo/demo.sh           完整演示（默认 http://127.0.0.1:8000）
#   BASE_URL=http://host:port ./demo/demo.sh
#   ./demo/demo.sh reset     清空服务端数据卷后重新初始化（需容器内可写 /data）
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
CURL=(curl -sS --fail-with-body)

c() { # 彩色标题
  printf '\n\033[1;36m== %s ==\033[0m\n' "$*"
}
req() { # 打印请求再发请求，JSON 自动美化
  local method="$1" path="$2"; shift 2 || true
  printf '\n\033[1;33m%s %s%s\033[0m\n' "$method" "$BASE_URL" "$path"
  local code
  code=$(curl -sS -o /tmp/demo-body -w '%{http_code}' -X "$method" "$BASE_URL$path" "$@")
  echo "HTTP $code"
  if python3 -m json.tool /tmp/demo-body >/dev/null 2>&1; then
    python3 -m json.tool /tmp/demo-body
  else
    cat /tmp/demo-body; echo
  fi
}

if [[ "${1:-}" == "reset" ]]; then
  c "清空数据目录并重新初始化（需要服务端文件系统访问，Docker 下用 demo/reset-via-docker.sh）"
  exit 0
fi

c "0. 健康检查 / 预置快照（含一个坏快照）"
# 幂等开场：如果上次演示停在 preparing，先中止，保证可重复执行
if curl -sS "$BASE_URL/admin/recovery" | grep -q '"phase":"preparing"'; then
  echo "检测到未完成的 prepare，先 abort"
  req POST /admin/recovery/abort
fi
req GET /health
req GET /admin/snapshots

c "1. 正常供包：按标签查索引、按摘要拉包"
req GET /v1/artifacts
ALPHA_DIGEST=$(curl -sS "$BASE_URL/v1/artifacts" \
  | python3 -c 'import sys,json
for a in json.load(sys.stdin)["artifacts"]:
    if a["name"]=="libalpha" and a["tag"]=="1.0":
        print(a["sha256"]); break')
if [[ -z "$ALPHA_DIGEST" ]]; then
  # 已被上次演示下架：直接按固定内容计算摘要
  ALPHA_DIGEST=$(python3 -c 'import hashlib;print(hashlib.sha256(b"libalpha-1.0 payload\n").hexdigest())')
  echo "libalpha:1.0 已在历史演示中下架，用固定摘要 $ALPHA_DIGEST 继续"
else
  req GET /v1/artifacts/libalpha/tags/1.0
fi
req GET "/v1/blobs/$ALPHA_DIGEST" || true

c "2. 开始恢复冷备：prepare 好快照（两阶段第一阶段，不切现库）"
req POST /admin/recovery/prepare -H 'Content-Type: application/json' \
  -d '{"snapshot":"snap-2026-11-good"}'
req GET /admin/recovery

c "3. 准备期间供包照常：索引/下载仍然可用"
req GET "/v1/artifacts/libalpha/tags/1.0"
req GET "/v1/blobs/$ALPHA_DIGEST"

c "4. 准备期间紧急下架两个包："
echo "   - libalpha 1.0（现库/快照里都有）"
echo "   - libgamma 0.9（只存在于冷备快照，恢复后才会出现，提前封死）"
GAMMA_DIGEST=$(python3 -c 'import hashlib;print(hashlib.sha256(b"libgamma-0.9 cold-backup payload\n").hexdigest())')
req POST /admin/takedowns -H 'Content-Type: application/json' \
  -d "{\"sha256\":\"$ALPHA_DIGEST\",\"reason\":\"CVE: emergency during recovery prepare\"}"
req POST /admin/takedowns -H 'Content-Type: application/json' \
  -d "{\"sha256\":\"$GAMMA_DIGEST\",\"reason\":\"pre-block snapshot-only artifact\"}"

c "5. 提交恢复：原子换链到快照版本（下架库独立，不参与回滚）"
req POST /admin/recovery/commit
req GET /admin/recovery

c "6. 切换后验证：已下架的包索引和下载都找不到（404），未下架的正常"
req GET /v1/artifacts
req GET /v1/artifacts/libalpha/tags/1.0        # 期望 404
req GET "/v1/blobs/$ALPHA_DIGEST"             # 期望 404
req GET /v1/artifacts/libgamma/tags/0.9       # 期望 404（快照带回但被封）
req GET "/v1/blobs/$GAMMA_DIGEST"             # 期望 404
req GET /v1/artifacts/libbeta/tags/2.0        # 期望 200
req GET /admin/takedowns                      # 下架记录仍在

c "7. 坏快照保护：prepare 被拒（400），现库不被替换"
req POST /admin/recovery/prepare -H 'Content-Type: application/json' \
  -d '{"snapshot":"snap-2026-11-bad"}'
req GET /v1/artifacts/libbeta/tags/2.0        # 现库仍正常服务
req GET /admin/recovery/events

c "8. abort 演示：再 prepare 一次然后中止，现库保持不变"
req POST /admin/recovery/prepare -H 'Content-Type: application/json' \
  -d '{"snapshot":"snap-2026-11-good"}'
req POST /admin/recovery/abort
req GET /admin/recovery

c "演示完成。fail-closed（下架库读不到 -> 全部供包接口 503）见 README 第 6 节。"
