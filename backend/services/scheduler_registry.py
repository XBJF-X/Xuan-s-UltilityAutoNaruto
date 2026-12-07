# -*- coding: utf-8 -*-
"""调度器实例注册表（统一待办 F2，来源 `refactor-plan-2026.md` §7.3 待办②）。

## 为什么下沉

`backend/api/scheduler.py` 原先自己持有 ``_schedulers`` 字典 + 一把**全局**锁，并且
构造调度器（挂 logger handler、建 planner/executor）是在全局锁里做的 —— 两个配置
同时点启动会互相串行等待。实例的"取/建/销毁/停机编排"属于**服务生命周期**，不该
写在 HTTP 路由模块里。

## 设计（兼顾既有测试的 patch 点）

* 实例字典仍由 api 层持有（``_schedulers``），本模块的方法**接收该字典**作为参数：
  既有测试 ``sched_api._schedulers["X"] = fake`` / ``.clear()`` 继续生效；
* 锁、按配置互斥、构造期去重、销毁/停机编排都在本模块（services 层）；
* 每配置一把锁：不同配置的启动互不阻塞，同一配置并发只会构造一个实例。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional

logger = logging.getLogger("SchedulerRegistry")

#: 停机等待默认上限（秒）
SHUTDOWN_TIMEOUT = 5.0


class SchedulerRegistry:
    """调度器实例的注册/销毁/停机编排（纯逻辑，不持有实例字典）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._config_locks: dict[str, threading.RLock] = {}

    # ---------------------------------------------------------------- 锁
    @property
    def lock(self) -> threading.RLock:
        """全局锁（保护实例字典的快照/写入）。"""
        return self._lock

    def config_lock(self, config_id: str) -> threading.RLock:
        """按配置的互斥锁（同一配置的"取或建"串行，不同配置互不阻塞）。"""
        key = str(config_id or "")
        with self._lock:
            lock = self._config_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._config_locks[key] = lock
            return lock

    # ---------------------------------------------------------------- 读
    def peek(self, instances: dict, config_id: str) -> Any:
        """只读获取（不创建）；不存在返回 None。"""
        with self._lock:
            return instances.get(config_id)

    def get(self, instances: dict, config_id: str) -> Optional[Any]:
        return self.peek(instances, config_id)

    def items(self, instances: dict) -> list[tuple[str, Any]]:
        """（config_id, 实例）快照：迭代期间允许其它线程增删。"""
        with self._lock:
            return list(instances.items())

    def count(self, instances: dict) -> int:
        with self._lock:
            return len(instances)

    # ---------------------------------------------------------------- 写
    def ensure(self, instances: dict, config_id: str,
               factory: Callable[[], Any]) -> Any:
        """取已有实例；没有则用 ``factory`` 构造并登记（**每配置**互斥）。

        并发点两个启动请求时只会构造一个实例，另一个拿到同一个对象；
        不同配置各自构造，不互相阻塞。
        """
        with self.config_lock(config_id):
            existing = self.peek(instances, config_id)
            if existing is not None:
                return existing
            instance = factory()
            with self._lock:
                # 双检：极端情况下别的线程已写入（理论上被 per-config 锁挡住）
                current = instances.get(config_id)
                if current is not None:
                    return current
                instances[config_id] = instance
            return instance

    def discard(self, instances: dict, config_id: str) -> Optional[Any]:
        """从注册表摘除实例并返回（不负责停止）。"""
        with self._lock:
            return instances.pop(config_id, None)

    def destroy(self, instances: dict, config_id: str,
                *, stop_reason: str = "配置删除",
                stop_thread_wait: float = 5.0) -> bool:
        """摘除并**同步**停止实例（删除配置/换串口前必须收干净）。

        返回是否真的销毁了一个实例；停止过程中的异常只记 error（删除配置不能因此失败）。
        """
        sched = self.discard(instances, config_id)
        if sched is None:
            return False
        try:
            # 先等正在跑的异步停止线程收尾，再走同步 stop：
            # 否则设备/串口还没释放就删文件，下一个用同一串口的配置会连不上。
            stop_thread = getattr(sched, "_stop_thread", None)
            if stop_thread is not None and stop_thread.is_alive():
                stop_thread.join(timeout=stop_thread_wait)
                if stop_thread.is_alive():
                    logger.warning("配置 %s 的停止线程未在 %.0fs 内结束，继续销毁",
                                   config_id, stop_thread_wait)
            if getattr(sched, "running", False):
                sched.stop(stop_reason)
            logger.info("已销毁配置 %s 的调度器实例", config_id)
        except Exception as e:
            logger.error("销毁配置 %s 的调度器实例失败: %s", config_id, e, exc_info=e)
        return True

    # ---------------------------------------------------------------- 停机
    def shutdown_all(self, instances: dict, timeout: float = SHUTDOWN_TIMEOUT) -> list[str]:
        """停止全部实例（程序退出路径），返回未能正常收尾的 config_id 列表。"""
        items = self.items(instances)
        if not items:
            return []
        deadline = time.time() + max(0.0, float(timeout))
        failed: list[str] = []
        for config_id, sched in items:
            try:
                if getattr(sched, "running", False):
                    sched.stop("程序退出")
                scan_thread = getattr(sched, "_scan_thread", None)
                while (scan_thread is not None and scan_thread.is_alive()
                       and time.time() < deadline):
                    time.sleep(0.1)
                if scan_thread is not None and scan_thread.is_alive():
                    failed.append(config_id)
            except Exception as e:
                logger.error("停止配置 %s 的调度器失败: %s", config_id, e, exc_info=e)
                failed.append(config_id)
        if failed:
            logger.warning("以下调度器未在 %.1fs 内完成收尾: %s", timeout, failed)
        else:
            logger.info("已停止 %d 个调度器实例", len(items))
        return failed


#: 进程级单例（api 层持有实例字典，registry 提供锁与生命周期逻辑）
scheduler_registry = SchedulerRegistry()


__all__ = ["SHUTDOWN_TIMEOUT", "SchedulerRegistry", "scheduler_registry"]
