"""搜索结果缓存自测（本次优化的验收测试）。

逐条对应任务要求：
- 缓存最多 32 个搜索词（LRU 淘汰）；
- 同一词换 top_k 复用查询向量与全量手册分数；
- 索引更新后缓存中的词只给新增 / 改动手册补算分数（用计数精确核对）；
- 撤稿后按剩余手册排名补位，排序 / 分数与 ``IndexSnapshot.search`` 一致；
- 标题与修订号取自本次查询钉住的快照；响应 JSON 格式不变；
- 换编码器后用新版本重新编码、全量重打分，跨版分数互不串用；
- 重建失败时 serving 与缓存分数原样复用；
- 在途查询钉住原快照，并发下每次缓存结果都等于其钉住快照的直接检索。
"""

from __future__ import annotations

import threading
import time

import pytest

from app.index import IndexSnapshot
from app.search_cache import SearchScoreCache
from app.seed import SEED_DOCS
from app.store import DocumentStore
from app.encoders import build_default_registry
from conftest import (
    configure_controls,
    wait_for_job,
    wait_for_upgrade_version,
)

DB_QUERY = "数据库慢查询 EXPLAIN 联合索引"
CERT_QUERY = "TLS 证书到期 续签 ACME openssl"
ONCALL_QUERY = "P1告警 值班 升级 二线负责人"
BACKUP_QUERY = "备份 恢复演练 mysqldump RTO"


def _counters(manager) -> dict:
    return manager.search_cache.stats_dict()["counters"]


def _assert_hits_match_snapshot(hits, snapshot, query, top_k, *, tol: float = 1e-10):
    """缓存路径的命中必须与该快照直接检索在 id/顺序/标题/修订/分数上一致。"""
    ref = snapshot.search(query, top_k)
    assert len(hits) == len(ref)
    for got, want in zip(hits, ref):
        assert got.doc_id == want.doc_id
        assert got.title == want.title
        assert got.revision == want.revision
        assert abs(got.score - want.score) <= tol, (got.doc_id, got.score, want.score)


# ---------------------------------------------------------------------------
# 1. top_k 复用：查询向量只编码一次，手册分数只全量算一次
# ---------------------------------------------------------------------------

def test_same_query_different_topk_reuses_query_vector_and_scores(app):
    manager = app.state.manager
    cache = manager.search_cache
    assert cache.max_terms == 32  # 任务规定的容量

    first = manager.search(DB_QUERY, 3)
    info = first.cache_info
    assert info["query_encoded"] is True
    assert info["docs_computed"] == 8  # 首查对 8 篇手册全量打分
    c1 = _counters(manager)
    assert c1["query_vector_encodes"] == 1
    assert c1["doc_scores_computed"] == 8
    assert c1["board_builds_full"] == 1

    # 同一词换更大 / 更小的 top_k：全部走板命中，零编码、零点积。
    wide = manager.search(DB_QUERY, 10)
    narrow = manager.search(DB_QUERY, 1)
    c2 = _counters(manager)
    assert c2["query_vector_encodes"] == 1
    assert c2["doc_scores_computed"] == 8
    assert c2["board_hits"] == 2
    assert wide.cache_info["board_hit"] is True and wide.cache_info["docs_computed"] == 0
    assert narrow.cache_info["board_hit"] is True

    # 三种 top_k 的结果都与钉住快照的现算结果一致，且是全量排名的前缀。
    snap = first.snapshot
    _assert_hits_match_snapshot(first.hits, snap, DB_QUERY, 3)
    _assert_hits_match_snapshot(wide.hits, snap, DB_QUERY, 10)
    _assert_hits_match_snapshot(narrow.hits, snap, DB_QUERY, 1)
    assert [h.doc_id for h in wide.hits[:3]] == [h.doc_id for h in first.hits]
    assert narrow.hits[0].doc_id == "runbook-db-slow"

    # 累计访问次数反映“同一个词”，缓存中只有 1 个词。
    stats = cache.stats_dict()
    assert stats["term_count"] == 1
    assert stats["terms"][0]["access_count"] == 3
    dims = stats["terms"][0]["query_vector_dims"]
    assert list(dims.values()) == [256]
    assert next(iter(dims)).startswith("v1:")


# ---------------------------------------------------------------------------
# 2. LRU：最多 32 个搜索词
# ---------------------------------------------------------------------------

def test_lru_evicts_to_keep_at_most_32_terms(app):
    manager = app.state.manager
    cache = manager.search_cache

    for i in range(33):
        manager.search(f"LRU 容量核对测试词 {i} 磁盘 CPU 手册", 3)

    stats = cache.stats_dict()
    assert stats["term_count"] == 32
    assert stats["counters"]["terms_evicted"] == 1
    cached_queries = {t["query"] for t in stats["terms"]}
    assert "LRU 容量核对测试词 0 磁盘 CPU 手册" not in cached_queries
    assert "LRU 容量核对测试词 32 磁盘 CPU 手册" in cached_queries

    # 被淘汰的词再次查询会重新建立条目，并淘汰当前最久未用的词（词 1）。
    manager.search("LRU 容量核对测试词 0 磁盘 CPU 手册", 3)
    stats = cache.stats_dict()
    assert stats["term_count"] == 32
    cached_queries = {t["query"] for t in stats["terms"]}
    assert "LRU 容量核对测试词 0 磁盘 CPU 手册" in cached_queries
    assert "LRU 容量核对测试词 1 磁盘 CPU 手册" not in cached_queries


def test_lru_unit_semantics_with_small_capacity():
    cache = SearchScoreCache(max_terms=3)
    store = DocumentStore(SEED_DOCS)
    snapshot = IndexSnapshot.from_view(build_default_registry(SEED_DOCS).get("v1"), store.snapshot())

    cache.search(snapshot, "词甲", 5)
    cache.search(snapshot, "词乙", 5)
    cache.search(snapshot, "词甲", 3)  # 同词换 top_k：刷新甲，不占新词位
    cache.search(snapshot, "词丙", 5)
    cache.search(snapshot, "词丁", 5)  # 最久未用的乙被淘汰

    keys = {t["query"] for t in cache.stats_dict()["terms"]}
    assert keys == {"词甲", "词丙", "词丁"}
    assert cache.stats_dict()["counters"]["terms_evicted"] == 1

    with pytest.raises(ValueError):
        SearchScoreCache(max_terms=0)


# ---------------------------------------------------------------------------
# 3. 索引更新：只给新增 / 改动手册补算分数（精确计数）
# ---------------------------------------------------------------------------

def test_edit_incrementally_rescores_only_changed_doc(app):
    manager = app.state.manager
    cache = manager.search_cache

    manager.search(DB_QUERY, 5)
    computed_before = _counters(manager)["doc_scores_computed"]
    assert computed_before == 8

    edited = manager.store.edit(
        "runbook-db-slow",
        body=SEED_DOCS[3].body + "\n【缓存增量自测标记】CACHE-EDIT-2026 慢查询标记。",
    )
    assert edited.revision == 2

    # 改稿提交 -> 事件 -> 在线快照增量 -> 缓存推进：恰好 1 篇补算。
    after = _counters(manager)
    assert after["doc_scores_computed"] == computed_before + 1
    assert after["doc_scores_reused"] >= 7

    snap = manager.serving
    board = cache._terms[DB_QUERY].boards[snap.snapshot_id]
    assert board.computed_docs == 1
    assert board.reused_docs == 7
    assert board.marks["runbook-db-slow"] == (2, snap.hashes["runbook-db-slow"])

    # 后续查询走板命中，结果与新快照现算一致；标题/修订取自新快照。
    outcome = manager.search(DB_QUERY, 5)
    assert outcome.cache_info["board_hit"] is True
    _assert_hits_match_snapshot(outcome.hits, snap, DB_QUERY, 5)
    top = outcome.hits[0]
    assert top.doc_id == "runbook-db-slow"
    assert top.revision == 2
    assert top.title == snap.titles["runbook-db-slow"] == "数据库慢查询优化"


def test_create_doc_rescores_only_new_doc_and_is_searchable(app):
    manager = app.state.manager
    cache = manager.search_cache

    manager.search(ONCALL_QUERY, 5)
    before = _counters(manager)["doc_scores_computed"]

    created = manager.store.create(
        "缓存新增手册标题",
        "缓存增量新增正文 CACHE-NEW-DOC-9527 值班交接 专线 6688。",
    )
    assert created.id in manager.serving.doc_ids
    assert len(manager.serving.doc_ids) == 9

    after = _counters(manager)
    assert after["doc_scores_computed"] == before + 1  # 仅新文档补算
    snap = manager.serving
    board = cache._terms[ONCALL_QUERY].boards[snap.snapshot_id]
    assert board.computed_docs == 1 and board.reused_docs == 8

    # 新词查询（未缓存）对 9 篇全量打分，新手册可被唯一标记命中。
    outcome = manager.search("CACHE-NEW-DOC-9527 值班交接 专线 6688", 3)
    assert outcome.hits[0].doc_id == created.id
    assert outcome.hits[0].revision == 1


def test_retract_removes_doc_and_ranks_fill_from_remaining(app):
    manager = app.state.manager
    cache = manager.search_cache

    warm = manager.search(CERT_QUERY, 10)
    assert len(warm.hits) == 8
    before = _counters(manager)["doc_scores_computed"]

    retracted = manager.store.retract("runbook-cert-expiry")
    assert retracted.status == "retracted" and retracted.revision == 2

    # 撤稿不产生任何新的手册向量分数：只需从板中移除该文档。
    after = _counters(manager)
    assert after["doc_scores_computed"] == before
    snap = manager.serving
    assert len(snap.doc_ids) == 7
    assert "runbook-cert-expiry" not in snap.doc_ids
    board = cache._terms[CERT_QUERY].boards[snap.snapshot_id]
    assert "runbook-cert-expiry" not in board.scores
    assert board.computed_docs == 0 and board.reused_docs == 7

    # top_k=10：返回剩余 7 篇并按分数排名补位，与快照直接检索一致。
    wide = manager.search(CERT_QUERY, 10)
    assert len(wide.hits) == 7
    assert "runbook-cert-expiry" not in [h.doc_id for h in wide.hits]
    _assert_hits_match_snapshot(wide.hits, snap, CERT_QUERY, 10)

    # top_k=3：从剩余手册的全量排名中取前 3（撤稿后的名次补位）。
    top3 = manager.search(CERT_QUERY, 3)
    assert len(top3.hits) == 3
    assert [h.doc_id for h in top3.hits] == [h.doc_id for h in snap.search(CERT_QUERY, 3)]
    assert top3.hits[0].doc_id == wide.hits[0].doc_id


def test_restore_after_retract_rescores_restored_doc_once(app):
    manager = app.state.manager
    cache = manager.search_cache
    q = "VPN 拨号失败 UDP 端口 证书"

    manager.search(q, 5)
    manager.store.retract("runbook-vpn")
    mid = _counters(manager)["doc_scores_computed"]

    restored = manager.store.restore("runbook-vpn")
    assert restored.status == "active" and restored.revision == 3
    after = _counters(manager)
    # 恢复的手册以新 revision 重新进入索引：相对上一块板只有它是“新增”。
    assert after["doc_scores_computed"] == mid + 1
    snap = manager.serving
    assert len(snap.doc_ids) == 8
    outcome = manager.search(q, 3)
    _assert_hits_match_snapshot(outcome.hits, snap, q, 3)
    assert outcome.hits[0].doc_id == "runbook-vpn"
    assert outcome.hits[0].revision == 3


# ---------------------------------------------------------------------------
# 4. 换编码器：新版本重新编码查询 + 全部手册重新打分
# ---------------------------------------------------------------------------

def test_encoder_switch_reencodes_and_rescores_with_new_version(app, client):
    manager = app.state.manager
    cache = manager.search_cache
    old_snapshot = manager.serving
    assert old_snapshot.encoder.version == "v1"

    manager.search(DB_QUERY, 3)
    c0 = _counters(manager)
    assert c0["query_vector_encodes"] == 1
    assert c0["doc_scores_computed"] == 8

    job = manager.start_upgrade("v2")
    final = wait_for_job(client, job.id, timeout=30)
    assert final["status"] == "succeeded", final.get("error")
    wait_for_upgrade_version(client, "v2")

    new_snapshot = manager.serving
    assert new_snapshot.encoder.version == "v2"
    assert new_snapshot.vectors.shape[1] == 512

    c1 = _counters(manager)
    # 换编码器：查询词用 v2 重新编码一次；8 篇手册用 v2 向量全部重打分。
    assert c1["query_vector_encodes"] == 2
    assert c1["doc_scores_computed"] == 16
    assert c1["board_builds_full"] >= 2

    # 同一词在 v2 下换 top_k 继续复用 v2 板，计数不再增长。
    out3 = manager.search(DB_QUERY, 3)
    out10 = manager.search(DB_QUERY, 10)
    c2 = _counters(manager)
    assert c2["query_vector_encodes"] == 2
    assert c2["doc_scores_computed"] == 16
    assert out3.encoder_version == "v2" and out3.dim == 512
    _assert_hits_match_snapshot(out10.hits, new_snapshot, DB_QUERY, 10)
    assert out3.hits[0].doc_id == "runbook-db-slow"

    # 缓存条目同时持有 v1 / v2 两套查询向量，键含权重指纹，互不串用。
    term = cache._terms[DB_QUERY]
    assert term.query_vectors[f"v1:{old_snapshot.encoder.weight_fingerprint}"].shape == (256,)
    assert term.query_vectors[f"v2:{new_snapshot.encoder.weight_fingerprint}"].shape == (512,)

    # 旧 v1 快照（被在途查询钉住的那一代）仍可按原分数完整服务。
    old_ref = old_snapshot.search(DB_QUERY, 5)
    assert old_ref[0].doc_id == "runbook-db-slow"
    old_board_result = cache.search(old_snapshot, DB_QUERY, 5)
    _assert_hits_match_snapshot(old_board_result.hits, old_snapshot, DB_QUERY, 5)


# ---------------------------------------------------------------------------
# 5. 重建失败：serving 指针不变，缓存分数原样复用；重试成功后才换版重算
# ---------------------------------------------------------------------------

def test_failed_rebuild_reuses_serving_scores_then_retry_rescores(app, client):
    manager = app.state.manager
    cache = manager.search_cache

    before = manager.search(BACKUP_QUERY, 5)
    before_pairs = [(h.doc_id, h.score, h.revision) for h in before.hits]
    old_snapshot_id = manager.serving.snapshot_id
    c_before = _counters(manager)

    configure_controls(client, fail_mode="fail_next", fail_point="encode")
    job = client.post("/admin/upgrade", json={"target": "v2"}).json()
    failed = wait_for_job(client, job["id"], timeout=20)
    assert failed["status"] == "failed"
    assert "注入故障" in (failed.get("error") or "")

    # 失败不切换指针：仍是同一 v1 快照；缓存计数没有因失败重建而增加。
    assert manager.serving.snapshot_id == old_snapshot_id
    assert manager.serving.encoder.version == "v1"
    c_failed = _counters(manager)
    assert c_failed["query_vector_encodes"] == c_before["query_vector_encodes"]
    assert c_failed["doc_scores_computed"] == c_before["doc_scores_computed"]

    # 失败后的查询逐分复用缓存板，与失败前完全一致。
    after = manager.search(BACKUP_QUERY, 5)
    assert [(h.doc_id, h.score, h.revision) for h in after.hits] == before_pairs

    # 解除故障（fail_next 已自动解除）后重试成功 -> v2 重新编码打分。
    retry = client.post("/admin/upgrade/retry")
    assert retry.status_code == 202
    retry_job = retry.json()
    ok = wait_for_job(client, retry_job["id"], timeout=30)
    assert ok["status"] == "succeeded", ok.get("error")
    wait_for_upgrade_version(client, "v2")

    c_ok = _counters(manager)
    assert c_ok["query_vector_encodes"] == c_failed["query_vector_encodes"] + 1
    assert c_ok["doc_scores_computed"] == c_failed["doc_scores_computed"] + 8
    result = manager.search(BACKUP_QUERY, 5)
    assert result.encoder_version == "v2" and result.dim == 512
    assert result.hits[0].doc_id == "runbook-backup"


# ---------------------------------------------------------------------------
# 6. 快照钉住：缓存推进后，钉住旧快照的查询仍拿回旧快照的标题/修订/分数
# ---------------------------------------------------------------------------

def test_cache_serves_pinned_old_snapshot_after_cache_advanced(app):
    manager = app.state.manager
    cache = manager.search_cache
    q = ONCALL_QUERY

    s0 = manager.serving
    manager.search(q, 5)  # 预热 s0 板

    marker_body = SEED_DOCS[6].body + "\n【快照钉住自测】PIN-SNAPSHOT-7788 赵磊。"
    edited = manager.store.edit("runbook-alert-oncall", body=marker_body)
    s1 = manager.serving
    assert s1 is not s0 and s1.revisions["runbook-alert-oncall"] == edited.revision == 2

    # 缓存当前板已推进到 s1；但一个在更新前钉住 s0 的查询走到缓存时，
    # 必须得到 s0 的结果（该手册 revision 仍为 1、旧标题同源）。
    old_result = cache.search(s0, q, 5)
    _assert_hits_match_snapshot(old_result.hits, s0, q, 5)
    old_alert = next(h for h in old_result.hits if h.doc_id == "runbook-alert-oncall")
    assert old_alert.revision == 1
    assert old_alert.title == s0.titles["runbook-alert-oncall"]

    # 后续新查询使用当前 s1：revision=2，且与 s1 直接检索一致。
    new_result = manager.search(q, 5)
    assert new_result.snapshot.snapshot_id == s1.snapshot_id
    _assert_hits_match_snapshot(new_result.hits, s1, q, 5)
    new_alert = next(h for h in new_result.hits if h.doc_id == "runbook-alert-oncall")
    assert new_alert.revision == 2
    assert new_alert.title == s1.titles["runbook-alert-oncall"] == "告警值班升级流程"


def test_concurrent_cached_searches_always_match_their_pinned_snapshot(app):
    """并发查询 + 改稿 + v2 切换：每次缓存结果都必须等于其钉住快照的现算。"""
    manager = app.state.manager
    controls = app.state.controls
    queries = [
        "磁盘使用率超过90%怎么处理",
        DB_QUERY,
        "VPN 拨号失败 UDP 端口 证书",
        BACKUP_QUERY,
        ONCALL_QUERY,
        CERT_QUERY,
        "Pod 反复重启 健康检查配置错误",
        "CPU 使用率持续超过95% top 进程",
    ]

    errors: list[Exception] = []
    observed_versions: set[str] = set()
    stop = threading.Event()
    lock = threading.Lock()

    def searcher(worker_id: int) -> None:
        i = 0
        while not stop.is_set():
            q = queries[(worker_id + i) % len(queries)]
            try:
                outcome = manager.search(q, 5)
                # 强不变量：缓存路径结果 == 该次查询钉住快照的直接检索。
                _assert_hits_match_snapshot(outcome.hits, outcome.snapshot, q, 5, tol=1e-9)
                assert outcome.snapshot.encoder.version == outcome.encoder_version
                with lock:
                    observed_versions.add(outcome.encoder_version)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)
            i += 1

    def mutator() -> None:
        i = 0
        while not stop.is_set():
            manager.store.edit(
                "runbook-disk-full",
                body=SEED_DOCS[0].body + f"\n并发缓存压测标记 CACHE-CHURN-{i} 磁盘清理。",
            )
            i += 1
            time.sleep(0.01)

    # 在最终闸门暂停，制造 v1/v2 两代快照交叠窗口。
    controls.configure(pause_at="finalize")
    job = manager.start_upgrade("v2")
    assert controls.pause_reached_event.wait(timeout=10)

    threads = [threading.Thread(target=searcher, args=(w,), daemon=True) for w in range(8)]
    mut = threading.Thread(target=mutator, daemon=True)
    for t in threads:
        t.start()
    mut.start()
    time.sleep(0.25)  # 一批查询稳定落在旧 v1 快照上
    controls.release_pause()

    deadline = time.time() + 30
    while time.time() < deadline:
        if manager.get_job(job.id).status in ("succeeded", "failed"):
            break
        time.sleep(0.02)
    assert manager.get_job(job.id).status == "succeeded"

    time.sleep(0.25)  # 切换后继续压，覆盖 v2 增量快照
    stop.set()
    for t in threads:
        t.join(timeout=5)
    mut.join(timeout=5)

    assert errors == [], errors[:3]
    assert {"v1", "v2"} <= observed_versions, observed_versions
    assert manager.search_cache.stats_dict()["term_count"] <= 32


# ---------------------------------------------------------------------------
# 7. HTTP 契约：响应格式不变 + 缓存观测端点
# ---------------------------------------------------------------------------

def test_search_response_shape_unchanged_and_cache_endpoint(client):
    q = "磁盘使用率超过90%怎么处理"
    r1 = client.post("/api/search", json={"query": q, "top_k": 3})
    assert r1.status_code == 200
    body1 = r1.json()
    assert set(body1.keys()) == {
        "query", "top_k", "total", "results",
        "encoder_version", "encoder_dim", "snapshot_id", "took_ms",
    }
    assert set(body1["results"][0].keys()) == {"doc_id", "title", "score", "revision"}

    # 同词换 top_k=10：前 3 条（含 6 位小数分数）完全一致。
    r2 = client.post("/api/search", json={"query": q, "top_k": 10})
    body2 = r2.json()
    assert body2["top_k"] == 10 and body2["total"] == 8
    assert [h["doc_id"] for h in body2["results"][:3]] == [h["doc_id"] for h in body1["results"]]
    assert [h["score"] for h in body2["results"][:3]] == [h["score"] for h in body1["results"]]
    assert body2["encoder_version"] == body1["encoder_version"] == "v1"
    assert body2["snapshot_id"] == body1["snapshot_id"]

    stats = client.get("/admin/search/cache")
    assert stats.status_code == 200
    data = stats.json()
    assert data["max_terms"] == 32
    assert data["term_count"] == 1
    assert data["terms"][0]["query"] == q
    assert data["counters"]["query_vector_encodes"] == 1
    assert data["counters"]["doc_scores_computed"] == 8

    cleared = client.post("/admin/search/cache/clear")
    assert cleared.status_code == 200
    assert cleared.json()["term_count"] == 0
    assert cleared.json()["counters"]["search_calls"] == 0


def test_http_edit_before_after_search_and_cache_counters(client):
    """改稿前后通过 HTTP 复现值班台场景：同一词、改一篇、只补算一篇。"""
    q = DB_QUERY
    before = client.post("/api/search", json={"query": q, "top_k": 3}).json()
    assert before["results"][0]["doc_id"] == "runbook-db-slow"
    before_top_score = before["results"][0]["score"]

    c0 = client.get("/admin/search/cache").json()["counters"]
    assert c0["doc_scores_computed"] == 8

    doc = client.get("/api/docs/runbook-db-slow").json()
    edited = client.put(
        "/api/docs/runbook-db-slow",
        json={"body": doc["body"] + "\n【HTTP 改稿前后示例标记】CACHE-HTTP-BEFORE-AFTER。"},
    )
    assert edited.status_code == 200 and edited.json()["revision"] == 2

    c1 = client.get("/admin/search/cache").json()["counters"]
    assert c1["doc_scores_computed"] == c0["doc_scores_computed"] + 1

    after = client.post("/api/search", json={"query": q, "top_k": 3}).json()
    assert after["results"][0]["doc_id"] == "runbook-db-slow"
    assert after["results"][0]["revision"] == 2
    # 追加了与查询高度相关的正文标记后，首条分数应发生变化（证明用的是新分数）。
    assert after["results"][0]["score"] != before_top_score

    # 撤稿一篇后，同词族查询的结果总数按剩余手册补位。
    retract = client.post("/api/docs/runbook-cert-expiry/retract")
    assert retract.status_code == 200
    cert_resp = client.post(
        "/api/search", json={"query": CERT_QUERY, "top_k": 20}
    ).json()
    assert cert_resp["total"] == 7
    assert all(h["doc_id"] != "runbook-cert-expiry" for h in cert_resp["results"])
