"""存储与 SQLite 基础工具。"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from pathlib import Path

from .config import BLOBS_DIR_NAME, DIGEST_LEN, REGISTRY_DB_NAME

_DIGEST_RE = re.compile(r"^[0-9a-f]{%d}$" % DIGEST_LEN)


def is_digest(value: str) -> bool:
    return bool(_DIGEST_RE.fullmatch(value or ""))


def assert_digest(value: str) -> None:
    if not is_digest(value):
        raise ValueError(f"invalid sha256 digest: {value!r}")


def connect(db_path: Path) -> sqlite3.Connection:
    """以 URI 方式打开已有库；文件不存在时直接报错而不是悄悄建库。"""
    uri = "file:%s?mode=rw" % db_path
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def connect_immutable(db_path: Path) -> sqlite3.Connection:
    """以 immutable 方式只读打开冷备主库。

    冷备快照的主文件按约定是只读介质：SQLite 不做任何锁/恢复尝试，
    绝不写入主库、-wal、-shm 或备份目录中的任何文件。
    仅用于结构级探测（表是否可读）；WAL 里的已提交内容在暂存副本里恢复。
    """
    uri = "file:%s?immutable=1" % db_path
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def make_tree_writable(root: Path) -> None:
    """把 copytree 保留下来的只读权限整体放开（只作用于暂存副本）。"""
    for entry in root.rglob("*"):
        try:
            os.chmod(entry, 0o644 if entry.is_file() else 0o755)
        except OSError:
            pass
    os.chmod(root, 0o755)


def checkpoint_wal(db_path: Path) -> None:
    """把 WAL 中已提交的页合并进主库并截断 WAL。

    打开的是可写暂存副本：SQLite 自行完成崩溃恢复，撕裂帧/未提交帧被丢弃，
    只有带提交标记的完整帧会被采纳。TRUNCATE 成功后 -wal 长度归零，
    再由调用方删除 -wal/-shm 边车，得到干净的自包含单库。
    """
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.row_factory = sqlite3.Row
        busy, _log_frames, _checkpointed = conn.execute(
            "PRAGMA wal_checkpoint(TRUNCATE)"
        ).fetchone()
        if busy:
            raise sqlite3.Error("wal_checkpoint(TRUNCATE) reported busy readers")
        conn.commit()
    finally:
        conn.close()
    # 关闭最后一个连接后，正常情况下 -wal/-shm 已被回收；显式清理保证单库
    for sidecar in (db_path.with_name(db_path.name + "-wal"),
                    db_path.with_name(db_path.name + "-shm")):
        sidecar.unlink(missing_ok=True)


def init_registry_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS artifacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                tag TEXT NOT NULL,
                sha256 TEXT NOT NULL UNIQUE,
                size INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS idx_artifacts_name_tag
                ON artifacts(name, tag);
            """
        )
        conn.commit()
    finally:
        conn.close()


def blob_path(release_dir: Path, digest: str) -> Path:
    return release_dir / BLOBS_DIR_NAME / digest


def write_blob(release_dir: Path, digest: str, data: bytes) -> Path:
    path = blob_path(release_dir, digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(digest + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def registry_db_of(release_dir: Path) -> Path:
    return release_dir / REGISTRY_DB_NAME


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
