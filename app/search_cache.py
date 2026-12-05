"""``/api/search`` 的搜索词缓存：LRU（最多 32 个词）+ 快照增量补算。

需求对应
--------
1. **最多缓存 32 个搜索词**：``SearchScoreCache`` 用 ``OrderedDict`` 做
   LRU，第 33 个不同搜索词进入时淘汰最久未使用的词；``top_k`` 变化
   不会产生新词，只刷新同一词的 LRU 位置。
2. **同一词换 ``top_k`` 复用查询向量与手册分数**：每个词条目按
   编码器键（版本 + 权重指纹）缓存查询向量；每个快照一份**全量**
   手册分数板（``doc_id -> score``），``top_k`` 只做切片与排名，
   不再编码查询、不再计算手册分数。
3. **索引更新后只给新增 / 改动的手册补算分数**：快照切换
   （改稿 / 新建 / 恢复的增量快照，或升级切换的候选快照）后，
   ``on_snapshot_published`` 为仍在缓存中的词推进分数板：
   以同编码器的上一块板为基底，``(revision, 正文指纹)`` 未变的
   手册直接复用旧分数，只对新增 / 改动的手册执行
   ``手册向量 @ 查询向量`` 的点积并计数。
4. **撤稿后按剩余手册排名补位**：撤稿文档在新快照中不存在，
   新分数板只含剩余手册；排名仍用与
   ``IndexSnapshot.search`` 完全相同的 ``-scores`` 稳定排序，
   ``top_k`` 从剩余手册中按名次取满。
5. **打分 / 同分排序 / 响应格式不变**：排名在 ``snapshot.doc_ids``
   顺序上用 ``np.argsort(-score_vec, kind="stable")``，与
   :meth:`app.index.IndexSnapshot.search` 逐行同构；命中的
   ``title`` / ``revision`` 一律取自**本次查询钉住的快照**，
   缓存只提供分数，不提供展示字段。
6. **换编码器后用新版本重新编码和打分**：查询向量与分数板都按
   编码器键隔离；编码器变化时为该词编码新查询向量，并对新快照
   全部手册重新点积（维度不同，旧版分数绝不混用）。
7. **重建失败不触碰缓存**：失败任务不切换 serving 指针，
   ``on_snapshot_published`` 只在指针实际切换 / 增量推进时调用，
   旧快照的分数板继续服务。
8. **在途查询钉住各自快照**：分数板按 ``snapshot_id`` 不可变保存；
   ``search(snapshot, ...)`` 只读取与传入快照同 id 的板，缺失时也
   严格针对该快照构建。即使缓存已被后续更新推进，钉住旧快照的
   查询拿到的仍是旧快照文档集合 / 标题 / 修订号 / 分数。

线程安全：所有缓存状态在一把 ``RLock`` 内维护；分数板一旦发布即
不可变，请求内同步完成排名，返回的是新构造的 ``IndexHit`` 列表。
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field

import numpy as np

from .index import IndexHit, IndexSnapshot

logger_cache = logging.getLogger("manual_search.search_cache")

#: 缓存中最多保留的不同搜索词数量（任务要求 32）。
DEFAULT_MAX_CACHED_QUERIES = 32

#: 每个搜索词保留的分数板数量上限。正常链路每次快照推进新增一块板；
#: 板对象不可变且只在单次同步查询内使用，超出后淘汰最旧的板即可。
MAX_BOARDS_PER_TERM = 16


def encoder_cache_key(encoder) -> str:
    """编码器在缓存中的身份键：版本 + 冻结权重指纹。"""
    return f"{encoder.version}:{encoder.weight_fingerprint}"


@dataclass(frozen=True)
class ScoreBoard:
    """某一搜索词在某一份快照上的全量手册分数（不可变）。"""

    snapshot_id: str
    encoder_key: str
    #: doc_id -> 余弦分数（覆盖该快照的全部 active 手册）
    scores: dict[str, float]
    #: doc_id -> (revision, 正文指纹)，用于判断向量是否可复用
    marks: dict[str, tuple[int, str]]
    #: 构建本板时实际执行点积的手册数（新增/改动/全量）
    computed_docs: int
    #: 直接复用旧板分数的手册数
    reused_docs: int
    built_at: float


@dataclass
class TermCache:
    """一个搜索词的缓存条目：各编码器的查询向量 + 各快照的分数板。"""

    query: str
    access_count: int = 0
    last_used_at: float = 0.0
    query_vectors: dict[str, np.ndarray] = field(default_factory=dict)
    boards: "OrderedDict[str, ScoreBoard]" = field(default_factory=OrderedDict)
    last_board_hit: bool = False
    last_computed_docs: int = 0
    last_reused_docs: int = 0


@dataclass
class CacheSearchResult:
    """一次缓存查询的命中结果与可观测计数（不进入 HTTP 响应体）。"""

    hits: list[IndexHit]
    term_existed: bool
    query_encoded: bool
    board_hit: bool
    docs_computed: int
    docs_reused: int


class SearchScoreCache:
    """搜索词 -> 查询向量 / 快照分数板的 LRU 缓存。"""

    def __init__(
        self,
        max_terms: int = DEFAULT_MAX_CACHED_QUERIES,
        *,
        max_boards_per_term: int = MAX_BOARDS_PER_TERM,
    ) -> None:
        if int(max_terms) < 1:
            raise ValueError("max_terms 必须 >= 1")
        self.max_terms = int(max_terms)
        self.max_boards_per_term = int(max_boards_per_term)
        self._lock = threading.RLock()
        self._terms: "OrderedDict[str, TermCache]" = OrderedDict()

        # -- 累计计数（交付自测用，可经 GET /admin/search/cache 读取） ----
        self.search_calls = 0
        self.term_hits = 0
        self.term_misses = 0
        self.query_vector_encodes = 0
        self.board_hits = 0
        self.board_builds_full = 0
        self.board_builds_incremental = 0
        self.doc_scores_computed = 0
        self.doc_scores_reused = 0
        self.terms_evicted = 0
        self.boards_evicted = 0
        self.snapshot_publishes = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._terms)

    # -- 生命周期 -----------------------------------------------------------

    def clear(self) -> dict:
        """清空全部搜索词与计数（``POST /admin/reset`` 调用）。"""
        with self._lock:
            self._terms.clear()
            self.search_calls = 0
            self.term_hits = 0
            self.term_misses = 0
            self.query_vector_encodes = 0
            self.board_hits = 0
            self.board_builds_full = 0
            self.board_builds_incremental = 0
            self.doc_scores_computed = 0
            self.doc_scores_reused = 0
            self.terms_evicted = 0
            self.boards_evicted = 0
            self.snapshot_publishes = 0
            return self.stats_dict_locked()

    # -- 查询路径 -----------------------------------------------------------

    def search(
        self,
        snapshot: IndexSnapshot,
        query: str,
        top_k: int = 5,
    ) -> CacheSearchResult:
        """针对**本次查询钉住的快照**返回与 ``snapshot.search`` 同序的命中。

        缓存只加速“查询向量编码 + 手册分数点积 + 排名”，展示字段始终
        取自传入快照，因此调用方无需关心缓存推进到了哪一代。
        """
        with self._lock:
            self.search_calls += 1
            term, term_existed = self._touch_term_locked(query)

            # 与 IndexSnapshot.search 的早退保持一致：空索引不编码查询。
            if not snapshot.doc_ids:
                return CacheSearchResult(
                    hits=[],
                    term_existed=term_existed,
                    query_encoded=False,
                    board_hit=False,
                    docs_computed=0,
                    docs_reused=0,
                )

            encoder_key = encoder_cache_key(snapshot.encoder)

            qv, query_encoded = self._query_vector_locked(term, snapshot, query, encoder_key)
            board, board_hit = self._ensure_board_locked(term, snapshot, qv)

            k = min(max(int(top_k), 1), len(snapshot.doc_ids))
            if k == 0:
                return CacheSearchResult(
                    hits=[],
                    term_existed=term_existed,
                    query_encoded=query_encoded,
                    board_hit=board_hit,
                    docs_computed=0,
                    docs_reused=0,
                )

            # 与 IndexSnapshot.search 相同的打分向量排列与 stable 排序。
            score_vec = np.empty(len(snapshot.doc_ids), dtype=np.float64)
            for i, doc_id in enumerate(snapshot.doc_ids):
                score_vec[i] = board.scores[doc_id]
            order = np.argsort(-score_vec, kind="stable")[:k]

            hits: list[IndexHit] = []
            for idx in order:
                i = int(idx)
                doc_id = snapshot.doc_ids[i]
                hits.append(
                    IndexHit(
                        doc_id=doc_id,
                        title=snapshot.titles[doc_id],
                        score=float(score_vec[i]),
                        revision=snapshot.revisions[doc_id],
                    )
                )

            return CacheSearchResult(
                hits=hits,
                term_existed=term_existed,
                query_encoded=query_encoded,
                board_hit=board_hit,
                docs_computed=board.computed_docs if not board_hit else 0,
                docs_reused=board.reused_docs if not board_hit else 0,
            )

    def on_snapshot_published(
        self,
        old_snapshot: IndexSnapshot | None,
        new_snapshot: IndexSnapshot,
    ) -> None:
        """快照指针推进后，为仍在 LRU 中的词增量预热 / 补算新板。

        由管理器在两类切换后调用：
        * 文档提交事件产生的增量快照（同编码器）；
        * 升级一致性闸门通过后的候选快照（可能换编码器）。
        任何异常都不应影响在线服务（调用方再包一层防御）。
        """
        with self._lock:
            self.snapshot_publishes += 1
            for term in list(self._terms.values()):
                encoder_key = encoder_cache_key(new_snapshot.encoder)
                qv, _encoded = self._query_vector_locked(
                    term, new_snapshot, term.query, encoder_key
                )
                base_id: str | None = None
                if old_snapshot is not None and (
                    encoder_cache_key(old_snapshot.encoder) == encoder_key
                ):
                    base_id = old_snapshot.snapshot_id
                self._ensure_board_locked(
                    term, new_snapshot, qv, base_snapshot_id=base_id
                )

    # -- 内部实现（调用时持有 self._lock） ----------------------------------

    def _touch_term_locked(self, query: str) -> tuple[TermCache, bool]:
        term = self._terms.get(query)
        existed = term is not None
        if term is None:
            term = TermCache(query=query)
            self._terms[query] = term
            self.term_misses += 1
        else:
            self.term_hits += 1
        # 刷新 LRU 位置（同词换 top_k 也只算同一个词）。
        self._terms.move_to_end(query)
        term.access_count += 1
        term.last_used_at = time.time()

        while len(self._terms) > self.max_terms:
            evicted_key, _evicted = self._terms.popitem(last=False)
            self.terms_evicted += 1
            logger_cache.debug("LRU 淘汰搜索词 %r", evicted_key)
        return term, existed

    def _query_vector_locked(
        self,
        term: TermCache,
        snapshot: IndexSnapshot,
        query: str,
        encoder_key: str,
    ) -> tuple[np.ndarray, bool]:
        qv = term.query_vectors.get(encoder_key)
        if qv is not None:
            return qv, False
        # 编码器冻结且线程安全；新编码器版本必须重新编码查询词。
        qv = snapshot.encoder.encode(query)
        term.query_vectors[encoder_key] = qv
        self.query_vector_encodes += 1
        return qv, True

    def _board_matches_locked(self, board: ScoreBoard, snapshot: IndexSnapshot) -> bool:
        if board.snapshot_id != snapshot.snapshot_id:
            return False
        if board.encoder_key != encoder_cache_key(snapshot.encoder):
            return False
        if set(board.scores) != set(snapshot.doc_ids):
            return False
        for doc_id in snapshot.doc_ids:
            if board.marks.get(doc_id) != (
                snapshot.revisions[doc_id],
                snapshot.hashes[doc_id],
            ):
                return False
        return True

    def _select_base_board_locked(
        self,
        term: TermCache,
        encoder_key: str,
        base_snapshot_id: str | None,
    ) -> ScoreBoard | None:
        if base_snapshot_id is not None:
            base = term.boards.get(base_snapshot_id)
            if base is not None and base.encoder_key == encoder_key:
                return base
        # 退而求其次：取该编码器最近构建的一块板（可能来自更早 / 更晚的
        # 快照，标记比对仍能保证只复用内容未变的手册分数）。
        for board in reversed(term.boards.values()):
            if board.encoder_key == encoder_key:
                return board
        return None

    def _ensure_board_locked(
        self,
        term: TermCache,
        snapshot: IndexSnapshot,
        query_vector: np.ndarray,
        *,
        base_snapshot_id: str | None = None,
    ) -> tuple[ScoreBoard, bool]:
        """返回 (与 snapshot 一致的分数板, 是否命中已有板)。"""
        existing = term.boards.get(snapshot.snapshot_id)
        if existing is not None and self._board_matches_locked(existing, snapshot):
            term.last_board_hit = True
            term.last_computed_docs = existing.computed_docs
            term.last_reused_docs = existing.reused_docs
            self.board_hits += 1
            return existing, True

        encoder_key = encoder_cache_key(snapshot.encoder)
        base = self._select_base_board_locked(term, encoder_key, base_snapshot_id)

        scores: dict[str, float] = {}
        marks: dict[str, tuple[int, str]] = {}
        compute_indices: list[int] = []

        for i, doc_id in enumerate(snapshot.doc_ids):
            mark = (snapshot.revisions[doc_id], snapshot.hashes[doc_id])
            marks[doc_id] = mark
            if (
                base is not None
                and base.encoder_key == encoder_key
                and base.marks.get(doc_id) == mark
                and doc_id in base.scores
            ):
                # 同编码器、同 revision、同正文指纹 => 手册向量逐字节一致，
                # 查询向量也已复用，分数直接沿用。
                scores[doc_id] = base.scores[doc_id]
            else:
                # 新增 / 改动（或换编码器后的全部）手册：补算点积。
                compute_indices.append(i)

        computed = len(compute_indices)
        if compute_indices:
            idx = np.asarray(compute_indices, dtype=np.intp)
            partial = snapshot.vectors[idx] @ query_vector
            for i, value in zip(compute_indices, partial):
                scores[snapshot.doc_ids[int(i)]] = float(value)

        reused = len(snapshot.doc_ids) - computed
        self.doc_scores_computed += computed
        self.doc_scores_reused += reused
        if base is None:
            self.board_builds_full += 1
        else:
            self.board_builds_incremental += 1

        board = ScoreBoard(
            snapshot_id=snapshot.snapshot_id,
            encoder_key=encoder_key,
            scores=scores,
            marks=marks,
            computed_docs=computed,
            reused_docs=reused,
            built_at=time.time(),
        )
        term.boards[snapshot.snapshot_id] = board
        term.boards.move_to_end(snapshot.snapshot_id)
        while len(term.boards) > self.max_boards_per_term:
            term.boards.popitem(last=False)
            self.boards_evicted += 1

        term.last_board_hit = False
        term.last_computed_docs = computed
        term.last_reused_docs = reused
        return board, False

    # -- 可观测性 -----------------------------------------------------------

    def stats_dict(self) -> dict:
        with self._lock:
            return self.stats_dict_locked()

    def stats_dict_locked(self) -> dict:
        terms = [
            {
                "query": term.query,
                "access_count": term.access_count,
                "last_used_at": round(term.last_used_at, 3),
                "cached_encoder_keys": sorted(term.query_vectors.keys()),
                "query_vector_dims": {
                    key: int(vec.shape[0]) for key, vec in term.query_vectors.items()
                },
                "boards": len(term.boards),
                "last_board_hit": term.last_board_hit,
                "last_build_computed_docs": term.last_computed_docs,
                "last_build_reused_docs": term.last_reused_docs,
            }
            for term in self._terms.values()
        ]
        return {
            "max_terms": self.max_terms,
            "max_boards_per_term": self.max_boards_per_term,
            "term_count": len(self._terms),
            "terms": terms,
            "counters": {
                "search_calls": self.search_calls,
                "term_hits": self.term_hits,
                "term_misses": self.term_misses,
                "query_vector_encodes": self.query_vector_encodes,
                "board_hits": self.board_hits,
                "board_builds_full": self.board_builds_full,
                "board_builds_incremental": self.board_builds_incremental,
                "doc_scores_computed": self.doc_scores_computed,
                "doc_scores_reused": self.doc_scores_reused,
                "terms_evicted": self.terms_evicted,
                "boards_evicted": self.boards_evicted,
                "snapshot_publishes": self.snapshot_publishes,
            },
        }
