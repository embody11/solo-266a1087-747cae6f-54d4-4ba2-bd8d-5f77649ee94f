"""索引快照与重建候选。

一致性模型（核心）
------------------
``IndexSnapshot`` 是**不可变**的一次发布物：它同时绑定了
* 一个编码器（``encoder``，含版本与冻结权重）；
* 一组与该编码器同维度的手册向量矩阵 ``vectors``；
* 每篇文档编码时的 revision / 正文指纹。

查询路径只从 ``UpgradeManager`` 取一次快照引用并在整个查询期间持有，
因此“编码搜索词”和“比对手册向量”必然使用同一版本编码器与同一份索引；
即使查询途中发生版本切换，旧快照仍被本次查询完整持有、不受影响。

文档提交后的增量更新不是原地改数组，而是基于事件生成**新快照**再原子
替换指针（revision 守卫保证重复事件幂等）。
"""

from __future__ import annotations

import hashlib
import time
import uuid
from dataclasses import dataclass, field

import numpy as np

from .encoders import FixedWeightEncoder, stable_hash_int
from .store import Doc, MutationEvent, StoreView, STATUS_ACTIVE, STATUS_RETRACTED


def content_fingerprint(doc: Doc) -> str:
    """正文/标题/状态的确定性指纹，用于重建时判断是否需要重新编码。"""
    payload = f"{doc.status}\x1f{doc.title}\x1f{doc.body}".encode("utf-8")
    return hashlib.blake2b(payload, digest_size=16).hexdigest()


def new_snapshot_id() -> str:
    return f"snap-{uuid.uuid4().hex[:12]}"


@dataclass(frozen=True)
class IndexHit:
    doc_id: str
    title: str
    score: float
    revision: int


class IndexSnapshot:
    """一份可服务的、与单一编码器版本绑定的不可变索引。"""

    def __init__(
        self,
        *,
        encoder: FixedWeightEncoder,
        doc_ids: tuple[str, ...],
        titles: dict[str, str],
        vectors: np.ndarray,
        revisions: dict[str, int],
        hashes: dict[str, str],
        watermark_seq: int,
        snapshot_id: str | None = None,
        built_at: float | None = None,
    ) -> None:
        if vectors.shape != (len(doc_ids), encoder.dim):
            raise ValueError(
                f"索引向量形状 {vectors.shape} 与编码器维度 {encoder.dim} / "
                f"文档数 {len(doc_ids)} 不一致"
            )
        self.encoder = encoder
        self.doc_ids = doc_ids
        self.titles = dict(titles)
        self.vectors = vectors
        self.revisions = dict(revisions)
        self.hashes = dict(hashes)
        self.watermark_seq = watermark_seq
        self.snapshot_id = snapshot_id or new_snapshot_id()
        self.built_at = built_at or time.time()

    # -- 构造 ---------------------------------------------------------------

    @classmethod
    def from_view(
        cls,
        encoder: FixedWeightEncoder,
        view: StoreView,
        *,
        snapshot_id: str | None = None,
    ) -> "IndexSnapshot":
        """用某一 StoreView 中全部 active 文档构建完整索引（启动 / 重置用）。"""
        active = sorted((d for d in view.docs if d.status == STATUS_ACTIVE), key=lambda d: d.id)
        doc_ids = tuple(d.id for d in active)
        titles = {d.id: d.title for d in active}
        revisions = {d.id: d.revision for d in active}
        hashes = {d.id: content_fingerprint(d) for d in active}
        if active:
            vectors = np.stack([encoder.encode_document(d.title, d.body) for d in active])
        else:
            vectors = np.zeros((0, encoder.dim), dtype=np.float64)
        return cls(
            encoder=encoder,
            doc_ids=doc_ids,
            titles=titles,
            vectors=vectors,
            revisions=revisions,
            hashes=hashes,
            watermark_seq=view.seq,
            snapshot_id=snapshot_id,
        )

    # -- 查询（全程使用 self.encoder + self.vectors）-------------------------

    def search(self, query: str, top_k: int = 5) -> list[IndexHit]:
        if not self.doc_ids:
            return []
        query_vector = self.encoder.encode(query)
        scores = self.vectors @ query_vector
        k = min(max(top_k, 1), len(self.doc_ids))
        # stable 排序保证相同分数时顺序确定。
        order = np.argsort(-scores, kind="stable")[:k]
        hits: list[IndexHit] = []
        for i in order:
            doc_id = self.doc_ids[int(i)]
            hits.append(
                IndexHit(
                    doc_id=doc_id,
                    title=self.titles[doc_id],
                    score=float(scores[int(i)]),
                    revision=self.revisions[doc_id],
                )
            )
        return hits

    # -- 增量事件 -> 新快照（revision 守卫，幂等）---------------------------

    def apply_event(self, event: MutationEvent) -> "IndexSnapshot":
        doc = event.doc
        current_rev = self.revisions.get(doc.id, 0)
        if doc.revision <= current_rev and doc.id in self.revisions:
            # 该版本已经在本快照中（例如切换后迟到的同一条增量事件）。
            return self

        vec_by_id: dict[str, np.ndarray] = {
            doc_id: self.vectors[i] for i, doc_id in enumerate(self.doc_ids)
        }
        titles = dict(self.titles)
        revisions = dict(self.revisions)
        hashes = dict(self.hashes)

        if doc.status == STATUS_RETRACTED:
            if doc.id not in vec_by_id:
                return self
            vec_by_id.pop(doc.id, None)
            titles.pop(doc.id, None)
            revisions.pop(doc.id, None)
            hashes.pop(doc.id, None)
        else:
            vec_by_id[doc.id] = self.encoder.encode_document(doc.title, doc.body)
            titles[doc.id] = doc.title
            revisions[doc.id] = doc.revision
            hashes[doc.id] = content_fingerprint(doc)

        ordered_ids = tuple(sorted(vec_by_id))
        vectors = (
            np.stack([vec_by_id[doc_id] for doc_id in ordered_ids])
            if ordered_ids
            else np.zeros((0, self.encoder.dim), dtype=np.float64)
        )
        return IndexSnapshot(
            encoder=self.encoder,
            doc_ids=ordered_ids,
            titles=titles,
            vectors=vectors,
            revisions=revisions,
            hashes=hashes,
            watermark_seq=max(self.watermark_seq, event.seq),
        )

    def summary(self) -> dict:
        return {
            "snapshot_id": self.snapshot_id,
            "encoder_version": self.encoder.version,
            "dim": self.encoder.dim,
            "doc_count": len(self.doc_ids),
            "watermark_seq": self.watermark_seq,
            "built_at": self.built_at,
        }


@dataclass
class CandidateEntry:
    doc: Doc
    vector: np.ndarray
    content_hash: str


class RebuildCandidate:
    """后台重建中的候选索引（可变），最终通过一致性闸门后发布为快照。"""

    def __init__(self, encoder: FixedWeightEncoder) -> None:
        self.encoder = encoder
        self.entries: dict[str, CandidateEntry] = {}
        self.watermark_seq = 0
        self.encoded_count = 0

    def upsert(self, doc: Doc, vector: np.ndarray) -> None:
        self.entries[doc.id] = CandidateEntry(
            doc=doc, vector=vector, content_hash=content_fingerprint(doc)
        )

    def remove(self, doc_id: str) -> None:
        self.entries.pop(doc_id, None)

    def has(self, doc_id: str) -> bool:
        return doc_id in self.entries

    def is_current(self, doc: Doc) -> bool:
        entry = self.entries.get(doc.id)
        return (
            entry is not None
            and entry.doc.revision == doc.revision
            and entry.content_hash == content_fingerprint(doc)
        )

    def matches_view(self, view: StoreView) -> bool:
        """候选是否与视图中的“已提交状态”逐篇一致（含撤稿移除）。"""
        active = [d for d in view.docs if d.status == STATUS_ACTIVE]
        if set(self.entries) != {d.id for d in active}:
            return False
        for doc in active:
            entry = self.entries.get(doc.id)
            if entry is None:
                return False
            if entry.doc.revision != doc.revision:
                return False
            if entry.content_hash != content_fingerprint(doc):
                return False
            if entry.vector.shape != (self.encoder.dim,):
                return False
        return True

    def to_snapshot(self, *, watermark_seq: int) -> IndexSnapshot:
        ordered_ids = tuple(sorted(self.entries))
        if ordered_ids:
            vectors = np.stack([self.entries[doc_id].vector for doc_id in ordered_ids])
        else:
            vectors = np.zeros((0, self.encoder.dim), dtype=np.float64)
        return IndexSnapshot(
            encoder=self.encoder,
            doc_ids=ordered_ids,
            titles={doc_id: self.entries[doc_id].doc.title for doc_id in ordered_ids},
            vectors=vectors,
            revisions={doc_id: self.entries[doc_id].doc.revision for doc_id in ordered_ids},
            hashes={doc_id: self.entries[doc_id].content_hash for doc_id in ordered_ids},
            watermark_seq=watermark_seq,
        )
