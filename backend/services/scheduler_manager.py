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
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from backend.core.legacy.Control.adb_bootstrap import (
    normalize_serial,
    serial_aliases,
)
from backend.services.scheduler_runtime import (
    RunStateEvent,
    SchedulerRuntimeSnapshot,
)

logger = logging.getLogger("SchedulerManager")

#: 程序退出时等待各实例收尾的默认上限（秒）
SHUTDOWN_TIMEOUT = 5.0

#: 构造 SchedulerService 的工厂：config_id -> SchedulerService
SchedulerFactory = Callable[[str], Any]

#: 串口租约检查/释放的 watcher 轮询间隔（秒）
SERIAL_LEASE_WATCH_INTERVAL = 1.0


@dataclass
class SerialLease:
    """一个配置对某个设备串口的启动租约（Manager 内部状态）。"""

    config_id: str
    serial: str
    aliases: frozenset[str]
    state: str = "starting"
    acquired_at: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class SerialConflict:
    """同一串口已被另一个调度器占用时的结构化结果。"""

    serial: str
    owner_config_id: str
    owner_serial: str
    owner_state: str

    def as_detail(self) -> str:
        owner = self.owner_config_id or "未知配置"
        state = self.owner_state or "占用中"
        return (f"串口 {self.serial} 已被配置 {owner} 的调度器占用"
                f"（状态={state}），不能同时启动两个调度器")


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
        #: 正在停止/销毁/删除的配置：禁止新的 start/租约竞争（H-04）。
        self._closing: set[str] = set()
        # 串口租约：config_id -> SerialLease。检查/预占/释放全部在 _lock 内。
        self._serial_leases: dict[str, SerialLease] = {}
        self._lease_watcher: Optional[threading.Thread] = None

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
                if status == "error":
                    stop_async = getattr(sched, "stop_async", None)
                    if callable(stop_async):
                        outcome = stop_async(reason)
                        return bool(getattr(outcome, "ok", False)) or \
                            getattr(outcome, "code", "") == "already_stopping"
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
                if status != "error":
                    return True
            wait = getattr(sched, "wait_stop_done", None)
            if callable(wait):
                return bool(wait())
            if status not in ("starting", "running", "stopping", "error") \
                    and not bool(getattr(sched, "running", False)):
                return True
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

    # ---------------------------------------------------------------- 串口租约
    #
    # 多配置同时启动必须互斥：同一个设备串口只允许一个调度器占用。
    # 检查与预占在 Manager._lock 内完成，避免两个启动请求同时看到“空闲”。
    # ----------------------------------------------------------------
    @staticmethod
    def _instance_status(instance: Any) -> str:
        try:
            status = instance.get_status().get("status", "")
            if status:
                return str(status)
        except Exception:
            pass
        try:
            status = instance.runtime_snapshot().get("status", "")
            if status:
                return str(status)
        except Exception:
            pass
        return ""

    def _instance_active(self, instance: Any) -> bool:
        """实例是否仍可能持有设备（STARTING/RUNNING/STOPPING/ERROR 都算）。"""
        status = self._instance_status(instance)
        if status in ("starting", "running", "stopping"):
            return True
        if bool(getattr(instance, "running", False)):
            return True
        for attr in ("_start_thread", "_stop_thread", "_scan_thread"):
            thread = getattr(instance, attr, None)
            try:
                if thread is not None and thread.is_alive():
                    return True
            except Exception:
                pass
        # device 还在 = 停止收尾未完成，仍然占用串口
        return (getattr(instance, "device", None) is not None
                or getattr(instance, "operationer", None) is not None
                or getattr(instance, "watchdog", None) is not None)

    def _instance_serial_text(self, instance: Any) -> str:
        """实例当前用于租约比较的实际串口；LD/MuMu 不回退旧手动配置。"""
        for attr in ("configured_serial", "_device_serial"):
            getter = getattr(instance, attr, None)
            if callable(getter):
                try:
                    text = normalize_serial(getter())
                    if text:
                        return text
                except Exception:
                    pass
        try:
            runtime = getattr(instance, "device_runtime", None)
            text = normalize_serial(runtime.device_serial() if runtime else "")
            if text:
                return text
        except Exception:
            pass
        try:
            from backend.core.emulator_env import detect_emulator_kind
            config = getattr(instance, "config", None)
            if (config is not None
                    and detect_emulator_kind(config) not in ("ld", "mumu")):
                text = normalize_serial(config.get_config("串口", ""))
            else:
                text = ""
            if text:
                return text
        except Exception:
            pass
        return ""

    def _instance_aliases(self, instance: Any) -> set[str]:
        """配置串口 + 实际控制串口的全部别名。"""
        texts: list[str] = []
        configured = self._instance_serial_text(instance)
        if configured:
            texts.append(configured)
        for attr in ("active_serial",):
            getter = getattr(instance, attr, None)
            if callable(getter):
                try:
                    text = normalize_serial(getter())
                    if text:
                        texts.append(text)
                except Exception:
                    pass
        try:
            from backend.core.control_health import resolve_control_serial
            text = normalize_serial(resolve_control_serial(
                getattr(instance, "device", None)))
            if text:
                texts.append(text)
        except Exception:
            pass
        aliases: set[str] = set()
        for text in texts:
            aliases |= serial_aliases(text)
        return aliases

    def _prune_leases_locked(self) -> None:
        """清理实例已停止/不存在但仍残留的租约。"""
        for config_id, lease in list(self._serial_leases.items()):
            instance = self._instances.get(config_id)
            if instance is None:
                self._serial_leases.pop(config_id, None)
                logger.info("释放配置 %s 的串口租约（实例不存在，串口=%s）",
                            config_id, lease.serial)
                continue
            if not self._instance_active(instance):
                self._serial_leases.pop(config_id, None)
                logger.info("释放配置 %s 的串口租约（调度器已停止，串口=%s）",
                            config_id, lease.serial)
                continue
            aliases = self._instance_aliases(instance)
            if aliases:
                lease.aliases = frozenset(set(lease.aliases) | aliases)
            state = self._instance_status(instance)
            if state:
                lease.state = state

    def _conflict_locked(self, config_id: str, serial: str,
                         aliases: set[str]) -> Optional[SerialConflict]:
        for owner, lease in self._serial_leases.items():
            if owner == config_id:
                continue
            if set(lease.aliases) & aliases:
                return SerialConflict(serial=serial, owner_config_id=owner,
                                      owner_serial=lease.serial,
                                      owner_state=lease.state)
        for owner, instance in self._instances.items():
            if owner == config_id:
                continue
            if not self._instance_active(instance):
                continue
            other = self._instance_aliases(instance)
            if other & aliases:
                return SerialConflict(
                    serial=serial, owner_config_id=owner,
                    owner_serial=self._instance_serial_text(instance),
                    owner_state=self._instance_status(instance) or "active")
        return None

    def check_serial_conflict(self, config_id: str,
                              serial: str) -> Optional[SerialConflict]:
        """只读检查串口是否被其他调度器占用（供启动预检/UI）。"""
        text = normalize_serial(serial)
        if not text:
            return None
        aliases = serial_aliases(text)
        with self._lock:
            owner_key = str(config_id or "")
            if owner_key in self._closing:
                return SerialConflict(
                    serial=text, owner_config_id=owner_key,
                    owner_serial=text, owner_state="closing")
            self._prune_leases_locked()
            return self._conflict_locked(str(config_id or ""), text, aliases)

    def reserve_serial(self, config_id: str,
                       serial: str) -> Optional[SerialConflict]:
        """原子检查并预占串口；成功返回 None，冲突返回 SerialConflict。"""
        key = str(config_id or "")
        text = normalize_serial(serial)
        if not text:
            return None
        aliases = serial_aliases(text)
        with self._lock:
            if key in self._closing:
                return SerialConflict(
                    serial=text, owner_config_id=key,
                    owner_serial=text, owner_state="closing")
            self._prune_leases_locked()
            existing = self._serial_leases.get(key)
            if existing is not None:
                if set(existing.aliases) == aliases:
                    return None
                self._serial_leases.pop(key, None)
            conflict = self._conflict_locked(key, text, aliases)
            if conflict is not None:
                return conflict
            self._serial_leases[key] = SerialLease(
                config_id=key, serial=text, aliases=frozenset(aliases))
            self._ensure_lease_watcher_locked()
            logger.info("配置 %s 已预占串口 %s", key, text)
        return None

    def release_serial(self, config_id: str, reason: str = "") -> bool:
        """释放配置的串口租约（幂等）。"""
        key = str(config_id or "")
        with self._lock:
            lease = self._serial_leases.pop(key, None)
        if lease is not None:
            logger.info("释放配置 %s 的串口租约（串口=%s%s）", key, lease.serial,
                        f"，原因={reason}" if reason else "")
            return True
        return False

    def serial_leases(self) -> dict[str, dict]:
        """当前租约快照（诊断/UI 用）。"""
        with self._lock:
            return {
                cid: {"serial": lease.serial,
                      "state": lease.state,
                      "aliases": sorted(lease.aliases),
                      "acquired_at": lease.acquired_at}
                for cid, lease in self._serial_leases.items()
            }

    def _ensure_lease_watcher_locked(self) -> None:
        thread = self._lease_watcher
        if thread is not None and thread.is_alive():
            return
        self._lease_watcher = threading.Thread(
            target=self._lease_watch_loop, name="scheduler-serial-leases",
            daemon=True)
        self._lease_watcher.start()

    def _lease_watch_loop(self) -> None:
        while True:
            time.sleep(SERIAL_LEASE_WATCH_INTERVAL)
            try:
                with self._lock:
                    self._prune_leases_locked()
            except Exception as e:
                logger.warning("串口租约 watcher 异常（继续运行）: %s", e)

    def _spawn_lease_release_waiter(self, config_id: str) -> None:
        key = str(config_id or "")
        instance = self.peek(key)

        def _wait() -> None:
            ok = False
            try:
                wait = getattr(instance, "wait_stop_done", None)
                if callable(wait):
                    ok = bool(wait())
                else:
                    ok = not bool(getattr(instance, "running", False))
            except Exception as e:
                logger.debug("等待配置 %s 停止完成失败: %s", key, e)
            finally:
                if ok:
                    self.release_serial(key, "停止收尾完成")
                else:
                    logger.warning("配置 %s 停止收尾失败/超时，保留串口租约", key)

        threading.Thread(target=_wait, name=f"serial-release-{key}",
                         daemon=True).start()

    def start_scheduler(self, config_id: str):
        """Manager 统一启动入口：先做串口互斥，再启动。"""
        from backend.services.scheduler_service import (
            START_CODE_ALREADY_RUNNING, START_CODE_SERIAL_CONFLICT,
            START_CODE_SERIAL_MISSING, StartOutcome,
        )

        key = str(config_id or "")
        # 快速拒绝：destroy/shutdown 持有 config_lock 等待慢收尾期间，新 start
        # 不能排队等待（会在数组/租约上产生竞争窗口），直接明确拒绝。
        with self._lock:
            if key in self._closing:
                return StartOutcome(
                    ok=False, code=START_CODE_ALREADY_RUNNING,
                    detail="该配置的调度器正在停止/销毁中，请稍后再启动")
            if self._global_action_pending:
                return StartOutcome(
                    ok=False, code="global_action_pending",
                    detail="程序正在执行全局结束动作，已拒绝启动调度器")
        with self.config_lock(key):
            with self._lock:
                if key in self._closing:
                    return StartOutcome(
                        ok=False, code=START_CODE_ALREADY_RUNNING,
                        detail="该配置的调度器正在停止/销毁中，请稍后再启动")
                if self._global_action_pending:
                    return StartOutcome(
                        ok=False, code="global_action_pending",
                        detail="程序正在执行全局结束动作，已拒绝启动调度器")
            sched = self.ensure(key)
            serial = ""
            resolution_note = ""
            target = None
            # 启动前只接受目标实例的真实监听串口（LD/MuMu）；没有实际监听事实
            # 就提示先启动实例，不再按预期串口/旧手动值放行或判冲突。
            try:
                from backend.core.emulator_ports import resolve_target

                target = resolve_target(getattr(sched, "config", None))
                resolution_note = str(getattr(target, "note", "") or "")
                if target.conflict:
                    logger.warning("配置 %s 启动被实际实例/配置不一致拦截：%s",
                                   key, target.conflict)
                    return StartOutcome(
                        ok=False, code=START_CODE_SERIAL_CONFLICT,
                        detail=target.conflict)
                family = str(getattr(target, "family", "") or "")
                if family in ("ld", "mumu"):
                    if not target.actual_serial:
                        detail = (str(getattr(target, "note", "") or "")
                                  or "尚未确认模拟器实例的实际监听串口")
                        logger.warning("配置 %s 启动被实例监听端口检查拦截：%s",
                                       key, detail)
                        return StartOutcome(
                            ok=False, code=START_CODE_SERIAL_MISSING,
                            detail=detail)
                    serial = target.actual_serial
                else:
                    serial = (str(target.actual_serial or "")
                              or self._instance_serial_text(sched))
            except Exception as e:
                logger.debug("实际监听串口解析失败: %s", e)
            if not serial:
                detail = "配置未填写串口，无法检查串口占用，已拒绝启动"
                if resolution_note:
                    detail = f"{detail}（{resolution_note}）"
                return StartOutcome(
                    ok=False, code=START_CODE_SERIAL_MISSING,
                    detail=detail)
            conflict = self.reserve_serial(key, serial)
            if conflict is not None:
                detail = conflict.as_detail()
                logger.warning("配置 %s 启动被串口互斥拦截：%s", key, detail)
                return StartOutcome(
                    ok=False, code=START_CODE_SERIAL_CONFLICT, detail=detail)
            if target is not None:
                if resolution_note:
                    logger.info("配置 %s 串口解析：%s", key, resolution_note)
                setter = getattr(sched, "set_start_target", None)
                if callable(setter):
                    try:
                        setter(target)
                    except Exception as e:
                        logger.debug("配置 %s 启动快照注入失败（由服务层兜底解析）: %s",
                                     key, e)
            try:
                outcome = sched.start_async()
            except Exception:
                self.release_serial(key, "启动异常")
                raise
            if outcome.ok:
                with self._lock:
                    lease = self._serial_leases.get(key)
                    if lease is not None:
                        lease.state = "starting"
                return outcome
            # 同一配置已经在启动/运行/停止中：保留租约，交给已活跃实例；
            # 其它失败（版本/环境/设备等）立即释放，允许用户重试。
            if outcome.code not in (START_CODE_ALREADY_RUNNING,
                                    "already_stopping"):
                self.release_serial(key, f"启动未受理:{outcome.code}")
            return outcome

    def stop_scheduler(self, config_id: str, reason: str = "用户手动停止"):
        """Manager 统一停止入口：停止完成后释放串口租约。"""
        key = str(config_id or "")
        sched = self.peek(key)
        if sched is None:
            self.release_serial(key, "调度器不存在")
            return None
        outcome = sched.stop_async(reason)
        if outcome.ok:
            self._spawn_lease_release_waiter(key)
        elif outcome.code not in ("already_stopping",):
            # 未在运行/未受理：租约不应继续占着
            self.release_serial(key, f"停止未受理:{outcome.code}")
        return outcome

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

    def stop_instance_and_finalize(self, config_id: str, reason: str = "",
                                   deadline: Optional[float] = None, *,
                                   timeout: float = SHUTDOWN_TIMEOUT,
                                   discard: bool = True,
                                   preserve_closing: bool = False
                                   ) -> tuple[bool, str]:
        """统一同步停机原语（H-04/H-05）。

        先标记 closing 阻止新 start/租约竞争，再取消启动或等待停止收尾；只有
        启动/停止线程退出且设备/模拟器收尾完成，才摘除实例、发布 destroyed
        并释放租约。超时/失败保留实例与租约并返回明确失败原因。
        """
        key = str(config_id or "")
        if deadline is None:
            deadline = time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            sched = self._instances.get(key)
            if sched is None:
                if not preserve_closing:
                    self._closing.discard(key)
                return True, ""
            self._closing.add(key)
        error = ""
        try:
            active = self._instance_active(sched)
            stop_async = getattr(sched, "stop_async", None)
            if callable(stop_async):
                try:
                    outcome = stop_async(reason)
                except Exception as e:
                    return False, f"停止受理异常: {type(e).__name__}: {e}"
                ok = bool(getattr(outcome, "ok", False))
                code = str(getattr(outcome, "code", "") or "")
                detail = str(getattr(outcome, "detail", "") or "")
                if not ok and code != "not_running":
                    return False, f"停止未受理: {detail or code}"
                if not ok and code == "not_running" and active:
                    return False, f"停止未受理: {detail or code}"
            else:
                stop = getattr(sched, "stop", None)
                status = self._instance_status(sched)
                stop_thread = getattr(sched, "_stop_thread", None)
                need_stop = (
                    bool(getattr(sched, "running", False))
                    or status in ("starting", "running", "error")
                    or (stop_thread is None and active)
                )
                if callable(stop) and need_stop:
                    holder: dict[str, Any] = {"error": None}

                    def _sync_stop() -> None:
                        try:
                            stop(reason)
                        except BaseException as exc:  # noqa: BLE001 - 报告给调用线程
                            holder["error"] = exc

                    worker = threading.Thread(
                        target=_sync_stop, name=f"manager-stop-{key}", daemon=True)
                    worker.start()
                    worker.join(timeout=max(0.0, deadline - time.monotonic()))
                    if worker.is_alive():
                        return False, "停止操作超时未返回"
                    if holder["error"] is not None:
                        return False, f"停止异常: {type(holder['error']).__name__}: {holder['error']}"
                elif not callable(stop) and active:
                    return False, "实例不支持停止"

            while True:
                threads_alive = []
                for attr in ("_start_thread", "_stop_thread", "_scan_thread"):
                    thread = getattr(sched, attr, None)
                    try:
                        if thread is not None and thread.is_alive():
                            threads_alive.append(attr)
                    except Exception:
                        pass
                stop_error = str(getattr(sched, "_stop_done_error", "") or "")
                active_now = self._instance_active(sched)
                stop_thread = getattr(sched, "_stop_thread", None)
                stop_thread_alive = False
                try:
                    stop_thread_alive = bool(
                        stop_thread is not None and stop_thread.is_alive())
                except Exception:
                    stop_thread_alive = True
                if stop_error and not stop_thread_alive:
                    error = f"停止收尾失败: {stop_error}"
                    break
                if not threads_alive and not active_now:
                    if stop_error:
                        error = f"停止收尾失败: {stop_error}"
                    break
                if time.monotonic() >= deadline:
                    remain = ",".join(threads_alive) or "资源未释放"
                    error = f"停止超时（未完成：{remain}）"
                    break
                time.sleep(0.01)
            if error:
                logger.error("配置 %s 调度器停止失败（保留实例与串口租约）：%s",
                             key, error)
                return False, error
            if discard:
                removed = False
                with self._lock:
                    if self._instances.get(key) is sched:
                        self._instances.pop(key, None)
                        removed = True
                if removed:
                    self._publish_event("destroyed", key)
            self.release_serial(key, reason or "停止收尾完成")
            return True, ""
        finally:
            if not preserve_closing:
                with self._lock:
                    self._closing.discard(key)

    def destroy(self, config_id: str, *, stop_reason: str = "配置删除",
                stop_thread_wait: float = 5.0) -> bool:
        """停止收尾后才摘除实例并释放租约；失败保留原实例与原租约。"""
        key = str(config_id or "")
        with self.config_lock(key):
            if self.peek(key) is None:
                return False
            ok, error = self.stop_instance_and_finalize(
                key, stop_reason, timeout=stop_thread_wait)
            if not ok:
                logger.error("销毁配置 %s 的调度器实例失败（实例保留）：%s",
                             key, error)
                return False
            logger.info("已销毁配置 %s 的调度器实例", key)
            return True

    # ---------------------------------------------------------------- 停机
    def shutdown_all(self, reason: str = "程序退出",
                     timeout: float = SHUTDOWN_TIMEOUT) -> list[str]:
        """停止全部实例（程序退出路径），返回未能正常收尾的 config_id。"""
        items = self.items()
        if not items:
            return []
        keys = [str(cid or "") for cid, _sched in items]
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            self._closing.update(keys)
        failed: list[str] = []
        try:
            for config_id, _sched in items:
                key = str(config_id or "")
                ok, error = self.stop_instance_and_finalize(
                    key, reason, deadline=deadline, discard=True,
                    preserve_closing=True)
                if not ok:
                    logger.error("停止配置 %s 的调度器失败（保留实例与租约）：%s",
                                 key, error)
                    failed.append(key)
        finally:
            with self._lock:
                for key in keys:
                    self._closing.discard(key)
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
    "SerialConflict", "SerialLease", "SERIAL_LEASE_WATCH_INTERVAL",
    "configure_scheduler_manager", "get_scheduler_manager",
]
