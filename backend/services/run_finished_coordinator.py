# -*- coding: utf-8 -*-
"""全局运行结束协调器（方案 B）。

设计约束（2026-12-11 用户确认）：
- 事件只是触发器，不保存权威 finished 集合；
- 每次 evaluate 都从 SchedulerManager.snapshot_all() 重新读取实时状态；
- 全局动作执行前二次校验，执行中收到新的 start 事件则取消；
- 单配置动作：none / close_scheduler / close_emulator；
- 全局动作：none / close_program / shutdown；
- 模拟器关闭失败时记录错误但继续关程序/关机（关机交给 OS 兜底）；
- 未启动过的配置不在 Manager 实例表中，自然不参与判定。
"""
from __future__ import annotations

import logging
import queue
import threading
from typing import Any, Callable, Optional

from backend.services.scheduler_runtime import (
    EVENT_FINISHED,
    EVENT_STARTED,
    RunStateEvent,
    SchedulerRuntimeSnapshot,
)

logger = logging.getLogger("RunFinishedCoordinator")

GLOBAL_NONE = "none"
GLOBAL_CLOSE_PROGRAM = "close_program"
GLOBAL_SHUTDOWN = "shutdown"
GLOBAL_ACTIONS = (GLOBAL_NONE, GLOBAL_CLOSE_PROGRAM, GLOBAL_SHUTDOWN)

LOCAL_NONE = "none"
LOCAL_CLOSE_SCHEDULER = "close_scheduler"
LOCAL_CLOSE_EMULATOR = "close_emulator"
LOCAL_ACTIONS = (LOCAL_NONE, LOCAL_CLOSE_SCHEDULER, LOCAL_CLOSE_EMULATOR)

STATE_IDLE = "idle"
STATE_WAITING = "waiting"
STATE_READY = "ready"
STATE_EXECUTING = "executing"
STATE_DONE = "done"
STATE_FAILED = "failed"


def _default_global_action() -> str:
    try:
        from backend.services.settings_service import SettingsService
        value = str(SettingsService().get(
            "助手设置", "结束后执行", GLOBAL_NONE) or "").strip().lower()
        return value if value in GLOBAL_ACTIONS else GLOBAL_NONE
    except Exception as e:
        logger.warning("读取全局结束后执行失败，按 none 处理: %s", e)
        return GLOBAL_NONE


def _default_shutdown() -> bool:
    try:
        import xuan_process as xp
        done = xp.run_hidden(["shutdown", "/s", "/t", "0"],
                             capture_output=True, timeout=10)
        return int(getattr(done, "returncode", 1) or 0) == 0
    except Exception as e:
        logger.error("执行关机命令失败: %s", e)
        return False


class RunFinishedCoordinator:
    """全局结束动作协调器（线程安全、事件驱动、全量实时检查）。"""

    def __init__(self, manager: Any, *,
                 settings_fn: Optional[Callable[[], str]] = None,
                 shutdown_fn: Optional[Callable[[], bool]] = None,
                 exit_fn: Optional[Callable[[str], None]] = None,
                 flush_logs_fn: Optional[Callable[[], None]] = None,
                 autostart: bool = True) -> None:
        self.manager = manager
        self._settings_fn = settings_fn or _default_global_action
        self._shutdown_fn = shutdown_fn or _default_shutdown
        self._exit_fn = exit_fn or manager.request_program_exit
        self._flush_logs_fn = flush_logs_fn or self._default_flush_logs
        self._lock = threading.RLock()
        self._event_queue: queue.Queue[RunStateEvent] = queue.Queue()
        self._wake = threading.Event()
        self._stop_event = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._state = STATE_IDLE
        self._last_error = ""
        self._waiting: dict[str, str] = {}
        self._cancel_requested = False
        self._action_done = False
        self._last_action = GLOBAL_NONE
        self._pending_local: set[str] = set()
        self._closed_emulators: set[str] = set()
        self._unsubscribe = manager.subscribe(self._on_event)
        if autostart:
            self.start()

    # ---------------------------------------------------------------- 生命周期
    def start(self) -> None:
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stop_event.clear()
            self._worker = threading.Thread(
                target=self._run, name="run-finished-coordinator", daemon=True)
            self._worker.start()

    def close(self) -> None:
        self._stop_event.set()
        self._wake.set()
        try:
            self._unsubscribe()
        except Exception:
            pass
        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=3.0)
        self._worker = None

    # ---------------------------------------------------------------- 事件
    def _on_event(self, event: RunStateEvent) -> None:
        with self._lock:
            if event.kind == EVENT_STARTED:
                # 新配置启动：取消待执行的全局动作，重置一轮；
                # 上一轮已关闭的模拟器标记失效（用户可能手动重启了模拟器）。
                self._cancel_requested = True
                self._action_done = False
                self._closed_emulators.discard(event.config_id)
            self._event_queue.put(event)
        self._wake.set()

    def _drain_events(self) -> list[RunStateEvent]:
        events = []
        while True:
            try:
                events.append(self._event_queue.get_nowait())
            except queue.Empty:
                break
        return events

    def _run(self) -> None:
        while not self._stop_event.is_set():
            self._wake.wait(timeout=0.5)
            self._wake.clear()
            if self._stop_event.is_set():
                return
            events = self._drain_events()
            if not events:
                continue
            try:
                self.evaluate(events=events)
            except Exception as e:
                logger.error("运行结束协调器 evaluate 异常: %s", e, exc_info=True)
                self._set_state(STATE_FAILED, str(e))

    # ---------------------------------------------------------------- 状态
    def _set_state(self, state: str, error: str = "") -> None:
        with self._lock:
            self._state = state
            if error:
                self._last_error = error
            snapshot = {
                "state": self._state,
                "pending_action": self._last_action,
                "waiting": dict(self._waiting),
                "error": self._last_error,
                "pending_local": sorted(self._pending_local),
            }
        try:
            self.manager.set_run_finished_snapshot(snapshot)
        except Exception:
            pass

    def _set_waiting(self, reasons: dict[str, str]) -> None:
        with self._lock:
            self._waiting = dict(reasons)
            self._state = STATE_WAITING
            snapshot = {
                "state": self._state,
                "pending_action": self._last_action,
                "waiting": dict(self._waiting),
                "error": self._last_error,
                "pending_local": sorted(self._pending_local),
            }
        try:
            self.manager.set_run_finished_snapshot(snapshot)
        except Exception:
            pass

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "state": self._state,
                "pending_action": self._last_action,
                "waiting": dict(self._waiting),
                "error": self._last_error,
                "pending_local": sorted(self._pending_local),
            }

    # ---------------------------------------------------------------- 主评估
    def evaluate(self, events: Optional[list[RunStateEvent]] = None) -> None:
        """全量实时检查；可由 worker 或测试同步调用。

        不缓存 finished；只看 manager.snapshot_all() 的当前结果。
        """
        action = self._settings_fn()
        if action not in GLOBAL_ACTIONS:
            action = GLOBAL_NONE
        with self._lock:
            self._last_action = action
        generation_before = int(getattr(self.manager, "generation", 0))
        snapshots = [s for s in self.manager.snapshot_all() if s.participating]
        if int(getattr(self.manager, "generation", 0)) != generation_before:
            # 读取快照期间有状态变化：下一次事件会重新全量检查。
            return
        if not snapshots:
            self._set_state(STATE_IDLE)
            return

        # 先执行本事件触发的局部动作（若还没有执行过）。
        for event in (events or []):
            if event.kind == EVENT_FINISHED:
                self._run_local_action(event.config_id)

        if action == GLOBAL_NONE:
            self._set_state(STATE_IDLE)
            return

        with self._lock:
            if self._pending_local:
                self._set_waiting({cid: "本地结束动作执行中"
                                   for cid in self._pending_local})
                return
            if self._action_done and self._state in (STATE_DONE, STATE_EXECUTING):
                return
            if self._cancel_requested:
                # 新的启动事件使上一轮“READY”作废；本次不再立即动作，
                # 等下一次事件重新做全量检查。
                self._cancel_requested = False
                self._action_done = False
                self._set_waiting({"*": "检测到新的启动事件，等待其稳定"})
                return

        # 只有“自然结束”的配置才算结束：
        # - quiescent 也可能是用户手动停止/框架错误停止，不能触发结束后动作；
        # - natural_end = quiescent 且 finished_naturally。
        def _natural_end(s) -> bool:
            return bool(s.quiescent and s.finished_naturally)

        busy = {s.config_id: s.status for s in snapshots if not _natural_end(s)}
        if busy:
            self._cancel_requested = False
            self._action_done = False
            self._set_waiting(busy)
            return

        # 二次全量检查（关键：避免检查后状态变化）。
        generation_before = int(getattr(self.manager, "generation", 0))
        snapshots2 = [s for s in self.manager.snapshot_all() if s.participating]
        if int(getattr(self.manager, "generation", 0)) != generation_before:
            self._set_waiting({"*": "状态在检查期间发生变化，等待下一次事件"})
            return
        busy2 = {s.config_id: s.status for s in snapshots2 if not _natural_end(s)}
        if busy2:
            self._set_waiting(busy2)
            return

        with self._lock:
            if self._state == STATE_EXECUTING:
                return
            self._state = STATE_READY
        self._execute_global(action, snapshots2)

    # ---------------------------------------------------------------- 局部动作
    def _run_local_action(self, config_id: str) -> None:
        snap = self.manager.snapshot(config_id)
        if snap is None:
            return
        action = snap.local_finish_action
        if action == LOCAL_NONE:
            return
        with self._lock:
            if config_id in self._pending_local:
                return
            self._pending_local.add(config_id)
        prepared = False
        sched = self.manager.peek(config_id)
        prepare = getattr(sched, "prepare_close_emulator_on_stop", None)
        if action == LOCAL_CLOSE_EMULATOR and callable(prepare):
            try:
                prepare("本配置运行结束")
                prepared = True
            except Exception as e:
                logger.warning("配置 %s 预登记关闭模拟器失败: %s", config_id, e)
        try:
            if not self.manager.request_stop(config_id, "运行结束：关闭本配置调度器"):
                logger.error("配置 %s 请求停止失败，取消本地结束动作", config_id)
                cancel = getattr(sched, "cancel_prepared_close_emulator_on_stop", None)
                if prepared and callable(cancel):
                    cancel()
                return
            if not self.manager.wait_stop_done(config_id):
                logger.error("配置 %s 停止收尾失败，取消本地结束动作", config_id)
                return
            if action == LOCAL_CLOSE_EMULATOR:
                # M-08：服务在 _mark_stop_done 前已完成关闭（租约仍归本配置）；
                # 若服务未真正进入停止流程（已空闲/旧替身），再走协调器兜底关闭。
                if prepared and getattr(sched, "emulator_close_attempted_for_stop", False):
                    if getattr(sched, "emulator_close_succeeded_for_stop", False):
                        self._closed_emulators.add(config_id)
                    else:
                        logger.error("配置 %s 停止收尾关闭模拟器失败", config_id)
                else:
                    cancel = getattr(sched, "cancel_prepared_close_emulator_on_stop", None)
                    if prepared and callable(cancel):
                        cancel()
                    self._close_emulator(config_id)
        finally:
            with self._lock:
                self._pending_local.discard(config_id)

    # ---------------------------------------------------------------- 模拟器
    def _close_emulator(self, config_id: str) -> bool:
        if config_id in self._closed_emulators:
            return True
        sched = self.manager.peek(config_id)
        if sched is None:
            return True
        if getattr(sched, "emulator_close_attempted_for_stop", False):
            ok = bool(getattr(sched, "emulator_close_succeeded_for_stop", False))
            if ok:
                self._closed_emulators.add(config_id)
            else:
                logger.error("配置 %s 模拟器已在停止收尾中尝试关闭但失败", config_id)
            return ok
        cfg = getattr(sched, "config", None)
        if cfg is None:
            logger.warning("配置 %s 没有 config，无法关闭模拟器", config_id)
            return False
        try:
            from backend.services.emulator_control import EmulatorController
            emulator = EmulatorController.from_config(cfg)
            if not emulator.supported:
                logger.warning("配置 %s 模拟器不支持实例关闭：%s",
                               config_id, emulator.describe())
                return False
            ok, message = emulator.stop()
            if ok:
                self._closed_emulators.add(config_id)
                logger.info("配置 %s 已关闭模拟器：%s", config_id, message)
            else:
                logger.error("配置 %s 关闭模拟器失败：%s", config_id, message)
            return bool(ok)
        except Exception as e:
            logger.error("配置 %s 关闭模拟器异常: %s", config_id, e, exc_info=True)
            return False

    def _close_emulators(self, snapshots: list[SchedulerRuntimeSnapshot]) -> None:
        """全局动作：关闭本次参与运行的**所有**模拟器。

        不再参考独立配置的 `local_finish_action`：独立配置的结束后行为只负责
        它自己的调度收尾，不能同时决定全局关闭程序时关哪些模拟器。
        """
        for snap in snapshots:
            # 失败按用户确认：记录错误，继续执行全局动作。
            self._close_emulator(snap.config_id)

    # ---------------------------------------------------------------- 全局动作
    def _execute_global(self, action: str,
                        snapshots: list[SchedulerRuntimeSnapshot]) -> None:
        with self._lock:
            if self._cancel_requested:
                self._cancel_requested = False
                self._set_state(STATE_WAITING)
                return
            self._state = STATE_EXECUTING
            self._last_action = action
            try:
                self.manager.set_global_action_pending(True)
            except Exception:
                pass
        try:
            prepared: list[Any] = []
            # 1) 停全部（含本配置级 none 的实例）
            for snap in snapshots:
                sched = self.manager.peek(snap.config_id)
                prepare = getattr(sched, "prepare_close_emulator_on_stop", None)
                if callable(prepare):
                    try:
                        prepare("全局运行结束动作")
                        prepared.append(sched)
                    except Exception as e:
                        logger.warning("配置 %s 预登记关闭模拟器失败: %s",
                                       snap.config_id, e)
                if not self.manager.request_stop(snap.config_id, "全局运行结束动作"):
                    raise RuntimeError(f"配置 {snap.config_id} 请求停止失败")
            for snap in snapshots:
                if not self.manager.wait_stop_done(snap.config_id):
                    raise RuntimeError(f"配置 {snap.config_id} 停止收尾失败")

            # 2) 检查执行期间是否又启动
            if self._cancel_requested:
                logger.info("全局动作执行期间检测到新启动，取消本次动作")
                with self._lock:
                    self._cancel_requested = False
                    self._set_state(STATE_WAITING)
                return

            if action == GLOBAL_CLOSE_PROGRAM:
                # 全局关闭程序：无论各配置的独立结束后行为是什么，都关闭模拟器。
                self._close_emulators(snapshots)
                for sched in prepared:
                    if not getattr(sched, "emulator_close_attempted_for_stop", False):
                        cancel = getattr(sched, "cancel_prepared_close_emulator_on_stop", None)
                        if callable(cancel):
                            cancel()
                self._flush_logs_fn()
                if self._cancel_requested:
                    logger.info("退出前检测到新启动，取消关闭程序")
                    with self._lock:
                        self._cancel_requested = False
                        self._set_state(STATE_WAITING)
                    return
                self._exit_fn("全部调度器运行结束")
                logger.warning("全局结束动作：已请求退出程序")
            elif action == GLOBAL_SHUTDOWN:
                # 关机语义：所有模拟器都关闭；失败也继续关机（OS 兜底）。
                self._close_emulators(snapshots)
                for sched in prepared:
                    if not getattr(sched, "emulator_close_attempted_for_stop", False):
                        cancel = getattr(sched, "cancel_prepared_close_emulator_on_stop", None)
                        if callable(cancel):
                            cancel()
                self._flush_logs_fn()
                if self._cancel_requested:
                    logger.info("关机前检测到新启动，取消关机")
                    with self._lock:
                        self._cancel_requested = False
                        self._set_state(STATE_WAITING)
                    return
                ok = bool(self._shutdown_fn())
                if ok:
                    logger.warning("全局结束动作：已发起 Windows 关机")
                else:
                    logger.error("全局结束动作：关机命令执行失败")
                    with self._lock:
                        self._action_done = True
                        self._set_state(STATE_FAILED, "关机命令执行失败")
                    return
            with self._lock:
                self._action_done = True
                self._set_state(STATE_DONE)
        except Exception as e:
            logger.error("全局结束动作失败: %s", e, exc_info=True)
            self._set_state(STATE_FAILED, str(e))
        finally:
            for sched in locals().get("prepared", []):
                if not getattr(sched, "emulator_close_attempted_for_stop", False):
                    cancel = getattr(sched, "cancel_prepared_close_emulator_on_stop", None)
                    if callable(cancel):
                        try:
                            cancel()
                        except Exception:
                            pass
            try:
                self.manager.set_global_action_pending(False)
            except Exception:
                pass

    # ---------------------------------------------------------------- 其他
    def _default_flush_logs(self) -> None:
        try:
            from backend.log_setup import flush_all_handlers
            flush_all_handlers()
        except Exception as e:
            logger.warning("flush 日志失败（继续全局动作）: %s", e)


__all__ = [
    "RunFinishedCoordinator", "GLOBAL_ACTIONS", "LOCAL_ACTIONS",
    "GLOBAL_NONE", "GLOBAL_CLOSE_PROGRAM", "GLOBAL_SHUTDOWN",
    "LOCAL_NONE", "LOCAL_CLOSE_SCHEDULER", "LOCAL_CLOSE_EMULATOR",
]
