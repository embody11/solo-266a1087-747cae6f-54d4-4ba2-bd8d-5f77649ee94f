"""升级管理器：后台重建、追平、一致性闸门与原子切换。

协议（与需求逐条对应）
----------------------
1. 服务启动即用 ``v1`` 编码器对内置手册构建**当前在线快照** ``serving``，
   查询只读取该不可变快照并在整个查询期间持有引用。
2. ``start_upgrade(target)`` 创建任务并在守护线程中运行：
   a. 用目标版本编码器，从发起时刻的 StoreView 构建候选索引；
   b. 进入 reconcile 循环：反复读取最新 StoreView，对 revision / 指纹
      变化的文档重新编码，把已撤稿文档从候选中移除；
   c. 每轮结束尝试**一致性闸门**：持有文档库提交锁，在同一临界区内
      比对候选清单与最新已提交视图——只有“所有在用手册均按最新正文
      编码、所有撤稿均已移出”时，才在同一把索引指针锁内把 serving
      原子替换为候选快照。
3. 重建期间文档的改稿 / 撤稿照常提交；Store 的监听器把每条提交以
   revision 守卫的增量方式应用到**当前 serving 快照**（重建前是 v1，
   切换后是 v2），所以任何时刻的新查询都反映已提交变动。
4. 切换瞬间若有一条变更事件已提交但增量回调尚未执行：闸门保证候选
   已包含该 revision；回调随后对新快照做幂等应用时会被 revision 守卫
   跳过；若回调先于切换执行，则作用在旧快照上，切换后由候选接管，
   二者都不会丢更新。
5. 重建任一步骤失败（含控制面注入）→ 任务标记 failed，``serving``
   指针从未被替换，旧版继续服务；运维可再次调用升级 / 重试。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from .controls import RebuildControls, RebuildInjectedError
from .config import settings
from .encoders import EncoderRegistry, UnknownEncoderError
from .index import IndexSnapshot, RebuildCandidate
from .jobs import JOB_SUCCEEDED, RebuildJob, UpgradeInProgress
from .search_cache import SearchScoreCache
from .store import DocumentStore, MutationEvent

logger = logging.getLogger("manual_search.manager")

# 追平 / 闸门循环的兜底时限，避免在持续写入下无限循环。
CUTOVER_DEADLINE_S = 120.0
MAX_JOBS_HISTORY = 50


@dataclass
class SearchOutcome:
    """一次查询的完整结果，携带本次查询实际钉住的快照。"""

    query: str
    hits: list
    snapshot: IndexSnapshot
    took_ms: float
    #: 缓存命中 / 补算计数（仅进程内观测，不进入 HTTP 响应）。
    cache_info: dict | None = None

    @property
    def encoder_version(self) -> str:
        return self.snapshot.encoder.version

    @property
    def dim(self) -> int:
        return self.snapshot.encoder.dim


class UpgradeManager:
    def __init__(
        self,
        store: DocumentStore,
        registry: EncoderRegistry,
        controls: RebuildControls | None = None,
    ) -> None:
        self.store = store
        self.registry = registry
        self.controls = controls or RebuildControls()

        self._serving_lock = threading.RLock()
        view = store.snapshot()
        initial_encoder = registry.get("v1")
        self._serving: IndexSnapshot = IndexSnapshot.from_view(initial_encoder, view)

        self._job_lock = threading.Lock()
        self._jobs: list[RebuildJob] = []
        self._latest_job: RebuildJob | None = None

        # /api/search 搜索词缓存：LRU 最多 32 个词，复用查询向量与全量
        # 手册分数；快照推进后只对新增/改动手册补算（见 search_cache.py）。
        self.search_cache = SearchScoreCache(max_terms=settings.search_cache_max_terms)
        # 简短别名，方便测试 / 运维脚本直接访问。
        self._cache = self.search_cache

        # 文档提交 -> 当前在线索引的增量维护。
        store.add_listener(self._on_store_event)

    # -- 查询路径 -----------------------------------------------------------

    @property
    def serving(self) -> IndexSnapshot:
        # 指针赋值在 CPython 下原子；这里不加锁读取也安全，且查询需要
        # 尽快拿到不可变快照引用。
        return self._serving

    def search(self, query: str, top_k: int = 5) -> SearchOutcome:
        started = time.perf_counter()
        snapshot = self._serving  # 关键：整次查询钉住同一份快照
        cached = self.search_cache.search(snapshot, query, top_k)
        took_ms = (time.perf_counter() - started) * 1000.0
        return SearchOutcome(
            query=query,
            hits=cached.hits,
            snapshot=snapshot,
            took_ms=took_ms,
            cache_info={
                "term_existed": cached.term_existed,
                "query_encoded": cached.query_encoded,
                "board_hit": cached.board_hit,
                "docs_computed": cached.docs_computed,
                "docs_reused": cached.docs_reused,
            },
        )

    def status(self) -> dict:
        snap = self._serving
        with self._job_lock:
            latest = self._latest_job.as_dict() if self._latest_job is not None else None
            jobs = [j.as_dict(log_limit=10) for j in self._jobs[-10:]]
        return {
            "current": snap.summary(),
            "available_versions": self.registry.versions(),
            "latest_job": latest,
            "recent_jobs": jobs,
            "controls": self.controls.status(),
        }

    # -- 写事件 -> 在线快照增量 ----------------------------------------------

    def _on_store_event(self, event: MutationEvent) -> None:
        with self._serving_lock:
            current = self._serving
            updated = current.apply_event(event)
            changed = updated is not current
            if changed:
                self._serving = updated

        if changed:
            # 指针已推进到新快照：为缓存中仍保留的搜索词增量补算分数
            # （只算新增 / 改动手册；撤稿仅移除）。缓存故障不得影响写路径。
            try:
                self.search_cache.on_snapshot_published(current, updated)
            except Exception:  # noqa: BLE001
                logger.exception("搜索缓存增量更新失败 seq=%s", event.seq)

    # -- 升级发起 -----------------------------------------------------------

    def start_upgrade(self, target_version: str) -> RebuildJob:
        # 先校验版本，非法目标直接 400，不产生任务。
        encoder = self.registry.get(target_version)  # raises UnknownEncoderError
        with self._job_lock:
            if self._latest_job is not None and self._latest_job.status == "running":
                raise UpgradeInProgress(
                    f"升级任务 {self._latest_job.id}（目标 {self._latest_job.target_version}）"
                    f"正在运行（phase={self._latest_job.phase}）"
                )
            attempt = sum(1 for j in self._jobs if j.target_version == target_version) + 1
            job = RebuildJob(target_version=encoder.version, attempt=attempt)
            self._jobs.append(job)
            if len(self._jobs) > MAX_JOBS_HISTORY:
                del self._jobs[: len(self._jobs) - MAX_JOBS_HISTORY]
            self._latest_job = job

        thread = threading.Thread(
            target=self._run_rebuild,
            args=(job,),
            name=f"rebuild-{job.id}",
            daemon=True,
        )
        thread.start()
        logger.info("已发起升级任务 %s -> %s（attempt=%s）", job.id, target_version, attempt)
        return job

    def retry_latest(self) -> RebuildJob:
        with self._job_lock:
            target = self._latest_job.target_version if self._latest_job is not None else "v2"
        return self.start_upgrade(target)

    def get_job(self, job_id: str) -> RebuildJob | None:
        with self._job_lock:
            return next((j for j in self._jobs if j.id == job_id), None)

    def reset(self) -> dict:
        """恢复到内置种子状态并把在线版本重置为 v1（演示/测试重复运行）。"""
        with self._job_lock:
            if self._latest_job is not None and self._latest_job.status == "running":
                raise UpgradeInProgress("重建任务运行中，不能 reset；请等待任务结束")
        self.store.reset(self._seed_docs())
        self.controls.reset()
        with self._serving_lock:
            self._serving = IndexSnapshot.from_view(
                self.registry.get("v1"), self.store.snapshot()
            )
        # 文档库回到种子状态，搜索词缓存及其计数一并清空。
        self.search_cache.clear()
        with self._job_lock:
            self._jobs.clear()
            self._latest_job = None
        logger.info("服务状态已 reset：文档库恢复内置样例，在线版本 v1")
        return self.status()

    @staticmethod
    def _seed_docs():
        from .seed import SEED_DOCS

        return SEED_DOCS

    # -- 后台重建 -----------------------------------------------------------

    def _run_rebuild(self, job: RebuildJob) -> None:
        try:
            encoder = self.registry.get(job.target_version)
            job.log(
                "start",
                f"开始重建：目标编码器 {encoder.version}（dim={encoder.dim}），"
                f"尝试第 {job.attempt} 次",
                encoder_fingerprint=encoder.weight_fingerprint,
            )

            # 1) 从发起时刻的一致性视图构建候选（冻结视图，不受后续修改影响）。
            view0 = self.store.snapshot()
            active_total = sum(1 for d in view0.docs if d.status == "active")
            job.set_progress(active_docs_total=active_total)
            job.phase = "building"
            candidate = RebuildCandidate(encoder)

            encoded = 0
            for doc in sorted(view0.docs, key=lambda d: d.id):
                if doc.status != "active":
                    continue
                self.controls.before_doc_encode(encoded, doc.id)  # 延迟/故障/暂停钩子
                vector = encoder.encode_document(doc.title, doc.body)
                candidate.upsert(doc, vector)
                encoded += 1
                job.set_progress(encoded_docs=encoded)
            candidate.watermark_seq = view0.seq
            job.log(
                "built",
                f"首轮构建完成：编码 {encoded} 篇 active 手册，"
                f"视图序号 seq={view0.seq}；撤稿文档本就不在候选中",
                encoded=encoded,
                seq=view0.seq,
            )

            # 2) 追平循环 + 一致性闸门，直到候选与最新已提交状态完全一致并切换。
            job.phase = "catching_up"
            deadline = time.monotonic() + CUTOVER_DEADLINE_S
            rounds = 0
            while True:
                rounds += 1
                job.set_progress(rounds=rounds)
                view = self.store.snapshot()
                changes = 0
                removed = 0

                for doc in sorted(view.docs, key=lambda d: d.id):
                    if doc.status == "retracted":
                        if candidate.has(doc.id):
                            candidate.remove(doc.id)
                            removed += 1
                            changes += 1
                            job.log("reconcile-remove", f"撤稿已移出候选索引：{doc.id}（revision={doc.revision}）")
                        continue

                    if candidate.is_current(doc):
                        continue

                    # 新文档或 revision/正文指纹变化 -> 用目标版本重新编码。
                    self.controls.before_doc_encode(encoded, doc.id)
                    vector = encoder.encode_document(doc.title, doc.body)
                    candidate.upsert(doc, vector)
                    encoded += 1
                    changes += 1
                    job.set_progress(encoded_docs=encoded)
                    job.log(
                        "reconcile-encode",
                        f"按最新正文编码：{doc.id}（revision={doc.revision}）",
                        doc_id=doc.id,
                        revision=doc.revision,
                    )

                candidate.watermark_seq = view.seq
                if changes:
                    job.log(
                        "reconcile",
                        f"第 {rounds} 轮追平：重新编码 {changes - removed} 篇，移除撤稿 {removed} 篇，"
                        f"当前 seq={view.seq}",
                        changes=changes,
                        removed=removed,
                        seq=view.seq,
                    )

                # 3) 原子闸门：校验 + 切换在文档库提交锁内完成。
                if self._try_cutover(job, candidate):
                    job.finish(JOB_SUCCEEDED)
                    job.log(
                        "cutover-done",
                        f"新版 {encoder.version} 已接管查询：snapshot={job.cutover_snapshot_id}，"
                        f"切换序号 seq={job.cutover_seq}，共 {rounds} 轮追平",
                    )
                    logger.info(
                        "升级完成 job=%s %s -> %s snapshot=%s",
                        job.id, job.old_version, job.new_version, job.cutover_snapshot_id,
                    )
                    return

                if time.monotonic() > deadline:
                    raise RuntimeError(
                        f"重建在 {CUTOVER_DEADLINE_S:.0f}s 内未能追平持续提交的变更，"
                        "放弃本次切换，旧版继续服务，可重试"
                    )

        except RebuildInjectedError as exc:
            self._fail_job(job, str(exc))
        except UnknownEncoderError as exc:
            self._fail_job(job, f"编码器不可用：{exc}")
        except Exception as exc:  # noqa: BLE001 - 任何重建异常都必须落到 failed 且不触碰 serving
            logger.exception("重建任务 %s 失败", job.id)
            self._fail_job(job, f"{type(exc).__name__}: {exc}")

    def _fail_job(self, job: RebuildJob, error: str) -> None:
        job.finish("failed", error=error)
        job.log("failed", f"重建失败，继续使用旧版 {self._serving.encoder.version}：{error}")
        logger.warning("升级任务 %s 失败：%s；在线版本仍为 %s", job.id, error, self._serving.encoder.version)

    def _try_cutover(self, job: RebuildJob, candidate: RebuildCandidate) -> bool:
        """返回 True 表示已切换；False 表示候选落后，需要再追平一轮。"""
        # 切换前故障点 / 暂停点（不在任何锁内，暂停不会阻塞文档提交）。
        self.controls.before_finalize()

        old_snapshot: IndexSnapshot | None = None
        new_snapshot: IndexSnapshot | None = None
        with self.store.lock:
            # RLock 可重入：snapshot() 会再次获取同一把锁。
            view = self.store.snapshot()
            if not candidate.matches_view(view):
                job.log(
                    "gate-stale",
                    f"一致性闸门未通过：候选与 seq={view.seq} 的已提交状态不一致，"
                    "继续追平后重试切换",
                )
                return False

            new_snapshot = candidate.to_snapshot(watermark_seq=view.seq)
            with self._serving_lock:
                old_snapshot = self._serving
                self._serving = new_snapshot

        # 指针已原子切换。锁外推进搜索缓存：换编码器时为每个缓存词用新版
        # 重新编码并对全部手册打分；同编码器则只补算新增/改动手册。
        # 此调用失败不影响切换结果与在线服务（查询路径还有懒构建兜底）。
        try:
            self.search_cache.on_snapshot_published(old_snapshot, new_snapshot)
        except Exception:  # noqa: BLE001
            logger.exception("切换后搜索缓存推进失败 job=%s", job.id)

        job.set_progress(
            cutover_seq=view.seq,
            old_version=old_snapshot.encoder.version,
            new_version=new_snapshot.encoder.version,
            cutover_snapshot_id=new_snapshot.snapshot_id,
        )
        job.log(
            "cutover",
            f"一致性闸门通过（seq={view.seq}，active={len(new_snapshot.doc_ids)}）："
            f"查询指针 {old_snapshot.encoder.version}/{old_snapshot.snapshot_id} -> "
            f"{new_snapshot.encoder.version}/{new_snapshot.snapshot_id}",
        )
        return True
