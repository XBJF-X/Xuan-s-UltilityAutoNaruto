# -*- coding: utf-8 -*-
"""调度器生命周期状态机（2026-12 重构批次 A）。

设计原则：
- 生命周期事实只由本类持有；``running`` 由 phase 派生，不再有独立布尔写入口；
- 外部通过显式的 begin/start/fail/stop 方法转移，不提供“任意写 status”接口；
- 快照不可变，API/WS/Manager 只读快照；
- 本类不持有任务列表，任务快照由 ``SchedulerState`` 负责（职责分离）。

旧 ``set_running`` / ``set_lifecycle`` 的兼容迁移函数暂时由
``SchedulerState`` 提供，批次 E 删除。
"""
from __future__ import annotations

import enum
import threading
import time
from dataclasses import dataclass


class SchedulerStatus(enum.Enum):
    """调度器生命周期状态（唯一状态值）。"""

    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    ERROR = "error"

    @property
    def is_running(self) -> bool:
        return self is SchedulerStatus.RUNNING


@dataclass(frozen=True)
class LifecycleSnapshot:
    """生命周期不可变快照（供 API/WS/Manager 读取）。"""

    status: SchedulerStatus
    phase: str = ""
    message: str = ""
    error: str = ""
    last_kind: str = ""
    since: float = 0.0
    task_count: int = 0
    mode: str = "persistent"
    start_error: str = ""
    stop_error: str = ""

    @property
    def running(self) -> bool:
        return self.status.is_running

    @property
    def starting(self) -> bool:
        return self.status is SchedulerStatus.STARTING

    @property
    def stopping(self) -> bool:
        return self.status is SchedulerStatus.STOPPING

    def as_dict(self) -> dict:
        """扁平状态字段（保持既有 API/UI 契约）。"""
        status = self.status
        last_kind = self.last_kind
        return {
            "status": status.value,
            "running": status.is_running,
            "task_count": self.task_count,
            "mode": self.mode,
            "starting": status is SchedulerStatus.STARTING,
            "stopping": status is SchedulerStatus.STOPPING,
            "phase": self.phase,
            "message": self.message,
            "error": self.error,
            "last_kind": last_kind,
            "since": self.since,
            "start_phase": self.phase if last_kind == "start" else "",
            "start_message": self.message if last_kind == "start" else "",
            "start_error": self.start_error if last_kind == "start" else "",
            "stop_phase": self.phase if last_kind == "stop" else "",
            "stop_message": self.message if last_kind == "stop" else "",
            "stop_error": self.stop_error if last_kind == "stop" else "",
        }


class SchedulerLifecycle:
    """调度器生命周期唯一 owner。

    合法主路径：
        IDLE --begin_start--> STARTING --start_succeeded--> RUNNING
        RUNNING --begin_stop--> STOPPING --stop_finished--> IDLE
        STARTING --cancel_start--> IDLE
        任意 --fail_*--> ERROR（ERROR 可再次 begin_start）
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._status = SchedulerStatus.IDLE
        self._phase = ""
        self._message = ""
        self._error = ""
        self._start_error = ""
        self._stop_error = ""
        self._last_kind = ""
        self._since = time.time()
        self._task_count = 0
        self._mode = "persistent"

    # ------------------------------------------------------------ 读
    @property
    def status(self) -> SchedulerStatus:
        with self._lock:
            return self._status

    def snapshot(self) -> LifecycleSnapshot:
        with self._lock:
            return LifecycleSnapshot(
                status=self._status,
                phase=self._phase,
                message=self._message,
                error=self._error,
                last_kind=self._last_kind,
                since=self._since,
                task_count=self._task_count,
                mode=self._mode,
                start_error=self._start_error,
                stop_error=self._stop_error,
            )

    def get_status(self) -> dict:
        return self.snapshot().as_dict()

    # ------------------------------------------------------------ 内部转移
    def _set(self, status: SchedulerStatus, *, phase: str = "",
             message: str = "", error: str = "", last_kind: str = "") -> None:
        self._status = status
        self._phase = str(phase or "")
        self._message = str(message or "")
        self._error = str(error or "")
        if last_kind:
            self._last_kind = str(last_kind)
        self._since = time.time()

    # ------------------------------------------------------------ 启动
    def begin_start(self, phase: str = "start:prepare", message: str = "") -> None:
        """进入/更新启动中；重复调用只推进阶段。"""
        with self._lock:
            if self._status is SchedulerStatus.STARTING:
                self._phase = str(phase or self._phase)
                self._message = str(message or self._message)
                self._since = time.time()
                return
            if self._status not in (SchedulerStatus.IDLE, SchedulerStatus.ERROR):
                return
            self._start_error = ""
            self._stop_error = ""
            self._set(SchedulerStatus.STARTING, phase=phase, message=message,
                      last_kind="start")

    def start_succeeded(self, task_count: int = 0,
                        mode: str = "persistent") -> None:
        """启动门禁通过：进入 RUNNING。"""
        with self._lock:
            self._task_count = int(task_count or 0)
            self._mode = str(mode or "persistent")
            self._start_error = ""
            self._stop_error = ""
            self._set(SchedulerStatus.RUNNING, phase="start:done",
                      last_kind="start")

    def fail_start(self, error: str, phase: str = "start:failed") -> None:
        with self._lock:
            self._start_error = str(error or "启动失败")
            self._stop_error = ""
            self._set(SchedulerStatus.ERROR, phase=phase,
                      message=f"启动失败: {self._start_error}",
                      error=self._start_error, last_kind="start")

    def cancel_start(self) -> None:
        with self._lock:
            self._start_error = ""
            self._stop_error = ""
            self._set(SchedulerStatus.IDLE, phase="start:cancelled",
                      last_kind="start")

    # ------------------------------------------------------------ 停止
    def begin_stop(self, phase: str = "stop:begin", message: str = "") -> None:
        with self._lock:
            if self._status is SchedulerStatus.STOPPING:
                self._phase = str(phase or self._phase)
                self._message = str(message or self._message)
                self._since = time.time()
                return
            self._stop_error = ""
            self._set(SchedulerStatus.STOPPING, phase=phase, message=message,
                      last_kind="stop")

    def stop_finished(self) -> None:
        with self._lock:
            self._start_error = ""
            self._stop_error = ""
            self._set(SchedulerStatus.IDLE, phase="stop:done", last_kind="stop")

    def fail_stop(self, error: str, phase: str = "stop:failed") -> None:
        with self._lock:
            self._stop_error = str(error or "停止失败")
            self._start_error = ""
            self._set(SchedulerStatus.ERROR, phase=phase,
                      message=f"停止失败: {self._stop_error}",
                      error=self._stop_error, last_kind="stop")

    def fail_runtime(self, error: str, phase: str = "runtime:error") -> None:
        with self._lock:
            self._start_error = ""
            self._stop_error = ""
            self._set(SchedulerStatus.ERROR, phase=phase,
                      message=str(error or "运行异常"),
                      error=str(error or "运行异常"), last_kind="runtime")

    # ------------------------------------------------------------ 阶段更新
    def update_start_phase(self, phase: str = "", message: str = "",
                           error: str = "") -> None:
        with self._lock:
            if self._status is SchedulerStatus.STARTING:
                self._phase = str(phase or self._phase)
                self._message = str(message or self._message)
                if error:
                    self._start_error = str(error)
                self._since = time.time()
                return
            self._start_error = str(error or "")
            self._stop_error = ""
            self._set(SchedulerStatus.STARTING, phase=phase, message=message,
                      error=error, last_kind="start")

    def update_stop_phase(self, phase: str = "", message: str = "",
                          error: str = "") -> None:
        with self._lock:
            if self._status is SchedulerStatus.STOPPING:
                self._phase = str(phase or self._phase)
                self._message = str(message or self._message)
                if error:
                    self._stop_error = str(error)
                self._since = time.time()
                return
            self._stop_error = str(error or "")
            self._set(SchedulerStatus.STOPPING, phase=phase, message=message,
                      error=error, last_kind="stop")

    def finish_start(self, phase: str = "start:done", message: str = "",
                     error: str = "") -> None:
        """启动流程收尾（成功/取消/失败统一入口）。"""
        with self._lock:
            if error:
                self.fail_start(error, phase=phase or "start:failed")
                return
            if self._status is SchedulerStatus.STARTING:
                self.start_succeeded(self._task_count, self._mode)
                self._phase = str(phase or "start:done")
                self._message = str(message or "")
                return
            if self._status is SchedulerStatus.IDLE:
                self._phase = str(phase or "start:cancelled")
                self._message = str(message or "")
                self._since = time.time()

    def finish_stop(self, phase: str = "stop:done", message: str = "",
                    error: str = "") -> None:
        """停止流程收尾（成功/失败统一入口）。"""
        with self._lock:
            if error:
                self.fail_stop(error, phase=phase or "stop:failed")
                return
            if self._status is SchedulerStatus.ERROR:
                # 迟到正常收尾不能吞掉 stop 错误
                self._phase = str(phase or self._phase)
                self._message = str(message or self._message)
                self._since = time.time()
                return
            self.stop_finished()
            self._phase = str(phase or "stop:done")
            self._message = str(message or "")

    # ------------------------------------------------------------ 兼容迁移（批次 E 删除）
    def mark_not_running(self) -> None:
        """旧 ``set_running(False)`` 语义：ERROR 保留，其它回 IDLE。"""
        with self._lock:
            if self._status is SchedulerStatus.ERROR:
                return
            self._set(SchedulerStatus.IDLE, phase="stop:done",
                      last_kind=self._last_kind or "stop")

    def apply_legacy_lifecycle(self, kind: str = "", phase: str = "",
                               message: str = "", error: str = "") -> None:
        """旧 ``set_lifecycle`` 的迁移实现（批次 E 删除）。"""
        if kind == "start":
            self.update_start_phase(phase, message, error)
        elif kind == "stop":
            self.update_stop_phase(phase, message, error)
        elif self.snapshot().last_kind == "stop":
            self.finish_stop(phase, message, error)
        elif self.snapshot().last_kind == "runtime":
            if error:
                self.fail_runtime(error, phase or "runtime:error")
            else:
                self.mark_not_running()
        else:
            self.finish_start(phase, message, error)


__all__ = [
    "SchedulerStatus", "LifecycleSnapshot", "SchedulerLifecycle",
]
