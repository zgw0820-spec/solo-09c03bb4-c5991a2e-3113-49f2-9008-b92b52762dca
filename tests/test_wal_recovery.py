"""WAL 冷备恢复与提交对账测试。

覆盖：
- 只读冷备（主库只读 + WAL 含已提交记录与撕裂帧）恢复后：
  已提交记录上线、未提交记录不上线、备份原件零改动、准备期间现库照常供包
- 不带 WAL 的旧快照仍可恢复
- commit 对账：暂存索引丢记录/多记录、blob 与索引对不上 -> 400 且不换链
- 恢复后新库仍可上传
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

from app.storage import sha256_bytes

WAL_SNAPSHOT = "snap-2026-12-wal"
GOOD_SNAPSHOT = "snap-2026-11-good"

WAL_PAYLOAD = b"libwal-1.0 wal-only committed payload\n"
TORN_PAYLOAD = b"libwal-0.1 never-committed payload\n"


def _digest(payload: bytes) -> str:
    return sha256_bytes(payload)


def _tree_digest(root: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        h.update(str(path.relative_to(root)).encode())
        h.update(path.read_bytes())
    return h.hexdigest()


def _snapshot_dir(ctx) -> Path:
    return ctx["config"].SNAPSHOTS_DIR / WAL_SNAPSHOT


def _staging_dir(ctx) -> Path:
    return Path(ctx["client"].get("/admin/recovery").json()["staging_path"])


# ---------- WAL 冷备主路径 ----------

def test_wal_snapshot_is_readonly_and_has_wal(ctx):
    snap = _snapshot_dir(ctx)
    db = snap / "registry.db"
    wal = db.with_name("registry.db-wal")
    assert wal.is_file()
    assert not os.access(db, os.W_OK)
    assert not os.access(wal, os.W_OK)
    # 快照清单标注 WAL 且只读探测通过
    snaps = {s["name"]: s for s in ctx["client"].get("/admin/snapshots").json()["snapshots"]}
    assert snaps[WAL_SNAPSHOT]["valid"] is True
    assert snaps[WAL_SNAPSHOT]["has_wal"] is True


def test_prepare_does_not_modify_readonly_backup(ctx):
    c = ctx["client"]
    snap = _snapshot_dir(ctx)
    before = _tree_digest(snap)
    modes_before = {p: p.stat().st_mode for p in snap.rglob("*")}

    r = c.post("/admin/recovery/prepare", json={"snapshot": WAL_SNAPSHOT})
    assert r.status_code == 200, r.text
    assert r.json()["wal_recovered"] is True

    assert _tree_digest(snap) == before, "备份原件内容必须字节级不变"
    assert {p: p.stat().st_mode for p in snap.rglob("*")} == modes_before
    # 备份目录里不应产生任何新文件（不可变连接不建 -shm、不回写主库）
    assert {p.name for p in snap.iterdir()} == {"registry.db", "registry.db-wal",
                                                 "registry.db-shm", "blobs"}


def test_wal_commit_recovers_committed_hides_uncommitted(ctx):
    c = ctx["client"]
    wal_digest = _digest(WAL_PAYLOAD)
    torn_digest = _digest(TORN_PAYLOAD)

    # 恢复前：WAL 里的已提交包在现库不存在
    assert c.get("/v1/artifacts/libwal/tags/1.0").status_code == 404

    assert c.post("/admin/recovery/prepare",
                  json={"snapshot": WAL_SNAPSHOT}).status_code == 200

    # 准备期间现库照常供包，且暂存内容不影响现库
    assert c.get("/v1/artifacts/libalpha/tags/1.0").status_code == 200
    assert c.get("/v1/artifacts/libwal/tags/1.0").status_code == 404

    r = c.post("/admin/recovery/commit")
    assert r.status_code == 200, r.text
    assert c.get("/admin/recovery").json()["phase"] == "idle"

    # 已提交且未下架：按标签查到、按摘要下载
    idx = c.get("/v1/artifacts/libwal/tags/1.0")
    assert idx.status_code == 200
    assert idx.json()["sha256"] == wal_digest
    blob = c.get(f"/v1/blobs/{wal_digest}")
    assert blob.status_code == 200
    assert blob.content == WAL_PAYLOAD

    # 未提交的撕裂帧记录没有上线
    assert c.get("/v1/artifacts/libwal/tags/0.1").status_code == 404
    assert c.get(f"/v1/blobs/{torn_digest}").status_code == 404

    # 发布版本是干净单库：WAL 边车已合并删除
    release = ctx["config"].CURRENT_LINK.resolve()
    assert not (release / "registry.db-wal").exists()
    assert not (release / "registry.db-shm").exists()
    # manifest 作为审计文件随版本保留
    assert (release / "recovery-manifest.json").is_file()


def test_upload_works_after_wal_recovery(ctx):
    c = ctx["client"]
    c.post("/admin/recovery/prepare", json={"snapshot": WAL_SNAPSHOT})
    assert c.post("/admin/recovery/commit").status_code == 200

    payload = b"upload after wal recovery\n"
    r = c.post(
        "/v1/artifacts",
        content=payload,
        headers={"X-Artifact-Name": "libafter", "X-Artifact-Tag": "1.0"},
    )
    assert r.status_code == 201
    digest = r.json()["sha256"]
    assert digest == _digest(payload)
    assert c.get(f"/v1/blobs/{digest}").status_code == 200
    assert c.get("/v1/artifacts/libafter/tags/1.0").status_code == 200


def test_legacy_snapshot_without_wal_still_recovers(ctx):
    c = ctx["client"]
    good = ctx["config"].SNAPSHOTS_DIR / GOOD_SNAPSHOT
    assert not (good / "registry.db-wal").exists()
    assert c.post("/admin/recovery/prepare",
                  json={"snapshot": GOOD_SNAPSHOT}).status_code == 200
    assert c.post("/admin/recovery/commit").status_code == 200
    # 快照独有包上线
    assert c.get("/v1/artifacts/libgamma/tags/0.9").status_code == 200


# ---------- commit 对账：暂存被篡改必须拒绝切换 ----------

def _prepare_wal(ctx):
    c = ctx["client"]
    assert c.post("/admin/recovery/prepare",
                  json={"snapshot": WAL_SNAPSHOT}).status_code == 200
    return _staging_dir(ctx)


def test_commit_rejects_when_staging_index_loses_record(ctx):
    c = ctx["client"]
    current_before = ctx["config"].CURRENT_LINK.resolve()
    staging = _prepare_wal(ctx)

    # 从待上线索引里删掉准备时确认过的 libwal:1.0（blob 留着）
    db = staging / "registry.db"
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM artifacts WHERE name='libwal' AND tag='1.0'")
    conn.commit()
    conn.close()

    r = c.post("/admin/recovery/commit")
    assert r.status_code == 400
    assert "index drift" in r.json()["detail"]
    # 没有换链，现库继续供包
    assert ctx["config"].CURRENT_LINK.resolve() == current_before
    assert c.get("/v1/artifacts/libalpha/tags/1.0").status_code == 200
    assert c.get("/v1/artifacts/libwal/tags/1.0").status_code == 404
    # 状态仍停在 preparing，可 abort 后重来
    assert c.get("/admin/recovery").json()["phase"] == "preparing"
    assert c.post("/admin/recovery/abort").status_code == 200


def test_commit_rejects_when_staging_index_has_unknown_record(ctx):
    c = ctx["client"]
    current_before = ctx["config"].CURRENT_LINK.resolve()
    staging = _prepare_wal(ctx)

    # 改掉一条已确认记录的标签（blob 仍匹配），制造 manifest 对账漂移
    db = staging / "registry.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE artifacts SET tag='9.9' WHERE name='libwal' AND tag='1.0'"
    )
    conn.commit()
    conn.close()

    r = c.post("/admin/recovery/commit")
    assert r.status_code == 400
    assert "index drift" in r.json()["detail"]
    assert ctx["config"].CURRENT_LINK.resolve() == current_before
    c.post("/admin/recovery/abort")


def test_commit_rejects_when_blob_does_not_match_index(ctx):
    c = ctx["client"]
    current_before = ctx["config"].CURRENT_LINK.resolve()
    staging = _prepare_wal(ctx)

    # 篡改暂存 blob：索引与包文件对不上
    wal_digest = _digest(WAL_PAYLOAD)
    blob = staging / "blobs" / wal_digest
    blob.write_bytes(blob.read_bytes() + b"TAMPERED")

    r = c.post("/admin/recovery/commit")
    assert r.status_code == 400
    assert "digest mismatch" in r.json()["detail"]
    assert ctx["config"].CURRENT_LINK.resolve() == current_before
    assert c.get("/v1/artifacts/libalpha/tags/1.0").status_code == 200
    c.post("/admin/recovery/abort")


def test_commit_rejects_when_blob_missing(ctx):
    c = ctx["client"]
    current_before = ctx["config"].CURRENT_LINK.resolve()
    staging = _prepare_wal(ctx)

    wal_digest = _digest(WAL_PAYLOAD)
    (staging / "blobs" / wal_digest).unlink()

    r = c.post("/admin/recovery/commit")
    assert r.status_code == 400
    assert "missing blob" in r.json()["detail"]
    assert ctx["config"].CURRENT_LINK.resolve() == current_before
    c.post("/admin/recovery/abort")


def test_commit_rejects_when_manifest_missing(ctx):
    c = ctx["client"]
    current_before = ctx["config"].CURRENT_LINK.resolve()
    staging = _prepare_wal(ctx)
    (staging / "recovery-manifest.json").unlink()

    r = c.post("/admin/recovery/commit")
    assert r.status_code == 400
    assert "manifest" in r.json()["detail"]
    assert ctx["config"].CURRENT_LINK.resolve() == current_before
    c.post("/admin/recovery/abort")


def test_abort_after_wal_prepare_leaves_backup_and_live_untouched(ctx):
    c = ctx["client"]
    snap = _snapshot_dir(ctx)
    backup_before = _tree_digest(snap)
    live_before = c.get("/v1/artifacts").json()["artifacts"]

    assert c.post("/admin/recovery/prepare",
                  json={"snapshot": WAL_SNAPSHOT}).status_code == 200
    assert c.post("/admin/recovery/abort").status_code == 200

    assert c.get("/v1/artifacts").json()["artifacts"] == live_before
    assert _tree_digest(snap) == backup_before
    assert not any(ctx["config"].STAGING_DIR.iterdir())
