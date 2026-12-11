"""任务错误分级（任务级 / 框架级）—— 纯函数，无 IO、可单测。

v0.18 起取消"冷却 5 分钟重试"，只保留两级处置：

- `SCOPE_TASK`：只关闭当前任务（本次运行，内存标记）+ 任务条幅；
- `SCOPE_FRAMEWORK`：停止调度器 + 系统条幅 + 桌面通知；
- `SCOPE_RENDER`：界面渲染异常，`BaseTask._execute` 会重启游戏后继续（不进本矩阵）；
- `SCOPE_NONE`：完成 / 未到时间 / 窗口结束 / 停止，不算错误。

判定口径是"谁的责任"：任务代码/数据/配置 → 任务级；框架路由/调度/设备 → 框架级。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from backend.core.legacy.Exceptions import (
    ConfigInvalidError,
    ElementNotDefinedError,
    SceneUnrenderableError,
    StepFailedError,
    Stop,
    TaskCompleted,
    TaskError,
    TaskExecutionError,
    TimeOutDeadLineError,
    TimeOutMaxDurationError,
    TooEarlyToRun,
    TransitionFailedError,
)

# ---- 级别 ----
SCOPE_NONE = ""
SCOPE_TASK = "task"
SCOPE_FRAMEWORK = "framework"
SCOPE_RENDER = "render"

# ---- 类别（只用于日志与条幅文案）----
KIND_DATA = "data"
KIND_CONFIG = "config"
KIND_TIMEOUT = "timeout"
KIND_TASK_CODE = "task_code"
KIND_TRANSITION = "transition"
KIND_UNKNOWN = "unknown"
KIND_RENDER = "render"

_LABELS = {
    KIND_DATA: "元素缺失",
    KIND_CONFIG: "配置不可用",
    KIND_TIMEOUT: "执行超时",
    KIND_TASK_CODE: "任务代码异常",
    KIND_TRANSITION: "跳转失败",
    KIND_UNKNOWN: "未捕获异常",
    KIND_RENDER: "界面渲染异常",
}

# 这些异常表示"本次执行正常结束/被要求结束"，不是错误
_NEUTRAL = (TaskCompleted, TooEarlyToRun, TimeOutDeadLineError, Stop)


@dataclass(frozen=True)
class TaskFailure:
    """一次任务失败的不可变事实（TaskRuntimeState.failure 的类型）。"""

    scope: str
    kind: str = ""
    label: str = ""
    reason: str = ""
    detail: str = ""
    at: str = ""

    def as_dict(self) -> dict:
        return {
            "scope": self.scope,
            "kind": self.kind,
            "label": self.label,
            "reason": self.reason,
            "detail": self.detail,
            "at": self.at,
        }

    def __getitem__(self, key: str):
        """只读兼容：旧代码可能按 dict 读取快照字段（批次 E 删除）。"""
        return self.as_dict()[key]


def classify(exc: BaseException) -> tuple[str, str, str]:
    """把异常分成 `(scope, kind, label)`；未知异常按框架级处理。"""
    if isinstance(exc, _NEUTRAL):
        return SCOPE_NONE, "", ""
    if isinstance(exc, SceneUnrenderableError):
        return SCOPE_RENDER, KIND_RENDER, _LABELS[KIND_RENDER]
    # 子类必须排在父类前面（ElementNotDefinedError 也是 StepFailedError）
    if isinstance(exc, ElementNotDefinedError):
        return SCOPE_TASK, KIND_DATA, _LABELS[KIND_DATA]
    if isinstance(exc, ConfigInvalidError):
        return SCOPE_TASK, KIND_CONFIG, _LABELS[KIND_CONFIG]
    if isinstance(exc, StepFailedError):
        return SCOPE_TASK, KIND_DATA, _LABELS[KIND_DATA]
    if isinstance(exc, TimeOutMaxDurationError):
        return SCOPE_TASK, KIND_TIMEOUT, _LABELS[KIND_TIMEOUT]
    if isinstance(exc, TaskExecutionError):
        return SCOPE_TASK, KIND_TASK_CODE, _LABELS[KIND_TASK_CODE]
    if isinstance(exc, TransitionFailedError):
        return SCOPE_FRAMEWORK, KIND_TRANSITION, _LABELS[KIND_TRANSITION]
    # 暴露给任务作者的未知 TaskError 也按框架级处理，避免静默吞掉
    if isinstance(exc, TaskError):
        return SCOPE_FRAMEWORK, KIND_UNKNOWN, _LABELS[KIND_UNKNOWN]
    return SCOPE_FRAMEWORK, KIND_UNKNOWN, _LABELS[KIND_UNKNOWN]


def is_task_scope(scope: str) -> bool:
    """该级别是否"只关任务"（含渲染异常的降级路径）。"""
    return scope in (SCOPE_TASK, SCOPE_RENDER)


def describe_reason(exc: BaseException) -> str:
    """"类型: 消息"（消息为空时只留类型），条幅与日志共用。"""
    text = str(exc or "").strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def build_failure_model(exc: BaseException,
                        detail: str = "") -> "TaskFailure | None":
    """构造类型化 TaskFailure；`SCOPE_NONE` 返回 None（不算失败）。"""
    scope, kind, label = classify(exc)
    if not scope:
        return None
    return TaskFailure(
        scope=scope,
        kind=kind,
        label=label,
        reason=describe_reason(exc),
        detail=detail or "",
        at=datetime.now().strftime("%H:%M:%S"),
    )


def build_failure(exc: BaseException, detail: str = "") -> dict | None:
    """兼容入口：返回 dict（Batch C 起内部改由 build_failure_model 构造）。"""
    model = build_failure_model(exc, detail)
    return model.as_dict() if model is not None else None


__all__ = [
    "SCOPE_NONE", "SCOPE_TASK", "SCOPE_FRAMEWORK", "SCOPE_RENDER",
    "KIND_DATA", "KIND_CONFIG", "KIND_TIMEOUT", "KIND_TASK_CODE",
    "KIND_TRANSITION", "KIND_UNKNOWN", "KIND_RENDER",
    "classify", "is_task_scope", "describe_reason", "build_failure",
    "TaskFailure", "build_failure_model",
]
