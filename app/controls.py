"""重建过程的测试/演示控制面。

生产运行时全部为默认值（不注入故障、不暂停、不延迟）。自测与 API 示例
通过 ``POST /admin/test/controls`` 控制：

* ``fail_mode="fail_next"``：下一次重建在 ``fail_point`` 注入一次失败，
  随后自动恢复为 off —— 用于验证“重建失败继续用旧版、允许重试”；
* ``fail_mode="fail_always"``：每次重建都失败（压测失败路径）；
* ``doc_delay_ms``：每编码一篇手册休眠片刻，拉长重建窗口；
* ``pause_at="encode"`` + ``pause_after_docs=N``：编码完第 N 篇后
  工作线程在闸门处等待 ``release``，保证测试能**确定性地**在重建期间
  执行改稿 / 撤稿；
* ``pause_at="finalize"``：完成构建与追平后、在切换闸门之前暂停，
  用于精确覆盖“切换瞬间”的竞争。

这些钩子只影响后台重建线程，不改变文档库提交与查询路径。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

FAIL_OFF = "off"
FAIL_NEXT = "fail_next"
FAIL_ALWAYS = "fail_always"
FAIL_MODES = (FAIL_OFF, FAIL_NEXT, FAIL_ALWAYS)

POINT_ENCODE = "encode"
POINT_FINALIZE = "finalize"
FAIL_POINTS = (POINT_ENCODE, POINT_FINALIZE)

PAUSE_NONE = "none"
PAUSE_ENCODE = "encode"
PAUSE_FINALIZE = "finalize"


class RebuildInjectedError(RuntimeError):
    """由控制面主动注入的重建失败（模拟编码器 / 索引构建故障）。"""


@dataclass
class ControlsConfig:
    fail_mode: str = FAIL_OFF
    fail_point: str = POINT_ENCODE
    doc_delay_ms: float = 0.0
    pause_at: str = PAUSE_NONE
    pause_after_docs: int | None = None


class RebuildControls:
    def __init__(self, *, pause_timeout_s: float = 180.0) -> None:
        self._lock = threading.Lock()
        self._cfg = ControlsConfig()
        self._pause_timeout = pause_timeout_s
        self._release = threading.Event()
        self._pause_reached = threading.Event()
        self._paused_kind: str | None = None
        self.injected_failures = 0
        self.pause_count = 0

    # -- 配置 ---------------------------------------------------------------

    def configure(
        self,
        *,
        fail_mode: str | None = None,
        fail_point: str | None = None,
        doc_delay_ms: float | None = None,
        pause_at: str | None = None,
        pause_after_docs: int | None = None,
    ) -> dict:
        with self._lock:
            if fail_mode is not None:
                if fail_mode not in FAIL_MODES:
                    raise ValueError(f"fail_mode 必须是 {FAIL_MODES} 之一")
                self._cfg.fail_mode = fail_mode
            if fail_point is not None:
                if fail_point not in FAIL_POINTS:
                    raise ValueError(f"fail_point 必须是 {FAIL_POINTS} 之一")
                self._cfg.fail_point = fail_point
            if doc_delay_ms is not None:
                if doc_delay_ms < 0:
                    raise ValueError("doc_delay_ms 不能为负")
                self._cfg.doc_delay_ms = float(doc_delay_ms)
            if pause_at is not None:
                if pause_at not in (PAUSE_NONE, PAUSE_ENCODE, PAUSE_FINALIZE):
                    raise ValueError("pause_at 非法")
                self._cfg.pause_at = pause_at
            if pause_after_docs is not None:
                self._cfg.pause_after_docs = max(0, int(pause_after_docs))
            # 重新武装暂停闸门。
            self._release.clear()
            self._pause_reached.clear()
            self._paused_kind = None
            return self.status_locked()

    def release_pause(self) -> dict:
        self._release.set()
        return self.status()

    def reset(self) -> dict:
        with self._lock:
            self._cfg = ControlsConfig()
            self._release.set()  # 释放任何可能等待的线程
            self._release.clear()
            self._pause_reached.clear()
            self._paused_kind = None
            self.injected_failures = 0
            self.pause_count = 0
            return self.status_locked()

    # -- 状态 ---------------------------------------------------------------

    def status(self) -> dict:
        with self._lock:
            return self.status_locked()

    def status_locked(self) -> dict:
        return {
            "fail_mode": self._cfg.fail_mode,
            "fail_point": self._cfg.fail_point,
            "doc_delay_ms": self._cfg.doc_delay_ms,
            "pause_at": self._cfg.pause_at,
            "pause_after_docs": self._cfg.pause_after_docs,
            "paused": self._pause_reached.is_set(),
            "paused_kind": self._paused_kind,
            "injected_failures": self.injected_failures,
            "pause_count": self.pause_count,
        }

    @property
    def pause_reached_event(self) -> threading.Event:
        return self._pause_reached

    # -- 工作线程钩子 --------------------------------------------------------

    def _inject_failure_if_due(self, point: str) -> None:
        with self._lock:
            if self._cfg.fail_point != point or self._cfg.fail_mode == FAIL_OFF:
                return
            mode = self._cfg.fail_mode
            if mode == FAIL_NEXT:
                # 一次性故障：注入后立即解除武装，保证下一次重试能成功。
                self._cfg.fail_mode = FAIL_OFF
            self.injected_failures += 1
            message = (
                f"控制面注入故障（{mode} @ {point}）：模拟编码器权重加载 / "
                f"向量构建失败，旧版索引继续服务"
            )
        raise RebuildInjectedError(message)

    def before_doc_encode(self, encoded_index: int, doc_id: str) -> None:
        """每篇文档编码前调用：延迟 -> 故障注入 -> 编码点暂停。"""
        delay = self._cfg.doc_delay_ms
        if delay > 0:
            time.sleep(delay / 1000.0)
        self._inject_failure_if_due(POINT_ENCODE)
        self._maybe_pause(POINT_ENCODE, encoded_index + 1)

    def before_finalize(self) -> None:
        """一致性闸门 / 切换前调用：故障注入 -> 闸门暂停。"""
        self._inject_failure_if_due(POINT_FINALIZE)
        self._maybe_pause(POINT_FINALIZE, None)

    def _maybe_pause(self, kind: str, encoded_count: int | None) -> None:
        with self._lock:
            armed = self._cfg.pause_at == kind
            if kind == POINT_ENCODE:
                target = self._cfg.pause_after_docs
                should_pause = armed and target is not None and encoded_count is not None and encoded_count >= target
            else:
                should_pause = armed
            if not should_pause:
                return
            self._paused_kind = kind
            self.pause_count += 1
            self._pause_reached.set()
            release_event = self._release
            timeout = self._pause_timeout
            # 暂停配置只生效一次，避免 reconcile 多轮重复卡住。
            self._cfg.pause_at = PAUSE_NONE
            self._cfg.pause_after_docs = None

        released = release_event.wait(timeout=timeout)
        with self._lock:
            self._pause_reached.clear()
            self._paused_kind = None
        if not released:
            # 超时不永久卡死重建；记录后继续（测试应及时 release）。
            logger_warning("重建暂停闸门等待 release 超时（%ss），继续执行", timeout)


def logger_warning(msg: str, *args) -> None:
    import logging

    logging.getLogger("manual_search.controls").warning(msg, *args)
