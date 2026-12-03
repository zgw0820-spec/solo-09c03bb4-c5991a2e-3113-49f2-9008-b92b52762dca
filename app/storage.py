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
