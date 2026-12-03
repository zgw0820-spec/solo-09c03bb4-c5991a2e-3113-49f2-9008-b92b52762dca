"""下架记录存储（独立 SQLite，不随冷备回滚）。

fail-closed 原则：任何一次读写失败都抛出 TakedownUnavailable，
由接口层转成 503 暂停供包。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .storage import assert_digest, connect


class TakedownUnavailable(RuntimeError):
    """下架库读不到/损坏：必须暂停供包。"""


class TakedownStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path

    def initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS takedowns (
                    sha256 TEXT PRIMARY KEY,
                    reason TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.commit()
        finally:
            conn.close()

    def _conn(self):
        try:
            return connect(self.db_path)
        except sqlite3.Error as exc:
            raise TakedownUnavailable(f"takedown db unreadable: {exc}") from exc

    def check_readable(self) -> None:
        """供包前健康检查，失败即抛 TakedownUnavailable。"""
        try:
            conn = self._conn()
            try:
                conn.execute("SELECT 1 FROM takedowns LIMIT 1").fetchone()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise TakedownUnavailable(f"takedown db unreadable: {exc}") from exc

    def is_taken_down(self, digest: str) -> bool:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT 1 FROM takedowns WHERE sha256=?", (digest,)
            ).fetchone()
            return row is not None
        except sqlite3.Error as exc:
            raise TakedownUnavailable(str(exc)) from exc
        finally:
            conn.close()

    def active_digests(self) -> set[str]:
        conn = self._conn()
        try:
            rows = conn.execute("SELECT sha256 FROM takedowns").fetchall()
            return {r["sha256"] for r in rows}
        except sqlite3.Error as exc:
            raise TakedownUnavailable(str(exc)) from exc
        finally:
            conn.close()

    def list_all(self) -> list[dict]:
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT sha256, reason, created_at FROM takedowns ORDER BY created_at, sha256"
            ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.Error as exc:
            raise TakedownUnavailable(str(exc)) from exc
        finally:
            conn.close()

    def add(self, digest: str, reason: str | None) -> dict:
        assert_digest(digest)
        now = datetime.now(timezone.utc).isoformat()
        conn = self._conn()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO takedowns(sha256, reason, created_at) VALUES(?,?,?)",
                (digest, reason, now),
            )
            conn.commit()
            row = conn.execute(
                "SELECT sha256, reason, created_at FROM takedowns WHERE sha256=?",
                (digest,),
            ).fetchone()
            return dict(row)
        except sqlite3.Error as exc:
            raise TakedownUnavailable(str(exc)) from exc
        finally:
            conn.close()
