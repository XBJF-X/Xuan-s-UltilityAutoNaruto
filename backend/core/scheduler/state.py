# -*- coding: utf-8 -*-
"""SchedulerState - 调度器任务快照 + 生命周期快照的组合门面。

2026-12 重构批次 A：
- 生命周期事实已移入 ``backend/core/scheduler/lifecycle.py::SchedulerLifecycle``；
- ``SchedulerState`` 只负责任务快照（tasks/task_count/mode 由生命周期快照携带）；
- 旧 ``set_running()`` / ``set_lifecycle()`` 迁移 shim 已删除；
- 本类不再有 ``_status/_phase/_start_error`` 等重复字段。
"""
from __future__ import annotations

import threading

from backend.core.scheduler.lifecycle import (
    LifecycleSnapshot,
    SchedulerLifecycle,
    SchedulerStatus,
)


class SchedulerState:
    """调度器状态门面：生命周期 + 任务快照（线程安全）。"""

    def __init__(self) -> None:
        self.lifecycle = SchedulerLifecycle()
        self._tasks_lock = threading.RLock()
        self._tasks: dict[str, dict] = {}

    # ================================================================
    # 生命周期（全部委托 SchedulerLifecycle）
    # ================================================================
    @property
    def status(self) -> SchedulerStatus:
        return self.lifecycle.status

    def snapshot(self) -> LifecycleSnapshot:
        return self.lifecycle.snapshot()

    def get_status(self) -> dict:
        return self.lifecycle.get_status()

    def begin_start(self, phase: str = "start:prepare", message: str = "") -> None:
        self.lifecycle.begin_start(phase, message)

    def start_succeeded(self, task_count: int = 0,
                        mode: str = "persistent") -> None:
        self.lifecycle.start_succeeded(task_count, mode)

    def fail_start(self, error: str, phase: str = "start:failed") -> None:
        self.lifecycle.fail_start(error, phase)

    def cancel_start(self) -> None:
        self.lifecycle.cancel_start()

    def begin_stop(self, phase: str = "stop:begin", message: str = "") -> None:
        self.lifecycle.begin_stop(phase, message)

    def stop_finished(self) -> None:
        self.lifecycle.stop_finished()

    def fail_stop(self, error: str, phase: str = "stop:failed") -> None:
        self.lifecycle.fail_stop(error, phase)

    def fail_runtime(self, error: str, phase: str = "runtime:error") -> None:
        self.lifecycle.fail_runtime(error, phase)

    def mark_not_running(self) -> None:
        """显式“不再运行”：ERROR 保留，其它回 IDLE。"""
        self.lifecycle.mark_not_running()

    def update_start_phase(self, phase: str = "", message: str = "",
                           error: str = "") -> None:
        self.lifecycle.update_start_phase(phase, message, error)

    def update_stop_phase(self, phase: str = "", message: str = "",
                          error: str = "") -> None:
        self.lifecycle.update_stop_phase(phase, message, error)

    def finish_start(self, phase: str = "start:done", message: str = "",
                     error: str = "") -> None:
        self.lifecycle.finish_start(phase, message, error)

    def finish_stop(self, phase: str = "stop:done", message: str = "",
                    error: str = "") -> None:
        self.lifecycle.finish_stop(phase, message, error)

    # ================================================================
    # 任务快照
    # ================================================================
    def upsert_task(self, name: str, **fields) -> None:
        """新增或更新单个任务的状态字段。"""
        with self._tasks_lock:
            entry = self._tasks.setdefault(name, {"name": name})
            entry.update(fields)

    def remove_task(self, name: str) -> None:
        with self._tasks_lock:
            self._tasks.pop(name, None)

    def reset_tasks(self) -> None:
        with self._tasks_lock:
            self._tasks.clear()

    def get_tasks(self) -> list[dict]:
        with self._tasks_lock:
            return [dict(entry) for entry in self._tasks.values()]

    def get_snapshot(self) -> dict:
        """合并生命周期 + 任务快照（WS scheduler_snapshot 的唯一输入）。"""
        snapshot = self.lifecycle.get_status()
        snapshot["tasks"] = self.get_tasks()
        return snapshot


__all__ = ["SchedulerState", "SchedulerStatus", "LifecycleSnapshot"]
