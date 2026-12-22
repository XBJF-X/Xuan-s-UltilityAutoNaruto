"""任务/框架错误记录（本轮活跃 + 跨启动持久化）—— 供总览条幅与调度过滤使用。

v0.18 的处置原则（见 docs/v18开发计划.md §3）：

- **任务级**：本轮关闭该任务（内存标记）。任务对象仍在队列里，但 ``scan()``
  跳过它、前端列表按 ``alerts`` 隐藏；用户重新启用（``toggle(state=True)``）
  即清除；任务下一次成功完成后也自动清除历史条幅；
- **框架级**：停止调度器。记录一条 ``scope="system"`` 的条目，条幅解释原因；
- **持久化（2026-12-17 用户确认）**：错误条幅写入每份配置的
  ``任务错误记录``（见 ``failure_persistence.py``），XUAN 关闭/重启后仍可见；
  调度器 ``start()`` 只重新载入为历史条目并清除本轮 ``active`` 标记，不清历史
  条幅，历史条幅不阻塞新一轮调度。关闭/重新启用/手动重试/任务下次成功完成
  会移除条目并写回配置。
"""
from __future__ import annotations

import logging
import copy
import threading
from typing import Any, Optional

from backend.services.scheduler.failure_persistence import (
    SYSTEM_KEY,
    load_saved_alerts,
    now_text,
    save_saved_alerts,
)


def _now_text() -> str:
    return now_text()


class TaskFailureStore:
    """错误记录表：任务级按任务名累计，框架级单条覆盖。"""

    def __init__(self, service: Any):
        self.service = service
        self._lock = threading.RLock()
        self._tasks: dict[str, dict] = {}
        self._system: Optional[dict] = None
        self._loaded = False

    @property
    def logger(self) -> logging.Logger:
        return getattr(self.service, "logger", logging.getLogger("TaskFailureStore"))

    @property
    def config(self):
        return getattr(self.service, "config", None)

    # ---------------- 载入 / 持久化 ----------------

    def _load_from_config(self) -> Optional[list[dict]]:
        """从配置读取历史条幅；无配置能力返回 None（测试桩/无配置）。"""
        cfg = self.config
        if cfg is None:
            return None
        getter = getattr(cfg, "get_config", None)
        if not callable(getter):
            return None
        return load_saved_alerts(cfg)

    def _apply_saved_locked(self, saved: list[dict]) -> None:
        tasks: dict[str, dict] = {}
        system: Optional[dict] = None
        for alert in saved:
            entry = dict(alert)
            entry["active"] = False
            if str(entry.get("scope") or "") == "system":
                entry["task_name"] = ""
                entry["key"] = SYSTEM_KEY
                system = entry
                continue
            name = str(entry.get("task_name") or entry.get("key") or "").strip()
            if not name:
                continue
            entry["task_name"] = name
            entry["key"] = name
            tasks[name] = entry
        self._tasks = tasks
        self._system = system

    def _ensure_loaded_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        saved = self._load_from_config()
        if saved is not None:
            self._apply_saved_locked(saved)

    def _snapshot_locked(self) -> list[dict]:
        system = dict(self._system) if self._system else None
        tasks = [dict(entry) for entry in self._tasks.values()]
        tasks.sort(key=lambda item: (
            item.get("last_at", ""), item.get("task_name", "")), reverse=True)
        result: list[dict] = []
        if system is not None:
            result.append(system)
        result.extend(tasks)
        return result

    def _can_persist(self) -> bool:
        cfg = self.config
        if cfg is None:
            return False
        if callable(getattr(cfg, "get_config", None)):
            return True
        if isinstance(getattr(cfg, "setting_dics", None), dict):
            return True
        return callable(getattr(cfg, "set_config", None))

    def _persist(self) -> bool:
        if not self._can_persist():
            return True
        with self._lock:
            snapshot = self._snapshot_locked()
        try:
            ok = save_saved_alerts(self.config, snapshot)
        except Exception as e:
            self.logger.warning("任务错误条幅写回配置异常（保留内存条幅）: %s", e)
            return False
        if not ok:
            self.logger.warning("任务错误条幅写回配置失败（保留内存条幅）")
        return ok

    # ---------------- 生命周期 ----------------

    def begin_run(self) -> None:
        """调度器新一轮运行开始：重载历史条幅为 ``active=False``，不清历史。

        从配置重载，保证调度器停止期间通过 API 关闭/清除的历史条幅也能同步；
        不再像旧实现那样直接清空错误条幅。
        """
        with self._lock:
            self._loaded = True
            saved = self._load_from_config()
            if saved is not None:
                self._apply_saved_locked(saved)
            else:
                for entry in self._tasks.values():
                    entry["active"] = False
                if self._system is not None:
                    self._system["active"] = False

    # ---------------- 写 ----------------

    def record_task(self, task_name: str, kind: str, label: str,
                    reason: str, detail: str = "") -> dict:
        """记录一次任务级失败（同任务累计次数，更新最近时间与原因）。"""
        name = str(task_name or "")
        now = _now_text()
        with self._lock:
            self._ensure_loaded_locked()
            entry = self._tasks.get(name)
            if entry is None:
                entry = {
                    "scope": "task",
                    "key": name,
                    "task_name": name,
                    "kind": kind,
                    "label": label,
                    "reason": reason,
                    "detail": detail,
                    "count": 0,
                    "first_at": now,
                    "last_at": now,
                    "active": True,
                }
                self._tasks[name] = entry
            entry.update({
                "kind": kind,
                "label": label,
                "reason": reason,
                "detail": detail,
                "count": int(entry.get("count", 0)) + 1,
                "last_at": now,
                "active": True,
            })
            result = dict(entry)
        self._persist()
        return result

    def record_system(self, kind: str, label: str,
                      reason: str, detail: str = "") -> dict:
        """记录框架级失败（同一配置只保留一条，累计次数）。"""
        now = _now_text()
        with self._lock:
            self._ensure_loaded_locked()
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
                    "active": True,
                }
                self._system = entry
            entry.update({
                "kind": kind,
                "label": label,
                "reason": reason,
                "detail": detail,
                "count": int(entry.get("count", 0)) + 1,
                "last_at": now,
                "active": True,
            })
            result = dict(entry)
        self._persist()
        return result

    def dismiss(self, key: str) -> bool:
        """用户点条幅上的「关闭」：移除单条（任务条目或系统条目）并写回。"""
        target = str(key or "")
        with self._lock:
            self._ensure_loaded_locked()
            if target == SYSTEM_KEY:
                existed = self._system is not None
                old_system = copy.deepcopy(self._system)
                self._system = None
            else:
                old_task = self._tasks.pop(target, None)
                existed = old_task is not None
        if existed:
            if not self._persist():
                with self._lock:
                    if target == SYSTEM_KEY:
                        self._system = old_system
                    else:
                        self._tasks[target] = old_task
                return False
        return existed

    def clear(self, task_name: str) -> bool:
        """清除某任务的条幅（重新启用 / 手动执行重试 / 下次成功完成）。"""
        name = str(task_name or "")
        with self._lock:
            self._ensure_loaded_locked()
            old_task = self._tasks.pop(name, None)
            existed = old_task is not None
        if existed:
            if not self._persist():
                with self._lock:
                    self._tasks[name] = old_task
                return False
        return existed

    def capture_task(self, task_name: str) -> Optional[dict]:
        """H-08 重试事务快照：复制单条任务内存条幅（不写盘）。"""
        name = str(task_name or "")
        with self._lock:
            self._ensure_loaded_locked()
            entry = self._tasks.get(name)
            return copy.deepcopy(entry) if entry is not None else None

    def restore_task(self, task_name: str, entry: Optional[dict]) -> bool:
        """H-08 门禁拒绝时恢复重试前条幅，并尽力写回配置。"""
        name = str(task_name or "")
        with self._lock:
            self._ensure_loaded_locked()
            if entry is None:
                self._tasks.pop(name, None)
            else:
                self._tasks[name] = copy.deepcopy(entry)
        return self._persist()

    def reset(self) -> None:
        """显式清空内存条幅（仅测试/显式重置；调度器 start 走 ``begin_run``）。"""
        with self._lock:
            self._tasks.clear()
            self._system = None
            self._loaded = True

    # ---------------- 读 ----------------

    def is_failed(self, task_name: str) -> bool:
        """本轮是否已失败关闭（历史持久化条幅 ``active=False`` 不算）。"""
        name = str(task_name or "")
        with self._lock:
            self._ensure_loaded_locked()
            entry = self._tasks.get(name)
            return bool(entry and entry.get("active", True))

    def snapshot(self) -> list[dict]:
        """给前端条幅的列表：系统条目在前，任务条目按最近失败时间倒序。"""
        with self._lock:
            self._ensure_loaded_locked()
            return self._snapshot_locked()


__all__ = ["SYSTEM_KEY", "TaskFailureStore"]
