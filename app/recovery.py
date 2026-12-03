"""冷备快照恢复：两阶段状态机（prepare / commit / abort）。

状态保存在独立的 control.db，与现库、下架库分离。
现库以 releases/r-NNNN 整目录（registry.db + blobs/）为版本单位，
current 是指向当前版本的符号链接，提交时用 os.replace 原子换链，
请求侧永远只能看到“旧版”或“新版”，不会看到半截状态。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from .config import (
    CONTROL_DB,
    CURRENT_LINK,
    RELEASES_DIR,
    SNAPSHOTS_DIR,
    STAGING_DIR,
)
from .storage import (
    blob_path,
    connect,
    is_digest,
    registry_db_of,
    sha256_bytes,
)


class SnapshotError(ValueError):
    """坏快照：结构或校验不通过。"""


class RecoveryConflict(RuntimeError):
    """恢复状态机不允许当前操作（如重复提交、空闲时 abort）。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _init_control_db() -> None:
    CONTROL_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(CONTROL_DB)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS recovery_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                phase TEXT NOT NULL,
                snapshot_name TEXT,
                staging_path TEXT,
                message TEXT,
                updated_at TEXT NOT NULL
            );
            INSERT OR IGNORE INTO recovery_state(id, phase, updated_at)
                VALUES (1, 'idle', '');
            CREATE TABLE IF NOT EXISTS recovery_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                event TEXT NOT NULL,
                snapshot TEXT,
                detail TEXT
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def _control():
    conn = sqlite3.connect(CONTROL_DB)
    conn.row_factory = sqlite3.Row
    return conn


def get_state() -> dict:
    conn = _control()
    try:
        row = conn.execute(
            "SELECT phase, snapshot_name, staging_path, message, updated_at"
            " FROM recovery_state WHERE id=1"
        ).fetchone()
        return dict(row)
    finally:
        conn.close()


def list_events(limit: int = 20) -> list[dict]:
    conn = _control()
    try:
        rows = conn.execute(
            "SELECT ts, event, snapshot, detail FROM recovery_events"
            " ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _log(event: str, snapshot: str | None, detail: str) -> None:
    conn = _control()
    try:
        conn.execute(
            "INSERT INTO recovery_events(ts, event, snapshot, detail) VALUES(?,?,?,?)",
            (_now(), event, snapshot, detail),
        )
        conn.commit()
    finally:
        conn.close()


def _set_state(phase, snapshot_name=None, staging_path=None, message="") -> None:
    conn = _control()
    try:
        conn.execute(
            "UPDATE recovery_state SET phase=?, snapshot_name=?, staging_path=?,"
            " message=?, updated_at=? WHERE id=1",
            (phase, snapshot_name, staging_path, message, _now()),
        )
        conn.commit()
    finally:
        conn.close()


def validate_snapshot(snapshot_dir: Path) -> dict:
    """完整校验快照：库可打开、索引自洽、每个 blob 存在且摘要匹配。"""
    snapshot_dir = Path(snapshot_dir)
    if not snapshot_dir.is_dir():
        raise SnapshotError(f"snapshot directory not found: {snapshot_dir.name}")
    db_file = registry_db_of(snapshot_dir)
    if not db_file.is_file():
        raise SnapshotError("missing registry.db")
    try:
        conn = connect(db_file)
    except sqlite3.Error as exc:
        raise SnapshotError(f"registry.db unreadable: {exc}") from exc
    try:
        rows = conn.execute(
            "SELECT name, tag, sha256, size FROM artifacts ORDER BY id"
        ).fetchall()
    except sqlite3.Error as exc:
        raise SnapshotError(f"artifacts table invalid: {exc}") from exc
    finally:
        conn.close()

    if not rows:
        raise SnapshotError("snapshot contains no artifacts")

    seen: set[str] = set()
    total_bytes = 0
    for row in rows:
        name, tag, digest, size = row["name"], row["tag"], row["sha256"], row["size"]
        if not name or not tag:
            raise SnapshotError(f"artifact with empty name/tag: {digest}")
        if not is_digest(digest):
            raise SnapshotError(f"artifact with bad digest: {digest}")
        if digest in seen:
            raise SnapshotError(f"duplicate digest in index: {digest}")
        seen.add(digest)
        blob = blob_path(snapshot_dir, digest)
        if not blob.is_file():
            raise SnapshotError(f"missing blob for {name}:{tag} ({digest[:12]})")
        data = blob.read_bytes()
        actual = sha256_bytes(data)
        if actual != digest:
            raise SnapshotError(
                f"blob digest mismatch for {name}:{tag}: index={digest[:12]}"
                f" actual={actual[:12]}"
            )
        if size != len(data):
            raise SnapshotError(f"size mismatch for {name}:{tag}")
        total_bytes += len(data)
    return {
        "artifacts": len(rows),
        "bytes": total_bytes,
        "names": sorted({r["name"] for r in rows}),
    }


def list_snapshots() -> list[dict]:
    result = []
    if not SNAPSHOTS_DIR.is_dir():
        return result
    for entry in sorted(SNAPSHOTS_DIR.iterdir()):
        if not entry.is_dir() or not registry_db_of(entry).is_file():
            continue
        item = {"name": entry.name, "valid": None, "detail": None}
        try:
            item["detail"] = validate_snapshot(entry)
            item["valid"] = True
        except SnapshotError as exc:
            item["valid"] = False
            item["detail"] = str(exc)
        result.append(item)
    return result


def current_release_dir() -> Path:
    if not CURRENT_LINK.is_symlink() and not CURRENT_LINK.exists():
        raise RuntimeError("current registry link missing")
    return CURRENT_LINK.resolve()


class RecoveryManager:
    def __init__(self):
        self.lock = threading.RLock()

    def prepare(self, snapshot_name: str) -> dict:
        _init_control_db()
        with self.lock:
            state = get_state()
            if state["phase"] != "idle":
                raise RecoveryConflict(
                    f"another recovery is in progress ({state['snapshot_name']})"
                )
            snapshot_dir = (SNAPSHOTS_DIR / snapshot_name).resolve()
            if SNAPSHOTS_DIR not in snapshot_dir.parents:
                raise SnapshotError("snapshot path escapes snapshots dir")
            _log("prepare-started", snapshot_name, "validating snapshot")
            try:
                summary = validate_snapshot(snapshot_dir)
            except SnapshotError as exc:
                _log("prepare-failed", snapshot_name, str(exc))
                raise
            staging = STAGING_DIR / f"prepare-{datetime.now():%Y%m%d%H%M%S%f}"
            try:
                STAGING_DIR.mkdir(parents=True, exist_ok=True)
                shutil.copytree(snapshot_dir, staging)
                # 复制后再校验一次，确认暂存副本与快照一致
                validate_snapshot(staging)
            except (OSError, SnapshotError) as exc:
                shutil.rmtree(staging, ignore_errors=True)
                _log("prepare-failed", snapshot_name, str(exc))
                raise SnapshotError(f"staging failed: {exc}") from exc
            _set_state("preparing", snapshot_name, str(staging),
                       f"validated {summary['artifacts']} artifacts, awaiting commit")
            _log("prepared", snapshot_name, str(summary))
            return {
                "phase": "preparing",
                "snapshot": snapshot_name,
                "staging": str(staging),
                "summary": summary,
                "message": "snapshot staged; serving continues on current registry",
            }

    def commit(self, takedown_check) -> dict:
        """takedown_check: 零参数可调用对象，读不到下架库时抛异常。"""
        with self.lock:
            state = get_state()
            if state["phase"] != "preparing":
                raise RecoveryConflict("no recovery in prepare phase")
            staging = Path(state["staging_path"])
            snapshot_name = state["snapshot_name"]
            # 提交前再次确认：暂存完好、下架库可读（fail-closed）
            summary = validate_snapshot(staging)
            takedown_check()

            RELEASES_DIR.mkdir(parents=True, exist_ok=True)
            existing = [
                int(p.name.split("-")[1])
                for p in RELEASES_DIR.glob("r-*")
                if p.name.split("-")[-1].isdigit()
            ]
            release_name = "r-%04d" % (max(existing, default=0) + 1)
            release_dir = RELEASES_DIR / release_name
            shutil.move(str(staging), str(release_dir))
            # 清掉复制带来的 WAL 边车，保证新现库是干净的单库
            for sidecar in ("registry.db-wal", "registry.db-shm"):
                f = registry_db_of(release_dir).parent / sidecar
                f.unlink(missing_ok=True)

            tmp_link = CURRENT_LINK.with_name("current.tmp")
            if tmp_link.is_symlink() or tmp_link.exists():
                tmp_link.unlink()
            os.symlink(release_dir, tmp_link)
            os.replace(tmp_link, CURRENT_LINK)  # 原子换链

            _set_state("idle", None, None,
                       f"committed {snapshot_name} as {release_name}")
            _log("committed", snapshot_name, f"release={release_name} {summary}")
            return {
                "phase": "idle",
                "committed_snapshot": snapshot_name,
                "release": release_name,
                "summary": summary,
            }

    def abort(self) -> dict:
        with self.lock:
            state = get_state()
            if state["phase"] != "preparing":
                raise RecoveryConflict("no recovery in prepare phase")
            staging = Path(state["staging_path"])
            shutil.rmtree(staging, ignore_errors=True)
            _set_state("idle", None, None,
                       f"aborted prepare of {state['snapshot_name']}")
            _log("aborted", state["snapshot_name"], "staging discarded")
            return {"phase": "idle", "aborted": state["snapshot_name"]}
