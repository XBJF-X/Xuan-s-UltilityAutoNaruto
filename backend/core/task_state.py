# -*- coding: utf-8 -*-
"""任务运行状态（唯一状态源）。

v0.19 状态一致性重构：任务状态从散落的 ``current_status: int`` 收敛为
``TaskStatus`` 枚举；``BaseTask`` 持有 ``TaskRuntimeState``，队列/快照/UI
只读同一份状态。``current_status`` 仅作为旧整数协议兼容属性保留。

失败状态（FAILED）与任务级错误条幅（TaskFailureStore）分离：
- TaskRuntimeState.status 是调度事实（scan 必须跳过 FAILED）；
- TaskFailureStore 只是用户可见的历史条幅，不再承担调度过滤。
"""
from __future__ import annotations

import enum
import threading
from dataclasses import dataclass
from dataclasses import field
from typing import Any, Optional


class TaskStatus(enum.IntEnum):
    """任务生命周期状态。

    数值沿用旧协议：0=执行 1=就绪 2=等待；新增 3=失败 4=禁用。
    """

    RUNNING = 0
    READY = 1
    WAITING = 2
    FAILED = 3
    DISABLED = 4

    @classmethod
    def from_value(cls, value: Any) -> "TaskStatus":
        if isinstance(value, cls):
            return value
        try:
            return cls(int(value))
        except (TypeError, ValueError):
            return cls.WAITING

    @property
    def is_failed(self) -> bool:
        return self is TaskStatus.FAILED


@dataclass
class TaskRuntimeState:
    """单个任务的运行时状态（status + 失败详情）。"""

    status: TaskStatus = TaskStatus.WAITING
    failure: Optional[Any] = None
    last_error: str = ""
    _lock: Any = field(default_factory=threading.RLock, repr=False,
                       compare=False)

    def mark_failed(self, failure: Optional[dict] = None,
                    error: str = "") -> None:
        with self._lock:
            self.status = TaskStatus.FAILED
            self.failure = failure
            self.last_error = str(error or "")

    def reset(self, status: TaskStatus = TaskStatus.WAITING) -> None:
        with self._lock:
            self.status = status
            self.failure = None
            self.last_error = ""

    def clear_failure(self) -> None:
        """只清上一轮失败事实，保留当前 status（执行开始时调用）。"""
        with self._lock:
            self.failure = None
            self.last_error = ""

    def retry_reset(self) -> bool:
        """H-08 原子重试重置：仅 FAILED → WAITING，并清失败事实。

        非 FAILED 任务不做任何修改，返回 False 供调用方决定是否继续。
        """
        with self._lock:
            if self.status is not TaskStatus.FAILED:
                return False
            self.status = TaskStatus.WAITING
            self.failure = None
            self.last_error = ""
            return True

    def snapshot_fields(self) -> dict:
        return {
            "status": int(self.status),
            "status_name": self.status.name.lower(),
            "failed": self.status is TaskStatus.FAILED,
        }


def task_status(task, default: TaskStatus = TaskStatus.WAITING) -> TaskStatus:
    """读取任务状态：只认 TaskStatus；测试桩仍保留的整数 current_status 仅在
    没有 ``status`` 时作为兜底（批次 E5 迁移期）。"""
    status = getattr(task, "status", None)
    if isinstance(status, TaskStatus):
        return status
    return TaskStatus.from_value(getattr(task, "current_status", default))


__all__ = ["TaskStatus", "TaskRuntimeState", "task_status"]
