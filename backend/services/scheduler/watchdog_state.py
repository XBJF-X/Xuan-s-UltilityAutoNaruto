# -*- coding: utf-8 -*-
"""看门狗内部状态对象（2026-12 重构批次 B4b）。

原来 TimeoutWatchdog 用 7 个散落字段表达两组状态：
- 冷启动冻结：``_suspended_until/_suspend_reason/_suspend_since/_known_confirm``；
- 场景 hold：``_scene_category/_scene_hold_reason/_scene_hold_since``。

本模块把两组状态分别收进 ``SuspensionState`` / ``SceneHoldState``，看门狗只读
snapshot，不再手工维护多组时间戳。
"""
from __future__ import annotations

import enum
import time
from dataclasses import dataclass
from typing import Optional


class SceneCategory(enum.Enum):
    """场景分类（看门狗内部策略，不是场景识别的一部分）。"""

    NORMAL = "normal"
    LOGIN = "login"
    UPDATE = "update"
    LOADING = "loading"
    MAINTENANCE = "maintenance"


@dataclass
class SuspensionState:
    """冷启动/重启冻结状态。"""

    until: float = 0.0
    reason: str = ""
    since: float = 0.0
    known_confirm: int = 0

    def suspend(self, reason: str, limit: float,
                now: Optional[float] = None) -> None:
        now = time.monotonic() if now is None else now
        self.until = now + max(0.0, float(limit))
        self.reason = str(reason or "restart")
        self.since = now
        self.known_confirm = 0

    def resume(self, now: Optional[float] = None) -> bool:
        """解冻；返回此前是否处于冻结。"""
        now = time.monotonic() if now is None else now
        was = self.until > now
        self.until = 0.0
        self.reason = ""
        self.known_confirm = 0
        return was

    def reset(self) -> None:
        self.until = 0.0
        self.reason = ""
        self.since = 0.0
        self.known_confirm = 0

    def active(self, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        return self.until > now

    def remaining(self, now: Optional[float] = None) -> float:
        now = time.monotonic() if now is None else now
        return max(0.0, self.until - now)

    def clear_confirm(self) -> None:
        self.known_confirm = 0

    def confirm(self) -> int:
        self.known_confirm += 1
        return self.known_confirm

    def snapshot(self, now: Optional[float] = None) -> dict:
        now = time.monotonic() if now is None else now
        return {
            "suspended": self.active(now),
            "suspend_reason": self.reason,
            "suspend_remaining": round(self.remaining(now), 1),
        }


@dataclass
class SceneHoldState:
    """登录/更新/加载/停服场景 hold 状态。"""

    category: SceneCategory = SceneCategory.NORMAL
    reason: str = ""
    since: float = 0.0

    @property
    def active(self) -> bool:
        return bool(self.reason)

    def enter(self, category: SceneCategory,
              now: Optional[float] = None) -> bool:
        """进入 hold；返回是否从非 hold 变为 hold。"""
        now = time.monotonic() if now is None else now
        self.category = category
        if self.reason:
            return False
        self.reason = f"scene-{category.value}"
        self.since = now
        return True

    def clear(self) -> bool:
        """解除 hold；返回此前是否处于 hold。"""
        was = bool(self.reason)
        self.category = SceneCategory.NORMAL
        self.reason = ""
        self.since = 0.0
        return was

    def snapshot(self) -> dict:
        return {
            "scene_held": self.active,
            "scene_category": self.category.value,
            "scene_hold_reason": self.reason,
            "scene_hold_since": self.since,
        }


__all__ = ["SceneCategory", "SuspensionState", "SceneHoldState"]
