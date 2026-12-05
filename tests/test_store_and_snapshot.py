"""文档库与不可变快照的单元测试。"""

from __future__ import annotations

import threading

import pytest

from app.index import IndexSnapshot
from app.seed import SEED_DOCS
from app.store import (
    EVENT_CREATE,
    EVENT_EDIT,
    EVENT_RETRACT,
    DocumentNotFound,
    DocumentStore,
)


def test_seed_store_has_eight_active_docs_with_revision_one():
    store = DocumentStore(SEED_DOCS)
    docs = store.list_docs()
    assert len(docs) == 8
    assert all(d.status == "active" and d.revision == 1 for d in docs)
    view = store.snapshot()
    assert view.seq == 0  # 播种不算提交事件


def test_create_edit_retract_restore_bump_revisions_and_seq():
    events = []
    store = DocumentStore(SEED_DOCS)
    store.add_listener(events.append)

    doc = store.create("新手册", "初始正文")
    assert doc.revision == 1
    assert events[-1].kind == EVENT_CREATE and events[-1].seq == 1

    edited = store.edit(doc.id, body="修改后的正文")
    assert edited.revision == 2 and edited.title == "新手册"
    assert events[-1].kind == EVENT_EDIT and events[-1].seq == 2

    retracted = store.retract(doc.id)
    assert retracted.status == "retracted" and retracted.revision == 3
    assert events[-1].kind == EVENT_RETRACT and events[-1].seq == 3

    restored = store.restore(doc.id)
    assert restored.status == "active" and restored.revision == 4

    assert {d.id for d in store.list_docs(status="retracted")} == set()
    store.retract("runbook-vpn")
    assert [d.id for d in store.list_docs(status="retracted")] == ["runbook-vpn"]
    assert len(store.list_docs(status="all")) == 9


def test_edit_missing_doc_raises():
    store = DocumentStore(SEED_DOCS)
    with pytest.raises(DocumentNotFound):
        store.edit("no-such-doc", body="x")
    with pytest.raises(DocumentNotFound):
        store.retract("no-such-doc")


def test_duplicate_retract_is_idempotent_without_revision_bump():
    store = DocumentStore(SEED_DOCS)
    first = store.retract("runbook-vpn")
    second = store.retract("runbook-vpn")
    assert first.revision == second.revision == 2  # 种子 revision=1，撤稿后 2
    assert store.snapshot().seq == 1


def test_snapshot_view_is_a_consistent_frozen_copy():
    store = DocumentStore(SEED_DOCS)
    view = store.snapshot()
    store.edit("runbook-vpn", body="之后的修改")
    # 旧视图仍指向旧的不可变 Doc。
    vpn_in_view = view.get("runbook-vpn")
    assert vpn_in_view is not None and "之后的修改" not in vpn_in_view.body
    assert store.get("runbook-vpn").body == "之后的修改"


def test_index_snapshot_binds_encoder_and_is_immutable_reference():
    from app.encoders import build_default_registry

    registry = build_default_registry(SEED_DOCS)
    store = DocumentStore(SEED_DOCS)
    snap_v1 = IndexSnapshot.from_view(registry.get("v1"), store.snapshot())
    snap_v2 = IndexSnapshot.from_view(registry.get("v2"), store.snapshot())

    assert snap_v1.encoder.version == "v1" and snap_v1.vectors.shape == (8, 256)
    assert snap_v2.encoder.version == "v2" and snap_v2.vectors.shape == (8, 512)

    hits = snap_v1.search("VPN 拨号失败", 3)
    assert hits[0].doc_id == "runbook-vpn"
    assert all(h.revision == 1 for h in hits)


def test_apply_event_is_revision_guarded_and_idempotent():
    from app.encoders import build_default_registry
    from app.store import MutationEvent

    registry = build_default_registry(SEED_DOCS)
    store = DocumentStore(SEED_DOCS)
    events: list[MutationEvent] = []
    store.add_listener(events.append)
    snap = IndexSnapshot.from_view(registry.get("v1"), store.snapshot())

    store.edit("runbook-alert-oncall", body=SEED_DOCS[6].body + " 新增标记 ZX-9001")
    edit_event = events[-1]
    assert edit_event.kind == EVENT_EDIT
    new_snap = snap.apply_event(edit_event)
    assert new_snap is not snap
    assert new_snap.revisions["runbook-alert-oncall"] == 2
    assert new_snap.search("新增标记 ZX-9001")[0].doc_id == "runbook-alert-oncall"

    # 同一条事件再次应用（模拟切换后迟到的回调）必须幂等返回同一快照。
    assert new_snap.apply_event(edit_event) is new_snap

    # 撤稿事件把文档移出索引。
    store.retract("runbook-cert-expiry")
    retract_event = events[-1]
    after_retract = new_snap.apply_event(retract_event)
    assert "runbook-cert-expiry" not in after_retract.doc_ids
    assert after_retract.vectors.shape == (7, 256)
    # 重复撤稿事件（revision 相同）不再变化。
    assert after_retract.apply_event(retract_event) is after_retract


def test_concurrent_commits_are_thread_safe():
    store = DocumentStore(SEED_DOCS)
    errors: list[Exception] = []

    def worker(prefix: str, n: int) -> None:
        try:
            for i in range(n):
                store.create(f"{prefix}-手册-{i}", f"{prefix} 正文内容 {i}")
                store.edit("runbook-disk-full", body=SEED_DOCS[0].body + f" 并发修改 {prefix}-{i}")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(f"t{t}", 20)) for t in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    view = store.snapshot()
    assert len(view.docs) == 8 + 6 * 20
    # 全局序号与提交次数一致：每个 create/edit 各一次提交。
    assert view.seq == 6 * 20 * 2
