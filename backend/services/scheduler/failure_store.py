"""任务/框架错误记录（内存，仅本次运行）—— 供总览条幅与调度过滤使用。

v0.18 的处置原则（见 docs/v18开发计划.md §3）：

- **任务级**：只关闭该任务（本次运行）。任务对象仍在队列里，但 `scan()` 跳过它、
  前端列表按 `alerts` 隐藏；用户重新启用（`toggle(state=True)`）即清除；
- **框架级**：停止调度器。记录一条 `scope="system"` 的条目，条幅解释原因并提供
  「重启调度器」按钮；`start()` 时清空。

**不落盘**：程序重启 / 调度器重新启动后自动恢复（用户明确要求"只在本次运行内生效"）。
`stop()` 不清空（停都停了，条幅还要留着说明原因），只有 `start()` 清空。
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Any, Optional

SYSTEM_KEY = "system"
"""框架级条目的固定 key（每个配置只保留一条）。"""


def _now_text() -> str:
    return datetime.now().strftime("%H:%M:%S")


class TaskFailureStore:
    """错误记录表：任务级按任务名累计，框架级单条覆盖。"""

    def __init__(self, service: Any):
        self.service = service
        self._lock = threading.Lock()
        self._tasks: dict[str, dict] = {}
        self._system: Optional[dict] = None

    @property
    def logger(self) -> logging.Logger:
        return getattr(self.service, "logger", logging.getLogger("TaskFailureStore"))

    # ---------------- 写 ----------------

    def record_task(self, task_name: str, kind: str, label: str,
                    reason: str, detail: str = "") -> dict:
        """记录一次任务级失败（同任务累计次数，更新最近时间与原因）。"""
        with self._lock:
            entry = self._tasks.get(task_name)
            now = _now_text()
            if entry is None:
                entry = {
                    "scope": "task",
                    "key": task_name,
                    "task_name": task_name,
                    "kind": kind,
                    "label": label,
                    "reason": reason,
                    "detail": detail,
                    "count": 0,
                    "first_at": now,
                    "last_at": now,
                }
                self._tasks[task_name] = entry
            entry.update({
                "kind": kind,
                "label": label,
                "reason": reason,
                "detail": detail,
                "count": entry["count"] + 1,
                "last_at": now,
            })
            return dict(entry)

    def record_system(self, kind: str, label: str,
                      reason: str, detail: str = "") -> dict:
        """记录框架级失败（同一配置只保留一条，累计次数）。"""
        with self._lock:
            now = _now_text()
            entry = self._system
            if entry is None:
                entry = {
                    "scope": "system",
                    "key": SYSTEM_KEY,
                    "task_name": "",
                    "kind": kind,
                    "label": label,
                    "reason": reason,
                    "detail": detail,
                    "count": 0,
                    "first_at": now,
                    "last_at": now,
                }
                self._system = entry
            entry.update({
                "kind": kind,
                "label": label,
                "reason": reason,
                "detail": detail,
                "count": entry["count"] + 1,
                "last_at": now,
            })
            return dict(entry)

    def dismiss(self, key: str) -> bool:
        """用户点条幅上的「关闭」：移除单条（任务条目或系统条目）。"""
        with self._lock:
            if key == SYSTEM_KEY:
                existed = self._system is not None
                self._system = None
                return existed
            return self._tasks.pop(str(key or ""), None) is not None

    def clear(self, task_name: str) -> bool:
        """用户重新启用任务时清除该任务的条目。"""
        with self._lock:
            return self._tasks.pop(str(task_name or ""), None) is not None

    def reset(self) -> None:
        """新一轮运行开始（调度器 start）时清空。"""
        with self._lock:
            self._tasks.clear()
            self._system = None

    # ---------------- 读 ----------------

    def is_failed(self, task_name: str) -> bool:
        with self._lock:
            return str(task_name or "") in self._tasks

    def snapshot(self) -> list[dict]:
        """给前端条幅的列表：系统条目在前，任务条目按最近失败时间倒序。"""
        with self._lock:
            system = dict(self._system) if self._system else None
            tasks = [dict(entry) for entry in self._tasks.values()]
        tasks.sort(key=lambda item: (item.get("last_at", ""), item.get("task_name", "")),
                   reverse=True)
        result = []
        if system is not None:
            result.append(system)
        result.extend(tasks)
        return result


__all__ = ["SYSTEM_KEY", "TaskFailureStore"]
