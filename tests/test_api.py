"""端到端行为测试：恢复与下架交错、fail-closed、坏快照保护。"""

from app.storage import sha256_bytes


def _digest(payload: bytes) -> str:
    return sha256_bytes(payload)


# ---------- 基础供包 ----------

def test_index_and_download_live_artifacts(ctx):
    c = ctx["client"]
    r = c.get("/v1/artifacts")
    assert r.status_code == 200
    names = {a["name"] for a in r.json()["artifacts"]}
    assert names == {"libalpha", "libbeta"}

    r = c.get("/v1/artifacts/libalpha/tags/1.0")
    assert r.status_code == 200
    digest = r.json()["sha256"]

    r = c.get(f"/v1/blobs/{digest}")
    assert r.status_code == 200
    assert r.content == b"libalpha-1.0 payload\n"

    # 未知标签
    assert c.get("/v1/artifacts/libalpha/tags/9.9").status_code == 404
    # 坏摘要格式
    assert c.get("/v1/blobs/not-a-digest").status_code == 400


def test_upload_then_fetch(ctx):
    c = ctx["client"]
    payload = b"brand new artifact payload\n"
    r = c.post(
        "/v1/artifacts",
        content=payload,
        headers={"X-Artifact-Name": "libnew", "X-Artifact-Tag": "0.1"},
    )
    assert r.status_code == 201
    digest = r.json()["sha256"]
    assert digest == _digest(payload)

    # 重复内容 -> 409
    r2 = c.post(
        "/v1/artifacts",
        content=payload,
        headers={"X-Artifact-Name": "libnew", "X-Artifact-Tag": "0.2"},
    )
    assert r2.status_code == 409

    assert c.get(f"/v1/blobs/{digest}").status_code == 200


# ---------- 下架 ----------

def test_takedown_hides_index_and_download(ctx):
    c = ctx["client"]
    digest = c.get("/v1/artifacts/libbeta/tags/2.0").json()["sha256"]

    r = c.post("/admin/takedowns", json={"sha256": digest, "reason": "CVE-2026-0001"})
    assert r.status_code == 200

    # 索引查不到（与不存在一致，404）
    assert c.get("/v1/artifacts/libbeta/tags/2.0").status_code == 404
    # 列表被过滤
    listed = c.get("/v1/artifacts?name=libbeta").json()["artifacts"]
    assert listed == []
    # 下载 404
    assert c.get(f"/v1/blobs/{digest}").status_code == 404
    # 管理端仍可查下架记录
    records = c.get("/admin/takedowns").json()["takedowns"]
    assert any(t["sha256"] == digest for t in records)

    # 重复下架幂等
    r2 = c.post("/admin/takedowns", json={"sha256": digest})
    assert r2.status_code == 200
    assert c.get("/admin/takedowns").json()["count"] == 1

    # 坏摘要格式
    assert c.post("/admin/takedowns", json={"sha256": "xyz"}).status_code == 400


def test_takedown_can_target_unknown_digest(ctx):
    # 紧急下架允许针对索引中尚不存在的摘要（如恢复后才出现的包）
    c = ctx["client"]
    ghost = "a" * 64
    r = c.post("/admin/takedowns", json={"sha256": ghost, "reason": "pre-block"})
    assert r.status_code == 200
    assert c.get(f"/v1/blobs/{ghost}").status_code == 404


# ---------- 两阶段恢复与下架交错 ----------

def test_prepare_keeps_serving_and_commit_applies_takedowns(ctx):
    c = ctx["client"]
    # 快照里独有的包，现库现在没有
    assert c.get("/v1/artifacts/libgamma/tags/0.9").status_code == 404

    r = c.post("/admin/recovery/prepare", json={"snapshot": "snap-2026-11-good"})
    assert r.status_code == 200
    assert r.json()["phase"] == "preparing"

    # 准备期间供包照常
    alpha = c.get("/v1/artifacts/libalpha/tags/1.0").json()["sha256"]
    assert c.get(f"/v1/blobs/{alpha}").status_code == 200

    # 准备期间下架：一个是快照独有包，一个是两边都有的包
    gamma = _digest(b"libgamma-0.9 cold-backup payload\n")
    c.post("/admin/takedowns", json={"sha256": gamma, "reason": "during-recovery"})
    c.post("/admin/takedowns", json={"sha256": alpha, "reason": "during-recovery"})

    r = c.post("/admin/recovery/commit")
    assert r.status_code == 200
    assert r.json()["committed_snapshot"] == "snap-2026-11-good"

    # 切换后：快照独有包已出现但被下架 -> 查不到、拉不到
    assert c.get("/v1/artifacts/libgamma/tags/0.9").status_code == 404
    assert c.get(f"/v1/blobs/{gamma}").status_code == 404
    # 两边都有的包同样仍被下架
    assert c.get("/v1/artifacts/libalpha/tags/1.0").status_code == 404
    assert c.get(f"/v1/blobs/{alpha}").status_code == 404
    # 未下架的快照包正常
    beta = c.get("/v1/artifacts/libbeta/tags/2.0")
    assert beta.status_code == 200
    assert c.get(f"/v1/blobs/{beta.json()['sha256']}").status_code == 200
    # 下架记录独立保留，没有被回滚
    assert c.get("/admin/takedowns").json()["count"] == 2


def test_abort_discards_staging_and_live_unchanged(ctx):
    c = ctx["client"]
    before = c.get("/v1/artifacts").json()["artifacts"]

    r = c.post("/admin/recovery/prepare", json={"snapshot": "snap-2026-11-good"})
    assert r.status_code == 200
    assert c.post("/admin/recovery/abort").status_code == 200

    assert c.get("/v1/artifacts").json()["artifacts"] == before
    assert c.get("/v1/artifacts/libgamma/tags/0.9").status_code == 404
    # 空闲态再 abort -> 409
    assert c.post("/admin/recovery/abort").status_code == 409
    # staging 已清理
    assert not any(ctx["config"].STAGING_DIR.iterdir())


def test_bad_snapshot_cannot_replace_live_registry(ctx):
    c = ctx["client"]
    before = c.get("/v1/artifacts").json()["artifacts"]
    current_before = ctx["config"].CURRENT_LINK.resolve()

    r = c.post("/admin/recovery/prepare", json={"snapshot": "snap-2026-11-bad"})
    assert r.status_code == 400
    assert "bad snapshot" in r.json()["detail"]

    # 现库原封不动
    assert c.get("/v1/artifacts").json()["artifacts"] == before
    assert ctx["config"].CURRENT_LINK.resolve() == current_before
    # 状态回到 idle，没有遗留 staging
    assert c.get("/admin/recovery").json()["phase"] == "idle"

    # 好快照之后仍可正常恢复
    assert c.post(
        "/admin/recovery/prepare", json={"snapshot": "snap-2026-11-good"}
    ).status_code == 200
    assert c.post("/admin/recovery/commit").status_code == 200


def test_double_prepare_conflicts(ctx):
    c = ctx["client"]
    assert c.post(
        "/admin/recovery/prepare", json={"snapshot": "snap-2026-11-good"}
    ).status_code == 200
    assert c.post(
        "/admin/recovery/prepare", json={"snapshot": "snap-2026-11-good"}
    ).status_code == 409
    # 中止后回到空闲态，再 commit/abort -> 409
    assert c.post("/admin/recovery/abort").status_code == 200
    assert c.post("/admin/recovery/commit").status_code == 409
    assert c.post("/admin/recovery/abort").status_code == 409


# ---------- fail-closed：下架库读不到 -> 暂停供包 ----------

def test_missing_takedown_db_pauses_supply(ctx):
    c = ctx["client"]
    db = ctx["config"].TAKEDOWN_DB
    digest = c.get("/v1/artifacts/libalpha/tags/1.0").json()["sha256"]

    # 模拟下架库丢失（容器场景：卷损坏/未挂载）；边车文件留着也无法打开
    gone = db.with_name(db.name + ".gone")
    db.rename(gone)

    assert c.get("/health").json()["status"] == "paused"
    assert c.get("/v1/artifacts").status_code == 503
    assert c.get(f"/v1/blobs/{digest}").status_code == 503
    assert c.get("/v1/artifacts/libalpha/tags/1.0").status_code == 503

    # 恢复准备期间也禁止提交
    assert c.post(
        "/admin/recovery/prepare", json={"snapshot": "snap-2026-11-good"}
    ).status_code == 200
    assert c.post("/admin/recovery/commit").status_code == 503
    # 没切换
    assert c.get("/admin/recovery").json()["phase"] == "preparing"
    c.post("/admin/recovery/abort")

    # 下架库恢复后供包自动恢复（无需重启）
    gone.rename(db)
    assert c.get("/health").json()["status"] == "ok"
    assert c.get(f"/v1/blobs/{digest}").status_code == 200


def test_corrupted_takedown_db_pauses_supply(ctx):
    c = ctx["client"]
    db = ctx["config"].TAKEDOWN_DB
    digest = c.get("/v1/artifacts/libalpha/tags/1.0").json()["sha256"]
    backup = db.read_bytes()
    try:
        db.write_bytes(b"this is not a sqlite database")
        assert c.get("/v1/artifacts").status_code == 503
        assert c.get(f"/v1/blobs/{digest}").status_code == 503
    finally:
        db.write_bytes(backup)
    assert c.get(f"/v1/blobs/{digest}").status_code == 200


def test_unknown_snapshot_rejected(ctx):
    c = ctx["client"]
    r = c.post("/admin/recovery/prepare", json={"snapshot": "does-not-exist"})
    assert r.status_code == 400
    assert c.get("/admin/recovery").json()["phase"] == "idle"


def test_snapshot_listing_reports_bad_snapshot(ctx):
    c = ctx["client"]
    snaps = {s["name"]: s for s in c.get("/admin/snapshots").json()["snapshots"]}
    assert snaps["snap-2026-11-good"]["valid"] is True
    assert snaps["snap-2026-11-bad"]["valid"] is False
    assert "digest mismatch" in snaps["snap-2026-11-bad"]["detail"]
