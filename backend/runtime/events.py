# -*- coding: utf-8 -*-
"""进程内事件总线 + 后台任务进度注册表（统一待办 F3，来源 `refactor-plan-2026.md` §7.3）。

## 背景

阶段 3.4 已经用「组合根注入回调」消除了 `services/core → api.ws` 的反向依赖，
所以本模块**不承担**"替代 api.ws"（原文 §7.3 待办① 的目标已由更轻的方式达成）。

它解决的是另一个反复出现的模式：**长任务 = POST 受理 + 状态轮询**。
`/feedback/package` 手写了一份"全局字典 + 一把锁 + {running, percent, current,
message, error, output}"，`/utils/check-update` 拉取、资源库扫描等都在复制它。
本模块把它收敛成：

* `EventBus`：轻量订阅（`subscribe(kind, cb)`），后台线程 `publish`；
  订阅者异常只记日志、不影响其它订阅者；可选 `bind_loop(loop)` 把协程回调投递到
  asyncio 事件循环（`publish` 可在任意线程调用）。
* `JobRegistry`：命名后台任务的状态机（register/reset/update/snapshot/subscribe），
  状态字段与 `/feedback/package-status` 契约一致；状态字典对外暴露为**同一对象**
  （兼容既有 `api/utils` 再导出与测试直接 `.clear()`/`.update()`）。
* 每次 `update` 都会在总线上发一条 `job.<name>` 事件，UI 以后可以从"轮询"改成
  "WS 推送进度"，而 HTTP 轮询接口保持不变。

## 用法

```python
from backend.runtime.events import job_registry

job = job_registry.job("feedback")
job.update(running=True, percent=0, current="")
...
job.update(running=False, percent=100, output=zip_path, message="done")
```
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger("RuntimeEvents")

#: 任务状态字段（与 `/feedback/package-status` 契约一致）
JOB_STATUS_FIELDS: dict[str, Any] = {
    "running": False,
    "percent": 0,
    "current": "",
    "message": "",
    "error": "",
    "output": None,
}


class EventBus:
    """极简进程内事件总线（订阅者回调在 publish 调用线程上执行）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._subscribers: dict[str, list[Callable[[dict], None]]] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    # ---------------------------------------------------------------- 循环
    def bind_loop(self, loop: Optional[asyncio.AbstractEventLoop]) -> None:
        """绑定主事件循环：协程回调会被投递到该循环（lifespan 注入）。"""
        self._loop = loop

    @property
    def loop(self) -> Optional[asyncio.AbstractEventLoop]:
        return self._loop

    # ---------------------------------------------------------------- 订阅
    def subscribe(self, kind: str, callback: Callable[[dict], Any]) -> Callable[[], None]:
        """订阅某类事件；返回取消订阅函数。"""
        key = str(kind or "")
        with self._lock:
            self._subscribers.setdefault(key, []).append(callback)

        def _unsubscribe() -> None:
            self.unsubscribe(key, callback)

        return _unsubscribe

    def unsubscribe(self, kind: str, callback: Callable[[dict], Any]) -> bool:
        key = str(kind or "")
        with self._lock:
            callbacks = self._subscribers.get(key)
            if not callbacks or callback not in callbacks:
                return False
            callbacks.remove(callback)
            if not callbacks:
                self._subscribers.pop(key, None)
            return True

    def subscriber_count(self, kind: str) -> int:
        with self._lock:
            return len(self._subscribers.get(str(kind or ""), ()))

    # ---------------------------------------------------------------- 发布
    def publish(self, kind: str, payload: dict) -> int:
        """发布事件，返回**尝试通知**的订阅者数量（异常被隔离）。

        同步回调就地执行；协程回调在 `bind_loop` 后投递到主事件循环
        （未绑定循环时记 debug 并跳过）。
        """
        key = str(kind or "")
        with self._lock:
            callbacks = list(self._subscribers.get(key, ()))
        if not callbacks:
            return 0
        delivered = 0
        for callback in callbacks:
            delivered += 1
            try:
                result = callback(payload)
                if asyncio.iscoroutine(result):
                    self._schedule(result)
            except Exception as e:
                logger.warning("事件订阅者异常（kind=%s，继续其它订阅者）: %s", key, e)
        return delivered

    def _schedule(self, coro) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            logger.debug("事件循环未绑定，跳过协程事件回调")
            try:
                coro.close()
            except Exception:
                logger.debug("关闭未投递的协程失败（忽略）", exc_info=True)
            return
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError as e:
            logger.warning("投递协程事件回调失败: %s", e)


class Job:
    """一个后台任务的状态机（状态字典 + 锁 + 事件发布）。"""

    def __init__(self, name: str, bus: Optional[EventBus] = None) -> None:
        self.name = str(name or "")
        self.lock = threading.RLock()
        self.status: dict = dict(JOB_STATUS_FIELDS)
        self._bus = bus

    @property
    def event_kind(self) -> str:
        return f"job.{self.name}"

    def reset(self, **fields: Any) -> dict:
        """重置为初始状态（可覆盖字段）；返回快照。"""
        with self.lock:
            self.status.clear()
            self.status.update(JOB_STATUS_FIELDS)
            self.status.update(fields)
            snapshot = dict(self.status)
        self._publish(snapshot)
        return snapshot

    def update(self, **fields: Any) -> dict:
        """更新状态字段并发布 `job.<name>` 事件；返回快照。"""
        with self.lock:
            self.status.update(fields)
            snapshot = dict(self.status)
        self._publish(snapshot)
        return snapshot

    def snapshot(self) -> dict:
        with self.lock:
            return dict(self.status)

    def subscribe(self, callback: Callable[[dict], Any]) -> Callable[[], None]:
        if self._bus is None:
            raise RuntimeError("Job 未绑定 EventBus，无法订阅")
        return self._bus.subscribe(self.event_kind, callback)

    def _publish(self, snapshot: dict) -> None:
        if self._bus is not None:
            self._bus.publish(self.event_kind, snapshot)


class JobRegistry:
    """命名任务注册表：同名任务复用同一个 Job（状态字典是同一对象）。"""

    def __init__(self, bus: Optional[EventBus] = None) -> None:
        self.bus = bus or EventBus()
        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}

    def job(self, name: str) -> Job:
        key = str(name or "")
        with self._lock:
            job = self._jobs.get(key)
            if job is None:
                job = Job(key, self.bus)
                self._jobs[key] = job
            return job

    def snapshot(self, name: str) -> dict:
        return self.job(name).snapshot()

    def names(self) -> list[str]:
        with self._lock:
            return sorted(self._jobs)

    def subscribe(self, name: str, callback: Callable[[dict], Any]) -> Callable[[], None]:
        return self.job(name).subscribe(callback)

    def reset_all(self) -> None:
        """测试/进程复位用：把所有任务状态清回初始值。"""
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            job.reset()


#: 进程级单例（导入即用；lifespan 里 `bind_loop` 注入主事件循环）
event_bus = EventBus()
job_registry = JobRegistry(event_bus)


__all__ = [
    "EventBus", "Job", "JobRegistry", "JOB_STATUS_FIELDS",
    "event_bus", "job_registry",
]
