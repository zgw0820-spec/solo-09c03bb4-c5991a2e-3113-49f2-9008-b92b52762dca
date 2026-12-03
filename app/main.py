"""FastAPI 接口层。

供包接口（索引/列表/下载）先做下架库健康检查：下架库读不到一律 503 暂停供包。
"""

from __future__ import annotations

import sqlite3

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import recovery
from .storage import (
    assert_digest,
    blob_path,
    connect,
    is_digest,
    registry_db_of,
    sha256_bytes,
    write_blob,
)
from .takedowns import TakedownStore, TakedownUnavailable


class TakedownRequest(BaseModel):
    sha256: str = Field(..., description="要下架制品的 SHA-256（64 位十六进制）")
    reason: str | None = None


class PrepareRequest(BaseModel):
    snapshot: str = Field(..., description="snapshots/ 下的快照目录名")


def create_app(takedown_store: TakedownStore, manager: recovery.RecoveryManager) -> FastAPI:
    app = FastAPI(
        title="artifact-registry",
        version="1.0.0",
        description="冷备恢复 + 紧急下架的制品仓（下架记录独立持久化）",
    )

    def require_supply_ready() -> None:
        """供包前置检查：下架库读不到就暂停供包（503）。"""
        try:
            takedown_store.check_readable()
        except TakedownUnavailable as exc:
            raise HTTPException(status_code=503, detail=f"supply paused: {exc}")

    def registry_conn():
        try:
            db = registry_db_of(recovery.current_release_dir())
            return connect(db)
        except (sqlite3.Error, RuntimeError) as exc:
            raise HTTPException(status_code=503, detail=f"registry unavailable: {exc}")

    # ---------- 健康与状态 ----------

    @app.get("/health")
    def health():
        td_ok = True
        try:
            takedown_store.check_readable()
        except TakedownUnavailable:
            td_ok = False
        state = recovery.get_state()
        return {
            "status": "ok" if td_ok else "paused",
            "takedown_db_readable": td_ok,
            "recovery": state,
        }

    # ---------- 供包：索引 / 列表 / 下载 ----------

    @app.get("/v1/artifacts", dependencies=[Depends(require_supply_ready)])
    def list_artifacts(name: str | None = None):
        blocked = takedown_store.active_digests()
        conn = registry_conn()
        try:
            if name is not None:
                rows = conn.execute(
                    "SELECT name, tag, sha256, size, created_at FROM artifacts"
                    " WHERE name=? ORDER BY tag",
                    (name,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT name, tag, sha256, size, created_at FROM artifacts"
                    " ORDER BY name, tag"
                ).fetchall()
        finally:
            conn.close()
        items = [dict(r) for r in rows if r["sha256"] not in blocked]
        return {"count": len(items), "artifacts": items}

    @app.get("/v1/artifacts/{name}/tags/{tag}",
             dependencies=[Depends(require_supply_ready)])
    def get_index_entry(name: str, tag: str):
        conn = registry_conn()
        try:
            row = conn.execute(
                "SELECT name, tag, sha256, size, created_at FROM artifacts"
                " WHERE name=? AND tag=?",
                (name, tag),
            ).fetchone()
        finally:
            conn.close()
        # 已下架与“不存在”对外表现一致：索引里找不到
        if row is None or takedown_store.is_taken_down(row["sha256"]):
            raise HTTPException(status_code=404, detail="artifact not found")
        return dict(row)

    @app.get("/v1/blobs/{sha256}", dependencies=[Depends(require_supply_ready)])
    def download_blob(sha256: str):
        if not is_digest(sha256):
            raise HTTPException(status_code=400, detail="invalid sha256")
        if takedown_store.is_taken_down(sha256):
            # 已下架的包不能重新被拉取，与不存在同样表现为 404
            raise HTTPException(status_code=404, detail="artifact not found")
        conn = registry_conn()
        try:
            row = conn.execute(
                "SELECT name, tag, size FROM artifacts WHERE sha256=?", (sha256,)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise HTTPException(status_code=404, detail="artifact not found")
        path = blob_path(recovery.current_release_dir(), sha256)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="blob missing on disk")
        data = path.read_bytes()
        if sha256_bytes(data) != sha256:
            raise HTTPException(status_code=500, detail="blob corrupted")
        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={
                "Content-Length": str(len(data)),
                "X-Artifact-Name": row["name"],
                "X-Artifact-Tag": row["tag"],
            },
        )

    # ---------- 上传（演示/测试用） ----------

    @app.post("/v1/artifacts", dependencies=[Depends(require_supply_ready)])
    async def upload_artifact(
        request: Request,
        x_artifact_name: str = Header(..., alias="X-Artifact-Name"),
        x_artifact_tag: str = Header(..., alias="X-Artifact-Tag"),
    ):
        data = await request.body()
        digest = sha256_bytes(data)
        release_dir = recovery.current_release_dir()
        conn = registry_conn()
        try:
            existing = conn.execute(
                "SELECT name, tag, sha256 FROM artifacts WHERE sha256=?", (digest,)
            ).fetchone()
            if existing is not None:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": "artifact already exists",
                        "artifact": dict(existing),
                    },
                )
            write_blob(release_dir, digest, data)
            conn.execute(
                "INSERT INTO artifacts(name, tag, sha256, size) VALUES(?,?,?,?)",
                (x_artifact_name, x_artifact_tag, digest, len(data)),
            )
            conn.commit()
        finally:
            conn.close()
        return Response(
            status_code=201,
            media_type="application/json",
            content=(
                '{"name":"%s","tag":"%s","sha256":"%s","size":%d}'
                % (x_artifact_name, x_artifact_tag, digest, len(data))
            ),
        )

    # ---------- 下架管理 ----------

    @app.post("/admin/takedowns")
    def create_takedown(body: TakedownRequest):
        try:
            assert_digest(body.sha256)
            record = takedown_store.add(body.sha256, body.reason)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except TakedownUnavailable as exc:
            raise HTTPException(status_code=503, detail=f"supply paused: {exc}")
        return record

    @app.get("/admin/takedowns")
    def list_takedowns():
        try:
            records = takedown_store.list_all()
        except TakedownUnavailable as exc:
            raise HTTPException(status_code=503, detail=f"supply paused: {exc}")
        return {"count": len(records), "takedowns": records}

    # ---------- 恢复管理 ----------

    @app.get("/admin/recovery")
    def recovery_status():
        return recovery.get_state()

    @app.get("/admin/recovery/events")
    def recovery_events():
        return {"events": recovery.list_events()}

    @app.get("/admin/snapshots")
    def snapshots():
        return {"snapshots": recovery.list_snapshots()}

    @app.post("/admin/recovery/prepare")
    def prepare_recovery(body: PrepareRequest):
        try:
            return manager.prepare(body.snapshot)
        except recovery.SnapshotError as exc:
            # 坏快照：现库不变，返回 400
            raise HTTPException(status_code=400, detail=f"bad snapshot: {exc}")
        except recovery.RecoveryConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except (sqlite3.Error, OSError) as exc:
            # 暂存/磁盘类故障：现库未被触碰，按坏快照拒绝并保留可重试状态
            raise HTTPException(status_code=400, detail=f"prepare failed: {exc}")

    @app.post("/admin/recovery/commit")
    def commit_recovery():
        try:
            return manager.commit(takedown_store.check_readable)
        except recovery.SnapshotError as exc:
            # 暂存丢记录/索引与 blob 对不上：拒绝切换，继续用原库供包
            raise HTTPException(status_code=400, detail=f"commit rejected: {exc}")
        except recovery.RecoveryConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except TakedownUnavailable as exc:
            # 下架记录读不到：拒绝切换，暂停供包
            raise HTTPException(status_code=503, detail=f"supply paused: {exc}")
        except (sqlite3.Error, OSError) as exc:
            raise HTTPException(status_code=400, detail=f"commit failed: {exc}")

    @app.post("/admin/recovery/abort")
    def abort_recovery():
        try:
            return manager.abort()
        except recovery.RecoveryConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    return app
