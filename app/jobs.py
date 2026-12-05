"""后台升级任务的状态模型与日志。"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

JOB_RUNNING = "running"
JOB_SUCCEEDED = "succeeded"
JOB_FAILED = "failed"


@dataclass
class RebuildJob:
    target_version: str
    attempt: int
    id: str = field(default_factory=lambda: f"job-{uuid.uuid4().hex[:10]}")
    status: str = JOB_RUNNING
    phase: str = "queued"
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    error: str | None = None
    encoded_docs: int = 0
    active_docs_total: int = 0
    rounds: int = 0
    cutover_seq: int | None = None
    old_version: str | None = None
    new_version: str | None = None
    cutover_snapshot_id: str | None = None
    logs: list[dict[str, Any]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def log(self, phase: str, message: str, **extra: Any) -> None:
        entry = {"ts": round(time.time(), 3), "phase": phase, "message": message}
        entry.update(extra)
        with self._lock:
            self.logs.append(entry)
            # 只保留最近 200 条，避免长压测无限增长。
            if len(self.logs) > 200:
                del self.logs[: len(self.logs) - 200]
            self.phase = phase

    def note(self, message: str, **extra: Any) -> None:
        """追加一条日志但不改变任务当前 phase（如运维填写的升级原因）。"""
        entry = {"ts": round(time.time(), 3), "phase": "note", "message": message}
        entry.update(extra)
        with self._lock:
            self.logs.append(entry)
            if len(self.logs) > 200:
                del self.logs[: len(self.logs) - 200]

    def set_progress(self, **kwargs: Any) -> None:
        with self._lock:
            for key, value in kwargs.items():
                setattr(self, key, value)

    def finish(self, status: str, error: str | None = None) -> None:
        with self._lock:
            self.status = status
            self.phase = status
            self.finished_at = time.time()
            if error is not None:
                self.error = error

    def as_dict(self, *, log_limit: int = 50) -> dict[str, Any]:
        with self._lock:
            return {
                "id": self.id,
                "target_version": self.target_version,
                "attempt": self.attempt,
                "status": self.status,
                "phase": self.phase,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "duration_s": round((self.finished_at or time.time()) - self.started_at, 3),
                "error": self.error,
                "encoded_docs": self.encoded_docs,
                "active_docs_total": self.active_docs_total,
                "reconcile_rounds": self.rounds,
                "cutover_seq": self.cutover_seq,
                "old_version": self.old_version,
                "new_version": self.new_version,
                "cutover_snapshot_id": self.cutover_snapshot_id,
                "logs": list(self.logs[-log_limit:]),
            }


class UpgradeInProgress(RuntimeError):
    """已有重建任务在运行，拒绝重复发起。"""


class NoPreviousJob(RuntimeError):
    """没有可重试的历史任务。"""
