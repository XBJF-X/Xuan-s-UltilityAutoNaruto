# -*- coding: utf-8 -*-
"""调度器停止序列（2026-12 重构批次 A3）。

原 ``SchedulerService.stop()`` 把状态迁移、任务停止、线程等待、设备释放、
队列清空、OCR 释放等全部写在一个 140 行函数里，且存在重复清理。本类把
“停止”显式化为固定步骤，服务侧只保留一个委托入口。

设计约束：
- 步骤顺序是业务约束（先等连点线程，再释放控制实例；先释放设备，再做残留触点自检）；
- 每个步骤失败只记录并继续（停止流程必须尽可能收尾）；
- 最终状态写入仍由 ``SchedulerLifecycle`` 负责，本类不直接写状态字段。
"""
from __future__ import annotations

import logging
import threading
from typing import Any

from backend.core.scheduler.state import SchedulerStatus


class StopSequence:
    """按固定顺序执行一次调度器停止。"""

    def __init__(self, service: Any) -> None:
        self.service = service

    @property
    def logger(self) -> logging.Logger:
        return self.service.logger

    # ---------------------------------------------------------------- 入口
    def run(self, reason: str = "") -> bool:
        """执行停止；已经处于停止态/停止中时返回 False（与旧 stop 语义一致）。"""
        service = self.service
        service._reset_stop_done()

        start_thread = getattr(service, "_start_thread", None)
        if (start_thread is not None and start_thread.is_alive()
                and start_thread is not threading.current_thread()):
            start_thread.join(timeout=2.0)
            if start_thread.is_alive():
                self.logger.warning("启动线程仍在运行，继续执行停止流程（可能有竞争）")

        with service._lock:
            status = service.state.status
            already_stopped = status not in (
                SchedulerStatus.STARTING, SchedulerStatus.RUNNING,
                SchedulerStatus.STOPPING, SchedulerStatus.ERROR)
            if not already_stopped:
                service.state.begin_stop("stop:begin", reason or "正在停止调度器…")
                service.notify_run_state("stopping")
                service._recovery_in_progress = False
            elif status is SchedulerStatus.STOPPING:
                # 另一个停止流程正在进行，由它负责最终 stop_done
                return False
            else:
                service._mark_stop_done("")
                return False

        self._clear_pending_and_restore(reason)
        running_tasks = self._stop_tasks()
        self._wait_clickers(running_tasks)
        self._join_task_threads(running_tasks)
        self._shutdown_clicker_engine()
        self._stop_watchdog()
        self._release_device_components()
        self._cleanup_stale_contacts()
        self._stop_operationer()
        self._reset_runtime()
        self._finish()
        return True

    # ---------------------------------------------------------------- 步骤
    def _clear_pending_and_restore(self, reason: str) -> None:
        service = self.service
        service._pending_activate_tasks.clear()
        service._restore_all_temp_activations()

        if reason:
            service._stop_reason = reason
        elif not service._stop_reason:
            service._stop_reason = ("预设执行完毕" if service.run_once
                                    else "用户手动停止")

        from datetime import datetime
        duration = ""
        if service.started_at:
            duration = str(datetime.now() - service.started_at)
        self.logger.info("\n".join([
            "=" * 56,
            "调度器停止",
            f"停止时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"运行时长: {duration}",
            f"停止原因: {service._stop_reason}",
            "=" * 56,
        ]))
        service.started_at = None
        service._stop_reason = ""
        self.logger.info("正在停止调度器...")

    def _stop_tasks(self) -> list:
        service = self.service
        service._set_phase("stop", "stop:tasks", "正在停止运行中的任务…")
        running_tasks = service.task_queue.get_tasks_by_status(0)
        for task in running_tasks:
            service.executor.stop_task(task)
        return running_tasks

    def _wait_clickers(self, running_tasks: list) -> None:
        service = self.service
        service._set_phase("stop", "stop:clicker", "正在等待连点线程退出…")
        for task in running_tasks:
            service._wait_clicker_stopped(task)

    def _join_task_threads(self, running_tasks: list) -> None:
        service = self.service
        service._set_phase("stop", "stop:threads", "正在等待任务线程收尾…")
        service._join_task_threads(running_tasks, timeout=5.0)

    def _shutdown_clicker_engine(self) -> None:
        service = self.service
        service._set_phase("stop", "stop:release", "正在释放设备连接…")
        service._shutdown_clicker_engine()

    def _stop_watchdog(self) -> None:
        service = self.service
        if service.watchdog:
            service.watchdog.stop()
            service.watchdog = None
            service.executor.set_watchdog(None)

    def _release_device_components(self) -> None:
        service = self.service
        release_device = getattr(service, "_release_device", None)
        if callable(release_device):
            try:
                release_device()
                return
            except Exception as e:
                self.logger.error("统一释放设备失败（继续兜底释放各管理器）: %s", e,
                                  exc_info=True)
        device = service.device
        if device is not None:
            for name in ("control_manager", "screen_manager"):
                manager = getattr(device, name, None)
                release = getattr(manager, "release", None)
                if not callable(release):
                    continue
                try:
                    release()
                except Exception:
                    self.logger.debug("释放 %s 失败（忽略）", name, exc_info=True)
        service.device = None

    def _cleanup_stale_contacts(self) -> None:
        service = self.service
        service._set_phase("stop", "stop:stale", "正在清理残留触点…")
        service._ensure_no_stale_contacts("调度器停止后自检")

    def _stop_operationer(self) -> None:
        service = self.service
        if service.operationer:
            service.operationer.stop()
            service.operationer = None

    def _reset_runtime(self) -> None:
        service = self.service
        # 重置队列（原 stop 里重复赋值两次，这里只做一次）
        service.task_queue = service.task_queue.__class__()
        if service.run_once:
            service._reset_once_progress()
        service._system_sample("sched:stop")

    def _finish(self) -> None:
        service = self.service
        self.logger.info("调度器已完全停止")
        close_hook = getattr(service, "_close_emulator_before_stop_done", None)
        if callable(close_hook):
            try:
                close_hook()
            except Exception as e:
                self.logger.error("停止收尾关闭模拟器异常（继续完成收尾）: %s", e,
                                  exc_info=True)
        if service.on_status_change:
            service.on_status_change({"running": False})
        service.state.mark_not_running()
        service.task_state_store.reset_tasks()
        service._finish_lifecycle("stop")
        service._mark_stop_done("")
        service.notify_run_state("stopped")
        # 显式交还大对象引用（原实现里 device/operationer/queue 都有重复清理）
        service.transition_manager = None
        service.operationer = None
        service.device = None
        service.executor.set_watchdog(None)
        service._note_ocr_running(False)
        service._maybe_release_ocr("sched:stop")

    def cleanup_after_error(self, reason: str = "") -> str:
        """ERROR/循环死亡后的幂等资源清理：不改写 ERROR 生命周期状态。"""
        service = self.service
        errors: list[str] = []
        running_tasks: list = []

        def step(name: str, fn, *args) -> Any:
            try:
                return fn(*args)
            except Exception as e:
                self.logger.error("异常清理步骤 %s 失败: %s", name, e, exc_info=True)
                errors.append(f"{name}: {e}")
                return None

        step("清除待激活/恢复临时配置", self._clear_pending_and_restore, reason)
        running_tasks = step("停止任务", self._stop_tasks) or []
        step("等待连点线程", self._wait_clickers, running_tasks)
        step("等待任务线程", self._join_task_threads, running_tasks)
        step("关闭连点引擎", self._shutdown_clicker_engine)
        step("停止看门狗", self._stop_watchdog)
        step("释放设备", self._release_device_components)
        step("清理残留触点", self._cleanup_stale_contacts)
        step("停止操作器", self._stop_operationer)
        step("重置任务队列", self._reset_runtime)
        error_text = "；".join(errors)
        try:
            service.task_state_store.reset_tasks()
        except Exception as e:
            errors.append(f"重置任务状态: {e}")
            error_text = "；".join(errors)
        for attr in ("transition_manager", "operationer", "device"):
            try:
                setattr(service, attr, None)
            except Exception:
                pass
        try:
            service.executor.set_watchdog(None)
        except Exception:
            pass
        try:
            service._note_ocr_running(False)
            service._maybe_release_ocr("sched:loop-death")
        except Exception as e:
            errors.append(f"释放 OCR: {e}")
            error_text = "；".join(errors)
        try:
            service._mark_stop_done(error_text)
        except Exception as e:
            self.logger.error("标记异常清理完成失败: %s", e)
        try:
            service._push_snapshot()
        except Exception:
            pass
        return error_text


__all__ = ["StopSequence"]
