"""手册文档库：唯一的事实来源（source of truth）。

* 所有改稿 / 撤稿 / 恢复 / 新建都在这里**同步提交**，立即生效；
* 每篇文档有单调递增的 ``revision``，每次提交还有全局单调的 ``seq``；
* 提交成功后在锁外通知监听器（检索服务据此增量维护“当前在线索引”）；
* ``Doc`` 是不可变 frozen dataclass，``snapshot()`` 返回的视图可安全
  被后台重建线程长时间读取而不受后续修改影响。
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Iterable

from .seed import SeedDoc

logger = logging.getLogger("manual_search.store")

STATUS_ACTIVE = "active"
STATUS_RETRACTED = "retracted"
VALID_STATUSES = (STATUS_ACTIVE, STATUS_RETRACTED)

# 提交事件类型
EVENT_CREATE = "create"
EVENT_EDIT = "edit"
EVENT_RETRACT = "retract"
EVENT_RESTORE = "restore"

Listener = Callable[["MutationEvent"], None]


@dataclass(frozen=True)
class Doc:
    id: str
    title: str
    body: str
    status: str
    revision: int
    created_at: float
    updated_at: float

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "body": self.body,
            "status": self.status,
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class MutationEvent:
    seq: int
    kind: str
    doc: Doc


@dataclass(frozen=True)
class StoreView:
    """某一提交序号上的一致性快照（Doc 本身不可变）。"""

    seq: int
    docs: tuple[Doc, ...]

    def get(self, doc_id: str) -> Doc | None:
        for doc in self.docs:
            if doc.id == doc_id:
                return doc
        return None


class DocumentNotFound(KeyError):
    """文档不存在。"""


class DocumentStore:
    def __init__(self, seed_docs: Iterable[SeedDoc] | None = None, *, time_fn: Callable[[], float] = time.time):
        self._lock = threading.RLock()
        self._time = time_fn
        self._docs: dict[str, Doc] = {}
        self._seq = 0
        self._id_counter = 0
        self._listeners: list[Listener] = []
        if seed_docs is not None:
            self.seed(seed_docs)

    # -- 监听器 -------------------------------------------------------------

    def add_listener(self, listener: Listener) -> None:
        with self._lock:
            self._listeners.append(listener)

    def _emit(self, event: MutationEvent) -> None:
        # 在锁外调用监听器，避免“提交锁 -> 索引锁”之外的反向加锁。
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:  # noqa: BLE001 - 索引增量失败不能回滚已提交的改动
                logger.exception("文档变更监听器处理失败: seq=%s doc=%s", event.seq, event.doc.id)

    # -- 播种 / 重置 --------------------------------------------------------

    def seed(self, seed_docs: Iterable[SeedDoc]) -> None:
        now = self._time()
        with self._lock:
            self._docs.clear()
            self._seq = 0
            self._id_counter = 0
            for seed in seed_docs:
                self._id_counter += 1
                self._docs[seed.id] = Doc(
                    id=seed.id,
                    title=seed.title,
                    body=seed.body,
                    status=STATUS_ACTIVE,
                    revision=1,
                    created_at=now,
                    updated_at=now,
                )

    def reset(self, seed_docs: Iterable[SeedDoc]) -> None:
        """清空并重新播种（演示脚本 / 测试重复运行用）。"""
        self.seed(seed_docs)

    # -- 读取 ---------------------------------------------------------------

    @property
    def lock(self) -> threading.RLock:
        """暴露提交锁，供升级切换协议做“校验 + 切换”原子临界区。"""
        return self._lock

    def snapshot(self) -> StoreView:
        with self._lock:
            return StoreView(seq=self._seq, docs=tuple(self._docs.values()))

    def get(self, doc_id: str) -> Doc | None:
        with self._lock:
            return self._docs.get(doc_id)

    def require(self, doc_id: str) -> Doc:
        doc = self.get(doc_id)
        if doc is None:
            raise DocumentNotFound(doc_id)
        return doc

    def list_docs(self, status: str | None = None) -> list[Doc]:
        with self._lock:
            docs = list(self._docs.values())
        if status in VALID_STATUSES:
            docs = [d for d in docs if d.status == status]
        elif status is not None and status != "all":
            raise ValueError(f"非法 status={status!r}")
        return sorted(docs, key=lambda d: d.id)

    # -- 提交（写路径）-----------------------------------------------------
    # 注意：revision 递增、写入文档、分配全局 seq 必须在同一把锁内完成，
    # 否则并发改同一篇文档会产生重复 revision。事件在锁外发布，避免
    # “提交锁 -> 索引锁”的反向加锁与监听器阻塞提交。

    def _publish(self, doc: Doc, kind: str, *, seq: int) -> MutationEvent:
        event = MutationEvent(seq=seq, kind=kind, doc=doc)
        self._emit(event)
        return event

    def create(self, title: str, body: str) -> Doc:
        with self._lock:
            self._id_counter += 1
            doc_id = f"doc-{self._id_counter:04d}-{uuid.uuid4().hex[:6]}"
            now = self._time()
            doc = Doc(
                id=doc_id,
                title=title.strip(),
                body=body.strip(),
                status=STATUS_ACTIVE,
                revision=1,
                created_at=now,
                updated_at=now,
            )
            self._seq += 1
            self._docs[doc.id] = doc
            seq = self._seq
        self._publish(doc, EVENT_CREATE, seq=seq)
        return doc

    def edit(self, doc_id: str, title: str | None = None, body: str | None = None) -> Doc:
        with self._lock:
            old = self._docs.get(doc_id)
            if old is None:
                raise DocumentNotFound(doc_id)
            doc = Doc(
                id=old.id,
                title=title.strip() if title is not None else old.title,
                body=body.strip() if body is not None else old.body,
                status=old.status,
                revision=old.revision + 1,
                created_at=old.created_at,
                updated_at=self._time(),
            )
            self._seq += 1
            self._docs[doc.id] = doc
            seq = self._seq
        self._publish(doc, EVENT_EDIT, seq=seq)
        return doc

    def set_status(self, doc_id: str, status: str) -> Doc:
        if status not in VALID_STATUSES:
            raise ValueError(f"非法状态 {status!r}")
        with self._lock:
            old = self._docs.get(doc_id)
            if old is None:
                raise DocumentNotFound(doc_id)
            if old.status == status:
                # 幂等：状态未变不推进 revision、不产生提交事件。
                return old
            kind = EVENT_RETRACT if status == STATUS_RETRACTED else EVENT_RESTORE
            doc = Doc(
                id=old.id,
                title=old.title,
                body=old.body,
                status=status,
                revision=old.revision + 1,
                created_at=old.created_at,
                updated_at=self._time(),
            )
            self._seq += 1
            self._docs[doc.id] = doc
            seq = self._seq
        self._publish(doc, kind, seq=seq)
        return doc

    def retract(self, doc_id: str) -> Doc:
        return self.set_status(doc_id, STATUS_RETRACTED)

    def restore(self, doc_id: str) -> Doc:
        return self.set_status(doc_id, STATUS_ACTIVE)
