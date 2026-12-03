"""冷备快照恢复：两阶段状态机（prepare / commit / abort）。

状态保存在独立的 control.db，与现库、下架库分离。
现库以 releases/r-NNNN 整目录（registry.db + blobs/）为版本单位，
current 是指向当前版本的符号链接，提交时用 os.replace 原子换链，
请求侧永远只能看到“旧版”或“新版”，不会看到半截状态。

WAL 冷备语义（本模块的关键修复）
---------------------------------
冷备快照通常来自只读介质：主库文件只读，最近已提交的事务还留在
registry.db-wal 里，甚至可能带着崩溃留下的撕裂（未提交）帧。

- **prepare 绝不以读写方式打开备份原件**：只读探测只用于快速判断结构，
  全量校验发生在复制出来的*可写暂存副本*上，备份目录字节级不变。
- 暂存副本先放开写权限，再用普通连接打开：SQLite 自行完成 WAL 崩溃恢复，
  撕裂帧/未提交帧被丢弃，只有带提交标记的帧被采纳；随后
  ``wal_checkpoint(TRUNCATE)`` 把已提交页合并进主库并删除边车，得到单库。
- 合并后重跑全量校验，并把“准备时确认的记录清单”固化为 manifest.json。
- **commit 必须再次对账**：待上线索引若丢失准备时确认的记录（或冒出新记录、
  blob 与索引对不上），一律报错拒绝切换，现库继续供包。
- 没有 -wal 边车的旧快照走同一条路径，checkpoint 是空操作，仍可恢复。
"""

from __future__ import annotations

import json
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
    checkpoint_wal,
    connect,
    connect_immutable,
    is_digest,
    make_tree_writable,
    registry_db_of,
    sha256_bytes,
)

MANIFEST_NAME = "recovery-manifest.json"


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


def _open_registry(db_file: Path, immutable: bool):
    """打开注册表库。immutable=True 只用于只读冷备的结构探测，绝不写盘。"""
    if immutable:
        return connect_immutable(db_file)
    return connect(db_file)


def validate_snapshot(snapshot_dir: Path, *, immutable: bool = False) -> dict:
    """完整校验：库可打开、索引自洽、每个 blob 存在且摘要/大小匹配。

    immutable=True 时以只读方式打开（用于备份原件的结构预检，不产生任何
    写入）；暂存副本用默认的可写连接校验，此时 WAL 已完成合并。
    返回包含 manifest（准备时确认的记录清单）的摘要。
    """
    snapshot_dir = Path(snapshot_dir)
    if not snapshot_dir.is_dir():
        raise SnapshotError(f"snapshot directory not found: {snapshot_dir.name}")
    db_file = registry_db_of(snapshot_dir)
    if not db_file.is_file():
        raise SnapshotError("missing registry.db")
    try:
        conn = _open_registry(db_file, immutable)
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

    manifest: list[dict] = []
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
        manifest.append(
            {"name": name, "tag": tag, "sha256": digest, "size": size}
        )
    return {
        "artifacts": len(rows),
        "bytes": total_bytes,
        "names": sorted({r["name"] for r in rows}),
        "manifest": manifest,
    }


def _write_manifest(staging: Path, summary: dict) -> None:
    payload = {
        "generated_at": _now(),
        "artifacts": summary["artifacts"],
        "bytes": summary["bytes"],
        "records": summary["manifest"],
    }
    (staging / MANIFEST_NAME).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )


def _read_manifest(staging: Path) -> list[dict]:
    manifest_file = staging / MANIFEST_NAME
    if not manifest_file.is_file():
        raise SnapshotError(
            "prepared manifest missing; staging cannot be trusted, re-run prepare"
        )
    try:
        payload = json.loads(manifest_file.read_text())
        records = payload["records"]
    except (OSError, ValueError, KeyError) as exc:
        raise SnapshotError(f"prepared manifest unreadable: {exc}") from exc
    return records


def _index_identity(summary: dict) -> set[tuple]:
    return {
        (r["name"], r["tag"], r["sha256"], r["size"]) for r in summary["manifest"]
    }


def list_snapshots() -> list[dict]:
    result = []
    if not SNAPSHOTS_DIR.is_dir():
        return result
    for entry in sorted(SNAPSHOTS_DIR.iterdir()):
        if not entry.is_dir() or not registry_db_of(entry).is_file():
            continue
        item = {"name": entry.name, "valid": None, "detail": None, "has_wal": False}
        try:
            item["has_wal"] = (
                registry_db_of(entry).with_name(
                    registry_db_of(entry).name + "-wal"
                ).is_file()
            )
            # 列表接口只做只读探测，绝不在备份目录写 -shm/-wal
            probe = validate_snapshot(entry, immutable=True)
            item["detail"] = {k: v for k, v in probe.items() if k != "manifest"}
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


def _materialize_staging(snapshot_dir: Path, staging: Path) -> None:
    """复制快照到可写暂存并完成 WAL 合并。备份原件全程只读、不被触碰。"""
    shutil.copytree(snapshot_dir, staging)
    make_tree_writable(staging)
    db_file = registry_db_of(staging)
    # 有 WAL 边车才需要合并；不带 WAL 的旧快照在此自然走通
    if db_file.with_name(db_file.name + "-wal").is_file():
        try:
            checkpoint_wal(db_file)
        except sqlite3.Error as exc:
            raise SnapshotError(f"wal recovery failed: {exc}") from exc
    else:
        # 防御性清理：理论上不存在的边车
        for suffix in ("-wal", "-shm"):
            db_file.with_name(db_file.name + suffix).unlink(missing_ok=True)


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

            # 1) 只读结构预检：绝不写备份目录（无 -shm 可建时也不会失败）
            try:
                validate_snapshot(snapshot_dir, immutable=True)
            except SnapshotError as exc:
                _log("prepare-failed", snapshot_name, str(exc))
                raise

            staging = STAGING_DIR / f"prepare-{datetime.now():%Y%m%d%H%M%S%f}"
            try:
                STAGING_DIR.mkdir(parents=True, exist_ok=True)
                # 2) 复制到可写暂存并合并 WAL（撕裂帧/未提交帧在此被丢弃）
                _materialize_staging(snapshot_dir, staging)
                # 3) 对合并后的单库做全量校验，得到“准备时确认的记录”
                summary = validate_snapshot(staging)
            except (OSError, SnapshotError, sqlite3.Error) as exc:
                shutil.rmtree(staging, ignore_errors=True)
                _log("prepare-failed", snapshot_name, str(exc))
                raise SnapshotError(f"staging failed: {exc}") from exc

            # 4) 固化 manifest，供 commit 对账
            _write_manifest(staging, summary)
            public_summary = {k: v for k, v in summary.items() if k != "manifest"}
            _set_state("preparing", snapshot_name, str(staging),
                       f"validated {summary['artifacts']} artifacts, awaiting commit")
            _log("prepared", snapshot_name, json.dumps(public_summary, sort_keys=True))
            return {
                "phase": "preparing",
                "snapshot": snapshot_name,
                "staging": str(staging),
                "summary": public_summary,
                "wal_recovered": (
                    registry_db_of(snapshot_dir)
                    .with_name(registry_db_of(snapshot_dir).name + "-wal")
                    .is_file()
                ),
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
            if not staging.is_dir():
                raise SnapshotError(
                    "staging directory missing; re-run prepare (live registry untouched)"
                )

            # 1) 提交前再次全量校验暂存副本（blob 与索引对不上会在这里炸）
            try:
                summary = validate_snapshot(staging)
            except SnapshotError as exc:
                _log("commit-rejected", snapshot_name, f"revalidation failed: {exc}")
                raise

            # 2) 与准备时确认的记录对账：丢记录/多记录都拒绝切换
            prepared = _read_manifest(staging)
            prepared_ids = {
                (r["name"], r["tag"], r["sha256"], r["size"]) for r in prepared
            }
            current_ids = _index_identity(summary)
            missing = sorted(prepared_ids - current_ids)
            extra = sorted(current_ids - prepared_ids)
            if missing or extra:
                detail = f"index drift vs prepared manifest: missing={missing} extra={extra}"
                _log("commit-rejected", snapshot_name, detail)
                raise SnapshotError(detail)

            # 3) 确认下架库可读（fail-closed）
            takedown_check()

            # 4) 边车防御性清理后提升为新版本
            RELEASES_DIR.mkdir(parents=True, exist_ok=True)
            existing = [
                int(p.name.split("-")[1])
                for p in RELEASES_DIR.glob("r-*")
                if p.name.split("-")[-1].isdigit()
            ]
            release_name = "r-%04d" % (max(existing, default=0) + 1)
            release_dir = RELEASES_DIR / release_name
            try:
                shutil.move(str(staging), str(release_dir))
            except OSError as exc:
                # move 失败：尝试把目录挪回 staging，保持状态机可 abort/重试
                if release_dir.exists() and not staging.exists():
                    shutil.move(str(release_dir), str(staging))
                _log("commit-rejected", snapshot_name, f"promote failed: {exc}")
                raise SnapshotError(f"promote failed: {exc}") from exc

            # 新现库必须是干净单库（正常情况下 materialize 阶段已无边车）
            db_file = registry_db_of(release_dir)
            for suffix in ("-wal", "-shm"):
                db_file.with_name(db_file.name + suffix).unlink(missing_ok=True)

            tmp_link = CURRENT_LINK.with_name("current.tmp")
            if tmp_link.is_symlink() or tmp_link.exists():
                tmp_link.unlink()
            os.symlink(release_dir, tmp_link)
            os.replace(tmp_link, CURRENT_LINK)  # 原子换链

            _set_state("idle", None, None,
                       f"committed {snapshot_name} as {release_name}")
            _log("committed", snapshot_name,
                 f"release={release_name} "
                 f"artifacts={summary['artifacts']} bytes={summary['bytes']}")
            return {
                "phase": "idle",
                "committed_snapshot": snapshot_name,
                "release": release_name,
                "summary": {k: v for k, v in summary.items() if k != "manifest"},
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
