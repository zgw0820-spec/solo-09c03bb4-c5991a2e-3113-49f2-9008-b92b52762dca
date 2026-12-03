#!/usr/bin/env bash
# 带 WAL 的只读冷备恢复演示。
#
# 预置快照 snap-2026-12-wal：
#   - registry.db 只读，最近“已提交”的 libwal:1.0 记录只存在于 registry.db-wal
#   - WAL 尾部有一帧撕裂（未提交）的 libwal:0.1，恢复后绝不能上线
#
# 用法：
#   ./demo/demo-wal-recovery.sh
#   BASE_URL=http://host:port ./demo/demo-wal-recovery.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
SNAPSHOT="snap-2026-12-wal"

c() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
req() {
  local method="$1" path="$2"; shift 2 || true
  printf '\n\033[1;33m%s %s%s\033[0m\n' "$method" "$BASE_URL" "$path"
  local code
  code=$(curl -sS -o /tmp/demo-wal-body -w '%{http_code}' -X "$method" "$BASE_URL$path" "$@")
  echo "HTTP $code"
  if python3 -m json.tool /tmp/demo-wal-body >/dev/null 2>&1; then
    python3 -m json.tool /tmp/demo-wal-body
  else
    cat /tmp/demo-wal-body; echo
  fi
}

WAL_DIGEST=$(python3 -c 'import hashlib;print(hashlib.sha256(b"libwal-1.0 wal-only committed payload\n").hexdigest())')
TORN_DIGEST=$(python3 -c 'import hashlib;print(hashlib.sha256(b"libwal-0.1 never-committed payload\n").hexdigest())')

c "0. 健康检查；快照清单应标注 $SNAPSHOT 带 WAL 且校验通过（只读探测，不改原件）"
req GET /health
req GET /admin/snapshots

c "1. 恢复前：WAL 里的已提交包现在还查不到（现库没有该记录）"
req GET /v1/artifacts/libwal/tags/1.0 || true
req GET "/v1/blobs/$WAL_DIGEST" || true

c "2. prepare：复制只读冷备到暂存，在暂存里合并 WAL（备份原件零改动）"
req POST /admin/recovery/prepare -H 'Content-Type: application/json' \
  -d "{\"snapshot\":\"$SNAPSHOT\"}"
req GET /admin/recovery

c "3. 准备期间现库照常供包（切换还没发生）"
req GET /v1/artifacts/libalpha/tags/1.0
req GET /v1/artifacts/libwal/tags/1.0 || true   # 仍是 404：暂存不影响现库

c "4. commit：提交前再次全量校验并与准备时确认的记录对账，然后原子换链"
req POST /admin/recovery/commit
req GET /admin/recovery

c "5. 切换后：WAL 中已提交且未下架的包可按标签查、按摘要下载"
req GET /v1/artifacts/libwal/tags/1.0
req GET "/v1/blobs/$WAL_DIGEST"

c "6. 未提交的撕裂帧记录没有上线（索引 404，摘要也 404）"
req GET /v1/artifacts/libwal/tags/0.1 || true
req GET "/v1/blobs/$TORN_DIGEST" || true

c "7. 新库仍可上传并立即拉取"
UPLOAD_PAYLOAD="post-recovery upload $(date +%s%N)"
req POST /v1/artifacts \
  -H 'X-Artifact-Name: libafter' -H 'X-Artifact-Tag: 3.0' \
  --data-binary "$UPLOAD_PAYLOAD"
UPLOAD_DIGEST=$(python3 -c "import hashlib,sys;print(hashlib.sha256(sys.argv[1].encode()).hexdigest())" "$UPLOAD_PAYLOAD")
req GET "/v1/blobs/$UPLOAD_DIGEST"

c "8. 下架在新库上继续生效（下架库独立，不随恢复回滚）"
req POST /admin/takedowns -H 'Content-Type: application/json' \
  -d "{\"sha256\":\"$WAL_DIGEST\",\"reason\":\"block after wal recovery\"}"
req GET /v1/artifacts/libwal/tags/1.0 || true
req GET "/v1/blobs/$WAL_DIGEST" || true

echo
echo "演示完成。可对照宿主机数据卷确认 snapshots/$SNAPSHOT 仍为只读且内容未变："
echo "  ls -l data/snapshots/$SNAPSHOT"
