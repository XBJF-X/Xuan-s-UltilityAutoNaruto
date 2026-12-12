# -*- coding: utf-8 -*-
"""调度器运行时快照与状态事件（全局状态唯一契约）。

- 快照是不可变数据，协调器每次 evaluate 都重新读取；
- 事件只作为触发器，不携带权威 finished 集合；
- generation 用于检测“检查后、动作前”的状态变化。
"""
from __future__ import annotations

from dataclasses import dataclass


# 调度器级状态（Manager/Coordinator 共用的稳定词表）
STATUS_CREATED = "created"
STATUS_STARTING = "starting"
STATUS_RUNNING = "running"
STATUS_STOPPING = "stopping"
STATUS_STOPPED = "stopped"
STATUS_ERROR = "error"

# 事件种类
EVENT_STARTED = "started"
EVENT_FINISHED = "finished"
EVENT_STOPPING = "stopping"
EVENT_STOPPED = "stopped"
EVENT_ERROR = "error"


@dataclass(frozen=True)
class SchedulerRuntimeSnapshot:
    config_id: str
    status: str
    quiescent: bool
    active_tasks: int
    pending_activation: bool
    local_finish_action: str
    generation: int
    #: 是否参与全局结束判定：只统计真正启动过的配置；仅构造未启动的实例不参与。
    participating: bool = True
    #: 是否达到“自然结束”条件（预设全结束 / 账号配置 1 小时内无活跃任务）。
    #: 手动停止、框架错误停止都为 False，不得触发结束后动作。
    finished_naturally: bool = False
    error: str = ""

    def as_dict(self) -> dict:
        return {
            "config_id": self.config_id,
            "status": self.status,
            "quiescent": self.quiescent,
            "active_tasks": self.active_tasks,
            "pending_activation": self.pending_activation,
            "local_finish_action": self.local_finish_action,
            "generation": self.generation,
            "participating": self.participating,
            "finished_naturally": self.finished_naturally,
            "error": self.error,
        }


@dataclass(frozen=True)
class RunStateEvent:
    kind: str
    config_id: str
    generation: int

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "config_id": self.config_id,
            "generation": self.generation,
        }


__all__ = [
    "SchedulerRuntimeSnapshot", "RunStateEvent",
    "STATUS_CREATED", "STATUS_STARTING", "STATUS_RUNNING",
    "STATUS_STOPPING", "STATUS_STOPPED", "STATUS_ERROR",
    "EVENT_STARTED", "EVENT_FINISHED", "EVENT_STOPPING",
    "EVENT_STOPPED", "EVENT_ERROR",
]
