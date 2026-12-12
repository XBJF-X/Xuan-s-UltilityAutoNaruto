# -*- coding: utf-8 -*-
"""调度器实例管理器（进程级唯一 owner）。

长期架构（2026-12-11）：
- 实例字典、构造/销毁/停机生命周期、全局运行时快照统一由本类持有；
- API 层只做参数映射，不再持有 ``_schedulers``；
- 全局协调器（RunFinishedCoordinator）只依赖本类的 snapshot/事件接口。

``factory`` 由组合根注入（API 层负责 WS 回调等外部依赖），本模块不反向 import api。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional

from backend.services.scheduler_runtime import (
    RunStateEvent,
    SchedulerRuntimeSnapshot,
)

logger = logging.getLogger("SchedulerManager")

#: 程序退出时等待各实例收尾的默认上限（秒）
SHUTDOWN_TIMEOUT = 5.0

#: 构造 SchedulerService 的工厂：config_id -> SchedulerService
SchedulerFactory = Callable[[str], Any]


class SchedulerManager:
    """调度器实例注册、生命周期与全局状态入口（实例字典的唯一 owner）。"""

    def __init__(self, factory: Optional[SchedulerFactory] = None) -> None:
        self._lock = threading.RLock()
        self._instances: dict[str, Any] = {}
        self._config_locks: dict[str, threading.RLock] = {}
        self._factory = factory
        self._subscribers: list[Callable[[RunStateEvent], None]] = []
        self._event_generation = 0
        self._exit_requested = ""
        self._exit_lock = threading.Lock()
        self._run_finished_snapshot: dict = {}
        self._global_action_pending = False

    # ---------------------------------------------------------------- 配置
    def configure(self, factory: SchedulerFactory) -> None:
        """注入/替换构造工厂（组合根启动时调用；测试可注入假工厂）。"""
        self._factory = factory

    @property
    def lock(self) -> threading.RLock:
        """全局锁（保护实例字典快照/写入）。"""
        return self._lock

    @property
    def instances(self) -> dict[str, Any]:
        """实例字典的受控只读入口（返回同一对象；调用方必须遵守锁约定）。"""
        return self._instances

    def config_lock(self, config_id: str) -> threading.RLock:
        key = str(config_id or "")
        with self._lock:
            lock = self._config_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._config_locks[key] = lock
            return lock

    # ---------------------------------------------------------------- 读
    def peek(self, config_id: str) -> Optional[Any]:
        """只读获取实例，不创建。"""
        with self._lock:
            return self._instances.get(str(config_id or ""))

    def items(self) -> list[tuple[str, Any]]:
        """（config_id, 实例）快照，迭代期间允许其它线程增删。"""
        with self._lock:
            return list(self._instances.items())

    def config_ids(self) -> list[str]:
        with self._lock:
            return list(self._instances.keys())

    def count(self) -> int:
        with self._lock:
            return len(self._instances)

    # ---------------------------------------------------------------- 全局状态/事件
    @property
    def generation(self) -> int:
        """全局事件代数：任何状态事件递增，用于识别 stale 检查。"""
        with self._lock:
            return int(self._event_generation)

    def subscribe(self, callback: Callable[[RunStateEvent], None]) -> Callable[[], None]:
        """订阅运行状态事件；返回取消订阅函数。"""
        with self._lock:
            self._subscribers.append(callback)

        def _unsubscribe() -> None:
            with self._lock:
                try:
                    self._subscribers.remove(callback)
                except ValueError:
                    pass

        return _unsubscribe

    def _publish_event(self, kind: str, config_id: str) -> None:
        """发布一个全局状态事件（只触发全量重算，不携带 finished 集合）。"""
        with self._lock:
            self._event_generation += 1
            event = RunStateEvent(
                kind=str(kind or "state"),
                config_id=str(config_id or ""),
                generation=self._event_generation,
            )
            callbacks = list(self._subscribers)
        for callback in callbacks:
            try:
                callback(event)
            except Exception as e:
                logger.warning("运行状态订阅者异常（config=%s）: %s", config_id, e)

    def _on_service_state(self, snapshot: dict, kind: str) -> None:
        """SchedulerService 的状态回调：转成全局事件并通知订阅者。"""
        config_id = str((snapshot or {}).get("config_id") or "")
        self._publish_event(str(kind or "state"), config_id)

    def request_stop(self, config_id: str, reason: str = "运行结束") -> bool:
        """请求停止指定实例（不等待）；实例不存在/已停止返回 True。"""
        sched = self.peek(config_id)
        if sched is None:
            return True
        try:
            # 已经 IDLE/STOPPED/ERROR 的实例没有扫描线程消费 request_stop；
            # 直接返回，避免 wait_stop_done() 永远等不到事件。
            try:
                status = sched.get_status().get("status", "")
            except Exception:
                status = ""
            if status not in ("starting", "running", "stopping") \
                    and not bool(getattr(sched, "running", False)):
                return True
            request_stop = getattr(sched, "request_stop", None)
            if callable(request_stop):
                request_stop(reason)
                return True
            if getattr(sched, "running", False):
                sched.stop(reason)
            return True
        except Exception as e:
            logger.warning("请求停止配置 %s 失败: %s", config_id, e)
            return False

    def wait_stop_done(self, config_id: str) -> bool:
        """等待指定实例停止收尾；实例不存在/无 API 时按 running 兜底。"""
        sched = self.peek(config_id)
        if sched is None:
            return True
        try:
            try:
                status = sched.get_status().get("status", "")
            except Exception:
                status = ""
            if status not in ("starting", "running", "stopping") \
                    and not bool(getattr(sched, "running", False)):
                return True
            wait = getattr(sched, "wait_stop_done", None)
            if callable(wait):
                return bool(wait())
            return not bool(getattr(sched, "running", False))
        except Exception as e:
            logger.warning("等待配置 %s 停止失败: %s", config_id, e)
            return False

    def request_program_exit(self, reason: str) -> None:
        """全局退出请求：由协调器在全部结束后调用；UI/WS 读取该状态。"""
        with self._exit_lock:
            self._exit_requested = str(reason or "运行结束")
        logger.warning("已请求退出程序：%s", reason)

    @property
    def exit_requested(self) -> str:
        with self._exit_lock:
            return self._exit_requested

    def clear_exit_requested(self) -> None:
        with self._exit_lock:
            self._exit_requested = ""

    @property
    def global_action_pending(self) -> bool:
        with self._lock:
            return self._global_action_pending

    def set_global_action_pending(self, pending: bool) -> None:
        with self._lock:
            self._global_action_pending = bool(pending)

    def set_run_finished_snapshot(self, snapshot: dict) -> None:
        """协调器状态快照（供 API/UI 展示；协调器为唯一写入者）。"""
        with self._exit_lock:
            self._run_finished_snapshot = dict(snapshot or {})

    @property
    def run_finished_snapshot(self) -> dict:
        with self._exit_lock:
            return dict(self._run_finished_snapshot)

    def _snapshot_instance(self, config_id: str, instance: Any) -> SchedulerRuntimeSnapshot:
        try:
            raw = instance.runtime_snapshot()
        except Exception as e:
            logger.debug("读取配置 %s 运行时快照失败: %s", config_id, e)
            raw = {
                "config_id": config_id,
                "status": "error",
                "quiescent": True,
                "active_tasks": 0,
                "pending_activation": False,
                "local_finish_action": "none",
                "generation": 0,
                "error": str(e),
            }
        return SchedulerRuntimeSnapshot(
            config_id=str(raw.get("config_id") or config_id),
            status=str(raw.get("status") or "error"),
            quiescent=bool(raw.get("quiescent")),
            active_tasks=int(raw.get("active_tasks") or 0),
            pending_activation=bool(raw.get("pending_activation")),
            local_finish_action=str(raw.get("local_finish_action") or "none"),
            generation=int(raw.get("generation") or 0),
            participating=bool(raw.get("participating", True)),
            finished_naturally=bool(raw.get("finished_naturally", False)),
            error=str(raw.get("error") or ""),
        )

    def snapshot(self, config_id: str) -> Optional[SchedulerRuntimeSnapshot]:
        instance = self.peek(config_id)
        if instance is None:
            return None
        return self._snapshot_instance(str(config_id), instance)

    def snapshot_all(self) -> list[SchedulerRuntimeSnapshot]:
        """全量实时快照：协调器唯一判据（不缓存 finished 集合）。"""
        items = self.items()
        return [self._snapshot_instance(cid, inst) for cid, inst in items]

    # ---------------------------------------------------------------- 写
    def ensure(self, config_id: str) -> Any:
        """取已有实例；没有则用 factory 构造并登记（每配置互斥）。"""
        key = str(config_id or "")
        with self.config_lock(key):
            existing = self.peek(key)
            if existing is not None:
                return existing
            factory = self._factory
            if factory is None:
                raise RuntimeError("SchedulerManager 未配置 factory")
            instance = factory(key)
            try:
                instance._on_run_state_change = self._on_service_state
            except Exception:
                logger.debug("配置 %s 的实例不支持运行状态回调", key)
            with self._lock:
                current = self._instances.get(key)
                if current is not None:
                    return current
                self._instances[key] = instance
            logger.info("已创建配置 %s 的调度器实例", key)
            self._publish_event("created", key)
            return instance

    def put(self, config_id: str, instance: Any) -> None:
        """测试/特殊装配用：直接登记实例（生产路径应走 ensure）。"""
        key = str(config_id or "")
        with self._lock:
            self._instances[key] = instance
        self._publish_event("created", key)

    def discard(self, config_id: str) -> Optional[Any]:
        """从字典摘除实例并返回（不负责停止）。"""
        key = str(config_id or "")
        with self._lock:
            instance = self._instances.pop(key, None)
        if instance is not None:
            self._publish_event("destroyed", key)
        return instance

    def destroy(self, config_id: str, *, stop_reason: str = "配置删除",
                stop_thread_wait: float = 5.0) -> bool:
        """摘除并同步停止实例（删除配置/换串口前必须收干净）。"""
        key = str(config_id or "")
        sched = self.discard(key)
        if sched is None:
            return False
        try:
            stop_thread = getattr(sched, "_stop_thread", None)
            if stop_thread is not None and stop_thread.is_alive():
                stop_thread.join(timeout=stop_thread_wait)
                if stop_thread.is_alive():
                    logger.warning("配置 %s 的停止线程未在 %.0fs 内结束，继续销毁",
                                   key, stop_thread_wait)
            if getattr(sched, "running", False):
                sched.stop(stop_reason)
            logger.info("已销毁配置 %s 的调度器实例", key)
        except Exception as e:
            logger.error("销毁配置 %s 的调度器实例失败: %s", key, e, exc_info=e)
        return True

    # ---------------------------------------------------------------- 停机
    def shutdown_all(self, reason: str = "程序退出",
                     timeout: float = SHUTDOWN_TIMEOUT) -> list[str]:
        """停止全部实例（程序退出路径），返回未能正常收尾的 config_id。"""
        items = self.items()
        if not items:
            return []
        deadline = time.monotonic() + max(0.0, float(timeout))
        failed: list[str] = []
        for config_id, sched in items:
            try:
                if getattr(sched, "running", False):
                    sched.stop(reason)
                scan_thread = getattr(sched, "_scan_thread", None)
                while (scan_thread is not None and scan_thread.is_alive()
                       and time.monotonic() < deadline):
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


# ---------------------------------------------------------------- 进程级单例
_MANAGER: Optional[SchedulerManager] = None
_MANAGER_LOCK = threading.Lock()


def configure_scheduler_manager(factory: Optional[SchedulerFactory] = None,
                                *, reset: bool = False) -> SchedulerManager:
    """获取/配置进程级 Manager（组合根调用；测试可 reset）。"""
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None or reset:
            _MANAGER = SchedulerManager(factory)
        elif factory is not None:
            _MANAGER.configure(factory)
        return _MANAGER


def get_scheduler_manager() -> SchedulerManager:
    """取得进程级 Manager（未配置时返回空 Manager，由组合根稍后 configure）。"""
    return configure_scheduler_manager()


__all__ = [
    "SchedulerManager", "SchedulerFactory", "SHUTDOWN_TIMEOUT",
    "configure_scheduler_manager", "get_scheduler_manager",
]
