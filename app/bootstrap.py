"""首启初始化（幂等）：现库、下架库、预置冷备快照（含坏快照）。"""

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
from .storage import init_registry_db, registry_db_of, sha256_bytes, write_blob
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

    # 4) 预置好快照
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

    INIT_SENTINEL.write_text("initialized\n")
    return {
        "initialized": True,
        "live_release": str(live),
        "snapshots": [p.name for p in sorted(SNAPSHOTS_DIR.iterdir()) if p.is_dir()],
    }
