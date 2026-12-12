# -*- coding: utf-8 -*-
"""任务级“结束后关闭模拟器和调度器”动作状态。

只表达事实与状态，不执行停止/关闭；由 SchedulerService 在任务完成回调中推进。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field


WAITING_TARGET = "waiting_target"
READY = "ready"
EXECUTING = "executing"
DONE = "done"
CANCELLED = "cancelled"


@dataclass
class TaskFinishAction:
    """一个配置内最多存在一个待执行的结束动作。"""

    source_task: str
    wait_for_task: str = ""
    state: str = ""
    reason: str = ""
    created_at: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        if not self.state:
            self.state = WAITING_TARGET if self.wait_for_task else READY

    @property
    def active(self) -> bool:
        return self.state in (WAITING_TARGET, READY)

    @property
    def ready(self) -> bool:
        return self.state == READY

    def mark_target_finished(self, task_name: str) -> bool:
        """等待的目标任务结束；返回是否因此变为 READY。"""
        if self.state != WAITING_TARGET:
            return False
        if str(task_name) != self.wait_for_task:
            return False
        self.state = READY
        return True

    def resolve_target_unavailable(self, reason: str) -> bool:
        """目标无法执行（窗口跳过/不存在/失败）；返回是否变为 READY。"""
        if self.state != WAITING_TARGET:
            return False
        self.state = READY
        self.reason = str(reason or "")
        return True

    def mark_executing(self) -> None:
        if self.state == READY:
            self.state = EXECUTING

    def mark_done(self) -> None:
        self.state = DONE

    def cancel(self, reason: str = "") -> None:
        if self.state in (WAITING_TARGET, READY):
            self.state = CANCELLED
            self.reason = str(reason or "")

    def as_dict(self) -> dict:
        return {
            "source_task": self.source_task,
            "wait_for_task": self.wait_for_task,
            "state": self.state,
            "reason": self.reason,
        }


__all__ = [
    "TaskFinishAction", "WAITING_TARGET", "READY", "EXECUTING", "DONE",
    "CANCELLED",
]
