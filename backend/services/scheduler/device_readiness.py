# -*- coding: utf-8 -*-
"""设备就绪状态机（批次 2）。

把原 `SchedulerService._init_device_with_retry()` 的“有界重试 + 失败释放”
收敛到一个明确的状态对象里，调度器只调用 `ensure_ready()`，并通过
`snapshot()` 把阶段暴露到 WS 快照/UI/日志。

状态阶段：IDLE → DEVICE → CONTROL → SCREEN → READY；失败 → FAILED。

说明：本批先保留 MiniTouch 内部的重试（它负责 adb 冷启动/socket 竞态），
外层不再叠加“调度器 3 次 + MiniTouch 3 次”的独立逻辑；后续若把
`MiniTouch.init_once()` 抽出来，只需替换本类里的 `_lazy_init` 调用。
"""
from __future__ import annotations

import enum
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional


# 与旧 scheduler_service 常量保持一致（外部测试/调用仍可 import）
#: 就绪阶段只做一次完整初始化；物理连接重试由 MiniTouch/AdbTransport 内部负责。
DEVICE_READY_MAX_ATTEMPTS = 1
DEVICE_READY_TIMEOUT = 60.0


class DeviceReadinessState(enum.Enum):
    IDLE = "idle"
    DEVICE = "device"
    CONTROL = "control"
    SCREEN = "screen"
    READY = "ready"
    FAILED = "failed"


@dataclass
class ReadinessSnapshot:
    state: DeviceReadinessState = DeviceReadinessState.IDLE
    stage: str = ""
    message: str = ""
    attempt: int = 0
    max_attempts: int = DEVICE_READY_MAX_ATTEMPTS
    elapsed: float = 0.0
    deadline: float = 0.0
    error: str = ""
    updated_at: float = field(default_factory=time.time)

    def as_dict(self) -> dict:
        return {
            "state": self.state.value,
            "stage": self.stage,
            "message": self.message,
            "attempt": self.attempt,
            "max_attempts": self.max_attempts,
            "elapsed": round(float(self.elapsed), 2),
            "deadline": round(float(self.deadline), 2),
            "error": self.error,
            "updated_at": self.updated_at,
        }


class DeviceReadiness:
    """单个调度器的设备就绪状态机（幂等、单 owner）。"""

    def __init__(self, service: Any):
        self.service = service
        self.logger = getattr(service, "logger", logging.getLogger("DeviceReadiness"))
        self._lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._snapshot = ReadinessSnapshot()

    @property
    def state(self) -> DeviceReadinessState:
        with self._lock:
            return self._snapshot.state

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot.as_dict()

    def _set(self, state: DeviceReadinessState, *, stage: str = "",
             message: str = "", attempt: int | None = None,
             elapsed: float | None = None, deadline: float | None = None,
             error: str | None = None) -> None:
        with self._lock:
            snap = self._snapshot
            snap.state = state
            snap.stage = stage or snap.stage
            snap.message = message or snap.message
            if attempt is not None:
                snap.attempt = attempt
            if elapsed is not None:
                snap.elapsed = elapsed
            if deadline is not None:
                snap.deadline = deadline
            if error is not None:
                snap.error = error
            snap.updated_at = time.time()

    def reset(self) -> None:
        with self._lock:
            self._snapshot = ReadinessSnapshot()

    def ensure_ready(self, target: Optional[Any] = None) -> Optional[Any]:
        """推进设备到 READY；成功返回 `_lazy_init()` 的模块三元组，失败返回 None。

        重试单一 owner：物理连接重试只在 MiniTouch/AdbTransport 内部发生；
        这里只做一次完整初始化 + 阶段校验，失败即释放半初始化实例并返回 None。

        ``target`` 为启动边界解析出的串口快照（生产由 SchedulerService 传入）；
        不再在 readiness 里另起一套空白串口解析。
        """
        # 单 owner：并发启动只让一个线程推进（调度器本身已有 start 锁，这里兜底）
        if not self._run_lock.acquire(blocking=False):
            self.logger.warning("设备就绪检查已在进行中，等待现有流程完成")
            with self._run_lock:
                pass
            return (None if self.state is not DeviceReadinessState.READY else
                    getattr(self, "_modules", None))
        self._modules = None
        started = time.monotonic()
        deadline = started + max(0.0, float(DEVICE_READY_TIMEOUT))
        last_error = ""
        attempt = 1
        # 串口填写问题属于永久配置错误：不进入任何重试，直接给出可操作提示。
        serial = ""
        config = getattr(self.service, "config", None)
        if target is None:
            target = getattr(self.service, "start_target", None)
        if target is None and config is not None:
            # 兼容直接调用/旧测试：无启动快照时由权威解析器补解析一次；生产路径由
            # SchedulerService 传入启动边界快照，readiness 不再自行重复解析。
            try:
                from backend.core.emulator_ports import resolve_target

                target = resolve_target(config)
            except Exception as e:
                self.logger.debug("串口目标解析不可用（回退原串口校验）: %s", e)
        if target is not None:
            conflict = str(getattr(target, "conflict", "") or "")
            if conflict:
                self.logger.error("设备就绪失败：%s", conflict)
                self._set(DeviceReadinessState.FAILED, stage="serial",
                          message="串口配置不正确", attempt=0,
                          elapsed=0.0, deadline=deadline, error=conflict)
                return None
            serial = str(getattr(target, "actual_serial", "") or "")
            family = str(getattr(target, "family", "") or "")
            if not serial and family in ("ld", "mumu"):
                note = str(getattr(target, "note", "") or "")
                if not note:
                    note = (f"尚未确认目标实例的实际监听串口（{family} 实例 "
                            f"{getattr(target, 'index', '?')} 未运行或监听端口未就绪）")
                self.logger.error("设备就绪失败：%s", note)
                self._set(DeviceReadinessState.FAILED, stage="serial",
                          message="实例监听串口未确认", attempt=0,
                          elapsed=0.0, deadline=deadline, error=note)
                return None
        if not serial and config is not None:
            try:
                serial = str(config.get_config("串口", "") or "")
            except Exception as e:
                self.logger.debug("读取配置串口失败（交给后续设备初始化报错）: %s", e)
        try:
            from backend.core.legacy.Control.adb_bootstrap import validate_serial_format
            format_ok, format_hint = validate_serial_format(serial)
        except Exception as e:
            format_ok, format_hint = True, ""
            self.logger.debug("串口格式校验不可用（跳过）: %s", e)
        if not format_ok:
            self.logger.error("设备就绪失败：%s", format_hint)
            self._set(DeviceReadinessState.FAILED, stage="serial",
                      message="串口配置不正确", attempt=0,
                      elapsed=0.0, deadline=deadline, error=format_hint)
            return None
        try:
            self._set(DeviceReadinessState.DEVICE, stage="device",
                      message="正在连接模拟器（MiniTouch）…",
                      attempt=attempt,
                      elapsed=time.monotonic() - started,
                      deadline=deadline)
            modules = None
            try:
                modules = self.service._lazy_init()
            except (ModuleNotFoundError, ImportError) as e:
                # 热更新只替换代码、不携带依赖库：重试无意义
                self.logger.error("设备初始化失败: %s", e)
                self.logger.error(
                    "检测到依赖模块缺失（%s）：热更新只替换代码、不携带依赖库。"
                    "请前往 GitHub Release 下载最新安装包更新后再启动调度器。", e)
                last_error = f"依赖模块缺失: {e}"
                self._set(DeviceReadinessState.FAILED, stage="device",
                          message="依赖模块缺失", attempt=attempt,
                          elapsed=time.monotonic() - started,
                          deadline=deadline, error=last_error)
                return None
            except Exception as e:
                import traceback

                self.logger.error("设备初始化失败: %s\n%s", e,
                                  traceback.format_exc())
                last_error = f"{type(e).__name__}: {e}"

            device = getattr(self.service, "device", None)
            ready = False
            if modules is not None and device is not None:
                # 阶段 1：Device 构造完成（控制/截图实例已创建）
                self._set(DeviceReadinessState.CONTROL, stage="control",
                          message="正在检查控制通道…", attempt=attempt,
                          elapsed=time.monotonic() - started,
                          deadline=deadline)
                manager = getattr(device, "control_manager", None)
                control_ready = bool(getattr(manager, "ready", False))
                if control_ready:
                    self._set(DeviceReadinessState.SCREEN, stage="screen",
                              message="正在验证截图…", attempt=attempt,
                              elapsed=time.monotonic() - started,
                              deadline=deadline)
                    try:
                        frame = device.screen_cap(allow_reuse=False)
                    except Exception as e:
                        frame = None
                        last_error = f"截图异常: {e}"
                    if frame is not None:
                        ready = True
                    else:
                        last_error = last_error or "截图为空"
                else:
                    last_error = "控制实例未就绪"

            if ready:
                self._set(DeviceReadinessState.READY, stage="ready",
                          message="设备已就绪", attempt=attempt,
                          elapsed=time.monotonic() - started,
                          deadline=deadline, error="")
                self._modules = modules
                self.logger.info("设备就绪（耗时 %.1fs）", time.monotonic() - started)
                return modules

            if device is not None:
                init_error = str(getattr(device, "init_error", "") or "")
                last_error = init_error or last_error or "设备未就绪（device_ready=False）"
            self.logger.error(
                "设备未就绪，请检查[助手设置]中串口和截图模式方案设置（单次初始化失败：%s）",
                last_error)
            # 失败也要释放半初始化实例（否则设备端会累积 minitouch/adb forward）
            try:
                self.service._release_device()
            except Exception as e:
                self.logger.debug("失败后释放设备异常（忽略）: %s", e)
            self._set(DeviceReadinessState.FAILED, stage="failed",
                      message="设备未就绪", attempt=attempt,
                      elapsed=time.monotonic() - started,
                      deadline=deadline, error=last_error)
            return None
        finally:
            self._run_lock.release()

    def wait_ready(self, timeout: float = 60.0) -> bool:
        """等待 READY（给恢复/外部调用用）；超时返回 False。

        不主动发起初始化；只观察当前状态，避免和启动流程抢设备。
        """
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            if self.state is DeviceReadinessState.READY:
                return True
            if self.state is DeviceReadinessState.FAILED:
                return False
            time.sleep(0.2)
        return self.state is DeviceReadinessState.READY


__all__ = [
    "DeviceReadiness", "DeviceReadinessState", "ReadinessSnapshot",
    "DEVICE_READY_MAX_ATTEMPTS", "DEVICE_READY_TIMEOUT",
]
