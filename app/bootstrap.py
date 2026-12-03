"""首启初始化（幂等）：现库、下架库、预置冷备快照（含坏快照与 WAL 快照）。"""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

from .config import (
    BLOBS_DIR_NAME,
    CURRENT_LINK,
    DATA_DIR,
    INIT_SENTINEL,
    REGISTRY_DB_NAME,
    RELEASES_DIR,
    SNAPSHOTS_DIR,
    STAGING_DIR,
    TAKEDOWN_DB,
)
from .recovery import SnapshotError, validate_snapshot
from .storage import (
    init_registry_db,
    registry_db_of,
    sha256_bytes,
    write_blob,
)
from .takedowns import TakedownStore

# 现库初始制品
LIVE_ARTIFACTS = [
    ("libalpha", "1.0", b"libalpha-1.0 payload\n"),
    ("libalpha", "1.1", b"libalpha-1.1 payload\n"),
    ("libbeta", "2.0", b"libbeta-2.0 payload\n"),
]

# 冷备快照：与现库共享两个旧制品，外加一个只存在于快照里的制品
SNAPSHOT_ARTIFACTS = [
    ("libalpha", "1.0", b"libalpha-1.0 payload\n"),
    ("libbeta", "2.0", b"libbeta-2.0 payload\n"),
    ("libgamma", "0.9", b"libgamma-0.9 cold-backup payload\n"),
]

# WAL 冷备快照（只读主库 + 带已提交/撕裂帧的 WAL）中的制品
# libwal:1.0 已提交、仅存在于 WAL；libwal:0.1 的提交帧被撕裂，恢复后不得上线
WAL_SNAPSHOT_BASE = [
    ("libalpha", "1.0", b"libalpha-1.0 payload\n"),
]
WAL_COMMITTED_ARTIFACT = (
    "libwal", "1.0", b"libwal-1.0 wal-only committed payload\n"
)
WAL_TORN_ARTIFACT = (
    "libwal", "0.1", b"libwal-0.1 never-committed payload\n"
)


def _populate_release(release_dir: Path, artifacts: list[tuple]) -> None:
    release_dir.mkdir(parents=True, exist_ok=True)
    (release_dir / BLOBS_DIR_NAME).mkdir(parents=True, exist_ok=True)
    init_registry_db(registry_db_of(release_dir))
    conn = sqlite3.connect(registry_db_of(release_dir))
    try:
        for name, tag, data in artifacts:
            digest = sha256_bytes(data)
            write_blob(release_dir, digest, data)
            conn.execute(
                "INSERT INTO artifacts(name, tag, sha256, size) VALUES(?,?,?,?)",
                (name, tag, digest, len(data)),
            )
        conn.commit()
    finally:
        conn.close()
    # 关掉 WAL 边车，保证快照/版本目录是自包含的单库
    wal = registry_db_of(release_dir).with_name(REGISTRY_DB_NAME + "-wal")
    shm = registry_db_of(release_dir).with_name(REGISTRY_DB_NAME + "-shm")
    wal.unlink(missing_ok=True)
    shm.unlink(missing_ok=True)


def _make_readonly(path: Path) -> None:
    """把冷备目录整体置为只读，模拟只读冷备介质。"""
    for entry in path.rglob("*"):
        os.chmod(entry, 0o444 if entry.is_file() else 0o555)
    os.chmod(path, 0o555)


def _build_wal_snapshot(snap_dir: Path) -> None:
    """构造只读 WAL 冷备：主库只读，已提交记录留在 WAL，尾部带撕裂帧。

    步骤：
    1. 建库（WAL 模式）写入基础制品并 TRUNCATE checkpoint，使主库含基础行；
    2. 插入 libwal:1.0 并提交（帧进入 WAL，不 checkpoint）；
    3. 插入 libwal:0.1 并提交生成完整帧，随后在*副本*上截断成半帧，
       模拟崩溃时只写了一半的未提交事务；
    4. 源连接保持打开时复制（最后一个连接关闭会 checkpoint 并清空 WAL）；
    5. 整个快照目录置只读。
    """
    build_dir = snap_dir.parent / (snap_dir.name + ".build")
    shutil.rmtree(build_dir, ignore_errors=True)
    build_dir.mkdir(parents=True)
    (build_dir / BLOBS_DIR_NAME).mkdir(parents=True)
    db_file = registry_db_of(build_dir)
    init_registry_db(db_file)

    def put_blob(data: bytes) -> str:
        digest = sha256_bytes(data)
        write_blob(build_dir, digest, data)
        return digest

    conn = sqlite3.connect(db_file)
    try:
        for name, tag, data in WAL_SNAPSHOT_BASE:
            digest = put_blob(data)
            conn.execute(
                "INSERT INTO artifacts(name, tag, sha256, size) VALUES(?,?,?,?)",
                (name, tag, digest, len(data)),
            )
        conn.commit()
        # 基础行进主库，WAL 清空，之后的新事务才会只落在 WAL
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        name, tag, data = WAL_COMMITTED_ARTIFACT
        digest = put_blob(data)
        conn.execute(
            "INSERT INTO artifacts(name, tag, sha256, size) VALUES(?,?,?,?)",
            (name, tag, digest, len(data)),
        )
        conn.commit()
        wal_file = db_file.with_name(REGISTRY_DB_NAME + "-wal")
        committed_wal_size = wal_file.stat().st_size

        name, tag, data = WAL_TORN_ARTIFACT
        torn_digest = put_blob(data)  # blob 可在，但索引记录永远不会上线
        conn.execute(
            "INSERT INTO artifacts(name, tag, sha256, size) VALUES(?,?,?,?)",
            (name, tag, torn_digest, len(data)),
        )
        conn.commit()
        full_wal_size = wal_file.stat().st_size

        # 连接仍打开：此刻复制，WAL 帧完整保留
        shutil.copytree(build_dir, snap_dir)
    finally:
        conn.close()
    shutil.rmtree(build_dir, ignore_errors=True)

    # 在副本上把最后一个事务截断成“帧头 + 半页”的撕裂帧
    wal_copy = registry_db_of(snap_dir).with_name(REGISTRY_DB_NAME + "-wal")
    torn_size = committed_wal_size + 24 + 500
    assert torn_size < full_wal_size, "torn frame must stay inside the last frame"
    wal_copy.write_bytes(wal_copy.read_bytes()[:torn_size])

    _make_readonly(snap_dir)


def bootstrap(force: bool = False) -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if INIT_SENTINEL.exists() and not force:
        return {"initialized": False, "reason": "already initialized"}

    RELEASES_DIR.mkdir(parents=True, exist_ok=True)
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)

    # 1) 当前现库 r-0001 + current 符号链接
    live = RELEASES_DIR / "r-0001"
    if not live.exists():
        _populate_release(live, LIVE_ARTIFACTS)
    if CURRENT_LINK.is_symlink() or CURRENT_LINK.exists():
        CURRENT_LINK.unlink()
    os.symlink(live, CURRENT_LINK)

    # 2) 独立下架库（空表，永不随恢复回滚）
    if not TAKEDOWN_DB.exists():
        TakedownStore(TAKEDOWN_DB).initialize()

    # 3) 恢复状态机库
    from .recovery import _init_control_db

    _init_control_db()

    # 4) 预置好快照（无 WAL 旧快照形态，单库自包含）
    good = SNAPSHOTS_DIR / "snap-2026-11-good"
    if not good.exists():
        _populate_release(good, SNAPSHOT_ARTIFACTS)
        validate_snapshot(good)  # 自检：好快照必须通过

    # 5) 预置坏快照：复制好快照后篡改一个 blob，使摘要与索引不符
    bad = SNAPSHOTS_DIR / "snap-2026-11-bad"
    if not bad.exists():
        shutil.copytree(good, bad)
        first_blob = next((bad / BLOBS_DIR_NAME).iterdir())
        first_blob.write_bytes(first_blob.read_bytes() + b"TAMPERED")
        try:
            validate_snapshot(bad)
            raise RuntimeError("bad snapshot unexpectedly passed validation")
        except SnapshotError:
            pass

    # 6) 预置只读 WAL 冷备：已提交记录在 WAL，尾部带未提交撕裂帧
    wal_snap = SNAPSHOTS_DIR / "snap-2026-12-wal"
    if not wal_snap.exists():
        _build_wal_snapshot(wal_snap)
        # 只读原件必须通过 immutable 结构预检
        validate_snapshot(wal_snap, immutable=True)

    INIT_SENTINEL.write_text("initialized\n")
    return {
        "initialized": True,
        "live_release": str(live),
        "snapshots": [p.name for p in sorted(SNAPSHOTS_DIR.iterdir()) if p.is_dir()],
    }
