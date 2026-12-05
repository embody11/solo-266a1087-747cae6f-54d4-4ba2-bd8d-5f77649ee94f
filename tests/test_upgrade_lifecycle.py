"""升级生命周期自测：

覆盖任务要求的四个关键场景：
1. 重建期间改稿（test_edit_and_retract_during_rebuild）；
2. 重建期间撤稿（同上）；
3. 查询跨越切换（test_concurrent_search_during_switch /
   test_query_pins_snapshot_across_cutover）；
4. 重建失败后继续用旧版并允许重试（test_failure_during_encode_then_retry /
   test_failure_at_finalize_then_retry）。

另有并发写入下的收敛性压力测试与 API 契约测试。
"""

from __future__ import annotations

import threading
import time

import numpy as np
import pytest

from app.index import content_fingerprint
from app.seed import SEED_DOCS
from conftest import (
    configure_controls,
    release_pause,
    wait_controls_paused,
    wait_for_job,
    wait_for_upgrade_version,
)

MARKER_SENTENCE = (
    "【重建自测标记】升级期间临时联系人赵磊，工号 OPS-ZL-7788-TEST，专线分机 8899。"
)
MARKER_QUERY = "OPS-ZL-7788-TEST 赵磊 临时联系人"
MARKER_QUERY_CN = "重建自测标记 专线分机 8899"
CERT_QUERY = "TLS 证书到期 续签 ACME openssl"


# ---------------------------------------------------------------------------
# API 契约
# ---------------------------------------------------------------------------

def test_health_and_encoders_endpoints(client):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["current_encoder"] == "v1"
    assert body["encoder_dim"] == 256

    r = client.get("/api/encoders")
    encs = r.json()["encoders"]
    assert [e["version"] for e in encs] == ["v1", "v2"]
    assert {e["dim"] for e in encs} == {256, 512}
    assert all(len(e["weight_fingerprint"]) == 32 for e in encs)


def test_search_post_and_get_return_version_and_snapshot(client):
    r = client.post("/api/search", json={"query": "数据库慢查询 EXPLAIN 联合索引", "top_k": 3})
    assert r.status_code == 200
    body = r.json()
    assert body["encoder_version"] == "v1"
    assert body["encoder_dim"] == 256
    assert body["snapshot_id"].startswith("snap-")
    assert body["results"][0]["doc_id"] == "runbook-db-slow"
    assert body["results"][0]["score"] >= body["results"][1]["score"]

    r = client.get("/api/search", params={"q": "VPN 拨号失败 UDP 端口 证书", "top_k": 2})
    assert r.status_code == 200
    assert r.json()["results"][0]["doc_id"] == "runbook-vpn"

    # 非法查询 -> 422
    assert client.post("/api/search", json={"query": ""}).status_code == 422
    assert client.post("/api/search", json={"query": "x", "top_k": 99}).status_code == 422


def test_doc_crud_and_404(client):
    r = client.post("/api/docs", json={"title": "临时手册", "body": "正文内容 ZX-DOC-1"})
    assert r.status_code == 201
    doc = r.json()
    assert doc["revision"] == 1 and doc["status"] == "active"

    r = client.put(f"/api/docs/{doc['id']}", json={"body": "更新后的正文 ZX-DOC-2"})
    assert r.status_code == 200
    assert r.json()["revision"] == 2

    r = client.put(f"/api/docs/{doc['id']}", json={})
    assert r.status_code == 422

    r = client.post(f"/api/docs/{doc['id']}/retract")
    assert r.status_code == 200 and r.json()["status"] == "retracted"
    assert client.get(f"/api/docs/{doc['id']}").json()["status"] == "retracted"

    r = client.post(f"/api/docs/{doc['id']}/restore")
    assert r.json()["status"] == "active"

    assert client.get("/api/docs/no-such-id").status_code == 404
    assert client.post("/api/docs/no-such-id/retract").status_code == 404


def test_upgrade_rejects_unknown_target_and_conflicts_while_running(client):
    # schema 层 Literal 枚举直接 422；注册表层 UnknownEncoderError 另有 400 映射。
    r = client.post("/admin/upgrade", json={"target": "v9"})
    assert r.status_code == 422
    r = client.post("/admin/upgrade", json={"target": "v1-broken"})
    assert r.status_code == 422

    configure_controls(client, pause_at="encode", pause_after_docs=1)
    job = client.post("/admin/upgrade", json={"target": "v2"}).json()
    wait_controls_paused(client)
    try:
        r = client.post("/admin/upgrade", json={"target": "v2"})
        assert r.status_code == 409
        r = client.post("/admin/upgrade/retry")
        assert r.status_code == 409
    finally:
        release_pause(client)
    final = wait_for_job(client, job["id"])
    assert final["status"] == "succeeded", final


# ---------------------------------------------------------------------------
# 场景 1+2：重建期间改稿、撤稿；旧查询实时反映；切换后新版完整接管
# ---------------------------------------------------------------------------

def test_edit_and_retract_during_rebuild_then_v2_takes_over(client):
    # 让重建在编码阶段暂停（编码完第 1 篇后、第 2 篇编码前的钩子处），
    # 得到确定性的“重建进行中”窗口。
    configure_controls(client, pause_at="encode", pause_after_docs=2)
    started = client.post("/admin/upgrade", json={"target": "v2", "reason": "自测：重建中改稿撤稿"})
    assert started.status_code == 202
    job = started.json()
    paused = wait_controls_paused(client)
    assert paused["paused_kind"] == "encode"

    # --- 重建窗口内：改稿（追加唯一标记）+ 撤稿 ---------------------------
    alert = client.get("/api/docs/runbook-alert-oncall").json()
    edited = client.put(
        "/api/docs/runbook-alert-oncall",
        json={"body": alert["body"] + "\n" + MARKER_SENTENCE},
    )
    assert edited.status_code == 200
    assert edited.json()["revision"] == 2

    retracted = client.post("/api/docs/runbook-cert-expiry/retract")
    assert retracted.status_code == 200
    assert retracted.json()["status"] == "retracted"
    assert retracted.json()["revision"] == 2

    # --- 切换前：在线版本仍是 v1，但查询已反映全部已提交变动 ---------------
    status = client.get("/admin/upgrade").json()
    assert status["current"]["encoder_version"] == "v1"
    assert status["latest_job"]["id"] == job["id"]
    assert status["latest_job"]["status"] == "running"

    r = client.post("/api/search", json={"query": MARKER_QUERY, "top_k": 3})
    assert r.status_code == 200
    old_search = r.json()
    assert old_search["encoder_version"] == "v1"
    assert old_search["encoder_dim"] == 256
    assert old_search["results"][0]["doc_id"] == "runbook-alert-oncall"
    assert old_search["results"][0]["revision"] == 2  # 查到的是最新正文版本

    r = client.post("/api/search", json={"query": MARKER_QUERY_CN, "top_k": 3})
    assert r.json()["results"][0]["doc_id"] == "runbook-alert-oncall"

    r = client.post("/api/search", json={"query": CERT_QUERY, "top_k": 10})
    old_ids = [h["doc_id"] for h in r.json()["results"]]
    assert "runbook-cert-expiry" not in old_ids  # 撤稿已移出在线 v1 索引

    retracted_list = client.get("/api/docs", params={"status": "retracted"}).json()
    assert [d["id"] for d in retracted_list] == ["runbook-cert-expiry"]
    active_list = client.get("/api/docs", params={"status": "active"}).json()
    assert all(d["id"] != "runbook-cert-expiry" for d in active_list)

    # --- 放行重建，等待一致性闸门通过并切换 -------------------------------
    release_pause(client)
    final = wait_for_job(client, job["id"], timeout=30)
    assert final["status"] == "succeeded", final["error"]
    assert final["new_version"] == "v2"
    assert final["old_version"] == "v1"
    assert final["cutover_snapshot_id"]
    assert final["reconcile_rounds"] >= 1

    status = wait_for_upgrade_version(client, "v2")
    assert status["current"]["dim"] == 512
    assert status["current"]["doc_count"] == 7  # 8 篇种子 - 1 篇撤稿

    # --- 切换后：v2 索引同样按最新正文编码、撤稿已移除 --------------------
    r = client.post("/api/search", json={"query": MARKER_QUERY, "top_k": 3})
    new_search = r.json()
    assert new_search["encoder_version"] == "v2"
    assert new_search["encoder_dim"] == 512
    assert new_search["snapshot_id"] != old_search["snapshot_id"]
    assert new_search["results"][0]["doc_id"] == "runbook-alert-oncall"
    assert new_search["results"][0]["revision"] == 2

    r = client.post("/api/search", json={"query": MARKER_QUERY_CN, "top_k": 3})
    assert r.json()["results"][0]["doc_id"] == "runbook-alert-oncall"

    r = client.post("/api/search", json={"query": CERT_QUERY, "top_k": 10})
    new_ids = [h["doc_id"] for h in r.json()["results"]]
    assert "runbook-cert-expiry" not in new_ids

    # 既有手册在 v2 下仍正常命中。
    r = client.post("/api/search", json={"query": "数据库慢查询 EXPLAIN 联合索引"})
    assert r.json()["results"][0]["doc_id"] == "runbook-db-slow"
    assert r.json()["encoder_version"] == "v2"

    # 任务日志包含追平编码、撤稿移除与切换记录。
    phases_messages = " ".join(e["phase"] + " " + e["message"] for e in final["logs"])
    assert "reconcile" in phases_messages
    assert "cutover" in phases_messages
    assert any("runbook-cert-expiry" in e["message"] for e in final["logs"])


# ---------------------------------------------------------------------------
# 场景 3：查询跨越切换 —— 每次查询钉住同一快照，切换前后两版都被观测到
# ---------------------------------------------------------------------------

def test_query_pins_snapshot_for_whole_request_across_cutover(app, client):
    manager = app.state.manager
    old_snapshot = manager.serving
    assert old_snapshot.encoder.version == "v1"

    job = manager.start_upgrade("v2")
    final = wait_for_job(client, job.id)
    assert final["status"] == "succeeded", final["error"]

    new_snapshot = manager.serving
    assert new_snapshot.encoder.version == "v2"
    assert new_snapshot.snapshot_id != old_snapshot.snapshot_id

    # 查询开始前拿到的旧快照引用，在切换后仍可完整服务：v1 编码器 + v1 向量。
    hits = old_snapshot.search("数据库慢查询 EXPLAIN 联合索引", 3)
    assert hits[0].doc_id == "runbook-db-slow"
    assert old_snapshot.vectors.shape == (8, 256)
    assert old_snapshot.encoder.encode("任意词").shape == (256,)

    # 新指针是 v2 / 512 维。
    assert new_snapshot.vectors.shape[1] == 512
    assert manager.search("VPN 拨号失败", 1).encoder_version == "v2"


def test_concurrent_searches_observed_both_versions_during_switch(app, client):
    manager = app.state.manager
    controls = app.state.controls
    queries = [
        "磁盘使用率超过90%怎么处理",
        "数据库慢查询 EXPLAIN 联合索引",
        "VPN 拨号失败 UDP 端口 证书",
        "备份 恢复演练 mysqldump RTO",
        "P1告警 值班 升级 二线负责人",
        "TLS 证书到期 续签 ACME openssl",
        "Pod 反复重启 健康检查配置错误",
        MARKER_QUERY,  # 此时尚未改稿，仅验证不报错
    ]

    errors: list[Exception] = []
    observed_versions: set[str] = set()
    observed_snapshots: set[str] = set()
    stop = threading.Event()
    lock = threading.Lock()

    def hammer(worker_id: int) -> None:
        i = 0
        while not stop.is_set():
            query = queries[(worker_id + i) % len(queries)]
            try:
                outcome = manager.search(query, 5)
                # 不变量：返回结果所用快照的编码器版本 / 维度与响应一致，
                # 且分数按降序排列（一次查询内部同源）。
                assert outcome.snapshot.encoder.version == outcome.encoder_version
                assert outcome.snapshot.vectors.shape[1] == outcome.dim
                scores = [h.score for h in outcome.hits]
                assert scores == sorted(scores, reverse=True)
                with lock:
                    observed_versions.add(outcome.encoder_version)
                    observed_snapshots.add(outcome.snapshot.snapshot_id)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)
            i += 1

    # 在“最终切换闸门”前暂停：候选 v2 已就绪但 serving 仍是 v1。
    controls.configure(pause_at="finalize")
    job = manager.start_upgrade("v2")
    assert controls.pause_reached_event.wait(timeout=10)

    threads = [threading.Thread(target=hammer, args=(w,), daemon=True) for w in range(8)]
    for t in threads:
        t.start()
    time.sleep(0.15)  # 让一批查询稳定落在旧版 v1 上

    controls.release_pause()
    final = wait_for_job(client, job.id, timeout=30)
    assert final["status"] == "succeeded", final["error"]

    # 切换后继续压一小段，确保有查询落在新 v2 快照上。
    time.sleep(0.15)
    stop.set()
    for t in threads:
        t.join(timeout=5)

    assert errors == [], errors[:3]
    assert {"v1", "v2"} <= observed_versions, observed_versions
    assert len(observed_snapshots) >= 2  # 旧在线快照 + 切换后的新快照
    assert manager.serving.encoder.version == "v2"


# ---------------------------------------------------------------------------
# 场景 4：重建失败 -> 旧版继续服务 -> 重试成功
# ---------------------------------------------------------------------------

def test_encode_failure_keeps_v1_and_retry_succeeds(client):
    configure_controls(client, fail_mode="fail_next", fail_point="encode")
    job = client.post("/admin/upgrade", json={"target": "v2"}).json()

    failed = wait_for_job(client, job["id"], timeout=20)
    assert failed["status"] == "failed"
    assert "注入故障" in (failed["error"] or "")
    assert failed["finished_at"] is not None

    # 失败后在线版本与查询能力不变。
    status = client.get("/admin/upgrade").json()
    assert status["current"]["encoder_version"] == "v1"
    assert status["current"]["doc_count"] == 8
    search = client.post("/api/search", json={"query": "备份 恢复演练 mysqldump RTO"})
    assert search.status_code == 200
    assert search.json()["encoder_version"] == "v1"
    old_snapshot_id = status["current"]["snapshot_id"]

    # fail_next 已一次性自动解除；发起重试（同一目标，attempt=2）。
    retry = client.post("/admin/upgrade/retry")
    assert retry.status_code == 202
    retry_job = retry.json()
    assert retry_job["target_version"] == "v2"
    assert retry_job["attempt"] == 2
    assert retry_job["id"] != job["id"]

    succeeded = wait_for_job(client, retry_job["id"], timeout=30)
    assert succeeded["status"] == "succeeded", succeeded["error"]
    assert wait_for_upgrade_version(client, "v2")["current"]["snapshot_id"] != old_snapshot_id

    result = client.post("/api/search", json={"query": "备份 恢复演练 mysqldump RTO"})
    assert result.json()["encoder_version"] == "v2"
    assert result.json()["results"][0]["doc_id"] == "runbook-backup"

    # 历史中保留失败与成功两条任务记录。
    recent = client.get("/admin/upgrade").json()["recent_jobs"]
    by_id = {j["id"]: j["status"] for j in recent}
    assert by_id[job["id"]] == "failed"
    assert by_id[retry_job["id"]] == "succeeded"


def test_finalize_failure_after_full_build_does_not_partially_switch(client):
    configure_controls(client, fail_mode="fail_next", fail_point="finalize")
    job = client.post("/admin/upgrade", json={"target": "v2"}).json()
    failed = wait_for_job(client, job["id"], timeout=20)
    assert failed["status"] == "failed"
    assert "finalize" in (failed["error"] or "")
    # 候选已构建但切换未发生：仍是 v1，快照 id 未变。
    status = client.get("/admin/upgrade").json()
    assert status["current"]["encoder_version"] == "v1"
    assert failed["cutover_snapshot_id"] is None

    retry = client.post("/admin/upgrade", json={"target": "v2"}).json()
    ok = wait_for_job(client, retry["id"], timeout=30)
    assert ok["status"] == "succeeded", ok["error"]
    assert wait_for_upgrade_version(client, "v2")["current"]["doc_count"] == 8


def test_fail_always_then_controls_off_allows_recovery(client):
    configure_controls(client, fail_mode="fail_always", fail_point="encode")
    job1 = client.post("/admin/upgrade", json={"target": "v2"}).json()
    assert wait_for_job(client, job1["id"])["status"] == "failed"
    job2 = client.post("/admin/upgrade", json={"target": "v2"}).json()
    assert wait_for_job(client, job2["id"])["status"] == "failed"
    assert client.get("/admin/upgrade").json()["current"]["encoder_version"] == "v1"

    configure_controls(client, fail_mode="off")
    job3 = client.post("/admin/upgrade", json={"target": "v2"}).json()
    assert wait_for_job(client, job3["id"])["status"] == "succeeded"
    assert wait_for_upgrade_version(client, "v2")


# ---------------------------------------------------------------------------
# 并发写入下的收敛性压力测试：切换后快照必须与文档库已提交状态逐篇一致
# ---------------------------------------------------------------------------

def test_upgrade_converges_under_churn_and_matches_committed_store(app):
    manager = app.state.manager
    store = manager.store
    controls = manager.controls
    controls.configure(doc_delay_ms=2)

    job = manager.start_upgrade("v2")
    stop = threading.Event()
    errors: list[Exception] = []

    def mutator(worker_id: int) -> None:
        i = 0
        disk_body = SEED_DOCS[0].body
        cpu_body = SEED_DOCS[1].body
        while not stop.is_set():
            if i % 2 == 0:
                store.edit(
                    "runbook-disk-full",
                    body=disk_body + f"\n压力修改 w{worker_id}-{i} 标记 STRESS-DISK-{worker_id}-{i}",
                )
            else:
                store.edit(
                    "runbook-cpu-high",
                    body=cpu_body + f"\n压力修改 w{worker_id}-{i} 标记 STRESS-CPU-{worker_id}-{i}",
                )
            if i % 7 == 6:
                # 反复撤稿 / 恢复 VPN，制造状态变化。
                store.retract("runbook-vpn")
                store.restore("runbook-vpn")
            i += 1

    def searcher() -> None:
        while not stop.is_set():
            try:
                outcome = manager.search("磁盘 CPU VPN 备份 告警", 3)
                assert outcome.snapshot.vectors.shape[1] == outcome.dim
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

    mutators = [threading.Thread(target=mutator, args=(w,), daemon=True) for w in range(4)]
    search_thread = threading.Thread(target=searcher, daemon=True)
    for t in mutators:
        t.start()
    search_thread.start()

    time.sleep(1.2)  # 重建期间持续改稿 / 撤稿
    stop.set()
    for t in mutators:
        t.join(timeout=5)
    search_thread.join(timeout=5)

    final = wait_for_job_via_manager(manager, job.id, timeout=60)
    assert final.status == "succeeded", f"重建未成功：{final.error}"
    assert errors == [], errors[:3]

    _assert_snapshot_matches_store(manager)
    assert manager.serving.encoder.version == "v2"
    assert manager.serving.vectors.shape[1] == 512

    # 第二轮：在 churn 下从 v2 重建回 v1，验证反向切换同样收敛。
    controls.configure(doc_delay_ms=0)
    job_back = manager.start_upgrade("v1")
    stop2 = threading.Event()

    def mutator2(worker_id: int) -> None:
        i = 0
        while not stop2.is_set():
            store.edit("runbook-db-slow", body=SEED_DOCS[3].body + f"\n回切压力 w{worker_id}-{i}")
            i += 1

    threads2 = [threading.Thread(target=mutator2, args=(w,), daemon=True) for w in range(3)]
    for t in threads2:
        t.start()
    time.sleep(0.8)
    stop2.set()
    for t in threads2:
        t.join(timeout=5)

    back = wait_for_job_via_manager(manager, job_back.id, timeout=60)
    assert back.status == "succeeded", f"回切重建失败：{back.error}"
    _assert_snapshot_matches_store(manager)
    assert manager.serving.encoder.version == "v1"
    assert manager.serving.vectors.shape[1] == 256


def wait_for_job_via_manager(manager, job_id: str, timeout: float = 60.0):
    deadline = time.time() + timeout
    job = manager.get_job(job_id)
    while time.time() < deadline:
        job = manager.get_job(job_id)
        if job.status in ("succeeded", "failed"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"任务 {job_id} 超时未结束")


def _assert_snapshot_matches_store(manager) -> None:
    """切换后在线快照必须与文档库最新已提交视图逐篇一致。"""
    snap = manager.serving
    view = manager.store.snapshot()
    active = [d for d in view.docs if d.status == "active"]
    active_ids = {d.id for d in active}

    # 索引中的文档集合 == 当前 active 集合（撤稿全部移出，新稿全部在内）。
    assert set(snap.doc_ids) == active_ids

    for doc in active:
        assert snap.revisions[doc.id] == doc.revision, doc.id
        assert snap.hashes[doc.id] == content_fingerprint(doc), doc.id
        row = snap.doc_ids.index(doc.id)
        expected_vector = snap.encoder.encode_document(doc.title, doc.body)
        assert np.allclose(snap.vectors[row], expected_vector, atol=1e-12), doc.id

    # 任何撤稿文档都不得出现在向量矩阵中。
    for doc in view.docs:
        if doc.status == "retracted":
            assert doc.id not in snap.doc_ids


def test_reset_restores_seed_and_v1(client):
    client.post("/api/docs", json={"title": "重置前临时稿", "body": "ZZ-RESET-1"})
    configure_controls(client, fail_mode="fail_next", fail_point="encode")
    job = client.post("/admin/upgrade", json={"target": "v2"}).json()
    wait_for_job(client, job["id"])  # 失败任务

    r = client.post("/admin/reset")
    assert r.status_code == 200
    status = client.get("/admin/upgrade").json()
    assert status["current"]["encoder_version"] == "v1"
    assert status["current"]["doc_count"] == 8
    assert status["latest_job"] is None
    docs = client.get("/api/docs", params={"status": "all"}).json()
    assert len(docs) == 8
    assert all("ZZ-RESET-1" not in d["body"] for d in docs)
    controls = client.get("/admin/test/controls").json()
    assert controls["fail_mode"] == "off"
