# -*- coding: utf-8 -*-
"""恢复链状态机（2026-12-11）。

原则：状态转移只依赖可观测条件（模拟器进程/启动完成/截图控制就绪/游戏前台/场景），
不使用固定等待秒数判断成功或失败。轮询间隔只用于采样。

总体恢复预算由 `RecoveryController` 提供（默认 10 分钟），超预算才停止调度器。
"""
from __future__ import annotations

import enum
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from backend.services.scheduler.emulator_probe import EmulatorProbe


class RecoveryPhase(enum.Enum):
    IDLE = "idle"
    PROBING = "probing"
    ESCAPING = "escaping"
    GAME_RESTARTING = "game_restarting"
    WAIT_GAME_FOREGROUND = "wait_game_foreground"
    WAIT_GAME_SCENE = "wait_game_scene"
    CLICK_LOGIN = "click_login"
    WAITING_CONTROL = "waiting_control"
    CONTROL_READY = "control_ready"
    EMULATOR_STOPPING = "emulator_stopping"
    WAIT_EMULATOR_EXIT = "wait_emulator_exit"
    EMULATOR_STARTING = "emulator_starting"
    WAIT_EMULATOR_PROCESS = "wait_emulator_process"
    WAIT_EMULATOR_BOOT = "wait_emulator_boot"
    EMULATOR_REBOOTING = "emulator_rebooting"
    RECONNECTING_DEVICE = "reconnecting_device"
    WAIT_DEVICE_READY = "wait_device_ready"
    STARTING_GAME = "starting_game"
    READY = "ready"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RecoveryCancelled(RuntimeError):
    """用户停止/服务关闭：恢复流程取消。"""


class RecoveryBudgetExceeded(RuntimeError):
    """总体恢复预算耗尽。"""


@dataclass
class RecoverySnapshot:
    state: str = RecoveryPhase.IDLE.value
    detail: str = ""
    attempt: int = 0
    elapsed: float = 0.0
    budget: float = 0.0
    incident: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "state": self.state,
            "detail": self.detail,
            "attempt": self.attempt,
            "elapsed": round(self.elapsed, 2),
            "budget": round(self.budget, 2),
            "incident": dict(self.incident),
        }


class RecoveryStateMachine:
    """把 L2 重启游戏 / L3 启停模拟器拆成条件驱动状态。"""

    def __init__(self, controller: Any, *, budget_seconds: float = 600.0,
                 poll_interval: float = 0.5, incident: Any = None,
                 emulator_controller: Any = None) -> None:
        self.controller = controller
        self.incident = incident
        self.emulator = EmulatorProbe(
            getattr(controller, "device", None),
            logger=getattr(controller, "logger", None))
        self.poll_interval = max(0.1, float(poll_interval))
        self.budget_seconds = max(1.0, float(budget_seconds))
        self.started_at = time.monotonic()
        self.phase = RecoveryPhase.IDLE
        self.detail = ""
        self.attempt = 0
        self._last_phase = None
        self._emulator_controller = emulator_controller
        self._emulator_controller_loaded = emulator_controller is not None

    # ---------------- 对外状态 ----------------

    def snapshot(self) -> dict:
        return RecoverySnapshot(
            state=self.phase.value,
            detail=self.detail,
            attempt=self.attempt,
            elapsed=time.monotonic() - self.started_at,
            budget=self.budget_seconds,
            incident=(self.incident.as_dict() if self.incident is not None else {}),
        ).as_dict()

    def mark_failed(self, detail: str) -> None:
        self._set_phase(RecoveryPhase.FAILED, detail)

    def mark_cancelled(self, detail: str = "") -> None:
        self._set_phase(RecoveryPhase.CANCELLED, detail)

    def _set_phase(self, phase: RecoveryPhase, detail: str = "") -> None:
        self.phase = phase
        self.detail = detail
        if phase is not self._last_phase:
            self._last_phase = phase
            self.controller.logger.info(
                "[恢复状态] %s | %s", phase.value, detail or "")
            try:
                self.controller.service._push_snapshot()
            except Exception as e:
                self.controller.logger.debug(
                    "[恢复状态] 推送恢复状态快照失败: %s", e)

    # ---------------- 基础设施 ----------------

    def _check_abort(self) -> None:
        if time.monotonic() - self.started_at >= self.budget_seconds:
            raise RecoveryBudgetExceeded(
                f"恢复总时长超过 {self.budget_seconds / 60:.0f} 分钟")
        try:
            if self.controller._shutdown_pending():
                raise RecoveryCancelled("调度器已停止")
        except RecoveryCancelled:
            raise
        except Exception as e:
            self.controller.logger.debug("[恢复状态] 检查停止状态失败: %s", e)

    def _wait_until(self, predicate: Callable[[], bool], phase: RecoveryPhase,
                    detail: str, *, on_poll: Callable[[], None] | None = None) -> bool:
        self._set_phase(phase, detail)
        self.attempt += 1
        while True:
            self._check_abort()
            try:
                if predicate():
                    return True
            except Exception as e:
                self.controller.logger.debug(
                    "[恢复状态] %s 条件检查异常: %s", phase.value, e)
            if on_poll is not None:
                try:
                    on_poll()
                except Exception as e:
                    self.controller.logger.debug(
                        "[恢复状态] %s 轮询动作异常: %s", phase.value, e)
            time.sleep(self.poll_interval)

    def _foreground_is_game(self) -> bool:
        try:
            package = self.controller._game_package()
            current = str(self.controller.device.current_app_package or "").strip()
            current = current.split("/")[0].strip()
            return bool(package and current == package)
        except Exception:
            return False

    def _scene_name(self) -> str:
        watchdog = self.controller.watchdog
        if watchdog is None:
            return ""
        try:
            return str(watchdog.read_scene_name() or "")
        except Exception:
            return ""

    def _game_ready(self) -> bool:
        """等待游戏前台 + 登录页处理 + 连续可操作场景（无 wall-clock deadline）。"""
        if not self._wait_until(
                self._foreground_is_game, RecoveryPhase.WAIT_GAME_FOREGROUND,
                "等待游戏回到前台"):
            return False
        confirm = 0
        last_name = ""
        login_clicks = 0
        last_login_click = 0.0
        try:
            from backend.services.scheduler.game_ready_gate import (
                GAME_LOGIN_CLICK_INTERVAL,
            )
            login_interval = float(GAME_LOGIN_CLICK_INTERVAL)
        except Exception:
            login_interval = 5.0
        while True:
            self._check_abort()
            name = self._scene_name()
            if name and name.startswith("登录界面"):
                confirm = 0
                self._set_phase(RecoveryPhase.CLICK_LOGIN,
                                f"检测到登录页：{name}")
                # 点击节流属于动作安全间隔，不作为恢复失败/超时判断。
                if (login_clicks < 5
                        and time.monotonic() - last_login_click >= login_interval):
                    last_login_click = time.monotonic()
                    login_clicks += 1
                    try:
                        self.controller.service._click_login_start()
                    except Exception as e:
                        self.controller.logger.debug(
                            "[恢复状态] 点击开始游戏失败: %s", e)
                time.sleep(self.poll_interval)
                continue
            if name:
                confirm = confirm + 1 if confirm and name == last_name else 1
                last_name = name
            else:
                confirm = 0
                last_name = ""
            if confirm >= 2 and self.controller.watchdog is not None \
                    and self.controller.watchdog.is_playable_scene(name):
                self._set_phase(RecoveryPhase.READY, f"可操作画面：{name}")
                return True
            self._set_phase(RecoveryPhase.WAIT_GAME_SCENE,
                            f"等待可操作画面（当前：{name or '无法识别'}）")
            time.sleep(self.poll_interval)

    def _wait_game_ready(self) -> bool:
        try:
            return self._game_ready()
        except RecoveryCancelled:
            self._set_phase(RecoveryPhase.CANCELLED, "用户停止调度器")
            raise
        except RecoveryBudgetExceeded:
            self._set_phase(RecoveryPhase.FAILED, "恢复总预算耗尽")
            raise

    # ---------------- CONTROL_LOST：纯状态等待自愈 ----------------

    def wait_control_ready(
            self,
            on_poll: Callable[[], None] | None = None) -> bool:
        """等待输入通道恢复；不设固定自愈窗口，只受总体恢复预算约束。

        这是 CONTROL_LOST 专用：不点屏幕、不重启游戏/模拟器，只等
        minitouch/控制实例自己重建成功（控制健康总线 + manager.ready）。

        ``on_poll`` 由 RecoveryController 注入，用于**主动重建**控制实例：
        旧实现完全被动等待，MiniTouch 在 10054 后虽然失败但没人再触发
        recover_control，结果一直等到 10 分钟预算耗尽（2026-12-12 现场）。
        """
        from backend.core.control_health import control_health, resolve_control_serial

        serial = resolve_control_serial(self.controller.device)
        serial_text = serial or "聚合"
        self._set_phase(RecoveryPhase.WAITING_CONTROL,
                        f"等待输入通道自愈（串口={serial_text}）")
        while True:
            self._check_abort()
            try:
                # 串口可能在恢复过程中从 emulator-N 自动切到 127.0.0.1:N
                # （adb connect 候选端口），必须每轮重新解析，否则会一直读旧桶。
                serial = resolve_control_serial(self.controller.device) or serial
                serial_text = serial or "聚合"
                snap = control_health.snapshot(serial)
                manager = getattr(self.controller.device, "control_manager", None)
                control_ready = (True if manager is None
                                 else bool(getattr(manager, "ready", False)))
                if snap.ok and control_ready:
                    self._set_phase(
                        RecoveryPhase.CONTROL_READY,
                        f"输入通道已恢复（串口={serial_text}，"
                        f"重建 {snap.rebuilds} 次）")
                    self.controller.logger.info(
                        "[恢复] 输入通道已恢复（串口=%s，重建 %d 次）",
                        serial_text, snap.rebuilds)
                    return True
            except Exception as e:
                self.controller.logger.debug(
                    "[恢复状态] 查询输入通道健康失败: %s", e)
            if on_poll is not None:
                try:
                    on_poll()
                except Exception as e:
                    self.controller.logger.debug(
                        "[恢复状态] 控制主动重建轮询异常: %s", e)
            time.sleep(self.poll_interval)

    # ---------------- L2 重启游戏 ----------------

    def restart_game(self) -> bool:
        self._set_phase(RecoveryPhase.GAME_RESTARTING, "重启游戏")
        try:
            with self.controller.operationer.ignoring_stop():
                self.controller.operationer.app_restart()
        except Exception as e:
            self.controller.logger.error("[恢复状态] 重启游戏失败: %s", e)
            self._set_phase(RecoveryPhase.FAILED, f"重启游戏失败: {e}")
            return False
        return self._wait_game_ready()

    # ---------------- L3 启停模拟器 ----------------

    def _wait_emulator_exit(self) -> bool:
        def _gone() -> bool:
            return not self.emulator.present()
        return self._wait_until(
            _gone, RecoveryPhase.WAIT_EMULATOR_EXIT,
            "等待模拟器实例退出")

    def _wait_emulator_process(self) -> bool:
        def _present() -> bool:
            return self.emulator.present()
        return self._wait_until(
            _present, RecoveryPhase.WAIT_EMULATOR_PROCESS,
            "等待模拟器进程/窗口出现")

    def _wait_emulator_boot(self) -> bool:
        def _booted() -> bool:
            return self.emulator.booted()
        return self._wait_until(
            _booted, RecoveryPhase.WAIT_EMULATOR_BOOT,
            "等待模拟器系统启动完成")

    def _reconnect_device(self) -> bool:
        def _ready() -> bool:
            return bool(self.controller.device.device_ready_for_use())
        return self._wait_until(
            _ready, RecoveryPhase.RECONNECTING_DEVICE,
            "重建截图/控制连接", on_poll=self._reconnect_once)

    def _reconnect_once(self) -> None:
        try:
            self.controller.device.reconnect()
        except Exception as e:
            self.controller.logger.debug("[恢复状态] 重连失败: %s", e)

    def _get_emulator_controller(self):
        """按配置/依赖注入取得统一 EmulatorController（M-06 唯一启停策略）。"""
        if not self._emulator_controller_loaded:
            self._emulator_controller_loaded = True
            try:
                service = getattr(self.controller, "service", None)
                cfg = (getattr(service, "config", None)
                       or getattr(getattr(self.controller, "device", None), "config", None))
                if cfg is not None:
                    from backend.core.control_health import resolve_control_serial
                    from backend.services.emulator_control import EmulatorController
                    serial = resolve_control_serial(getattr(self.controller, "device", None)) or ""
                    self._emulator_controller = EmulatorController.from_config(
                        cfg, serial=serial)
            except Exception as e:
                self.controller.logger.debug("[恢复状态] 构造 EmulatorController 失败: %s", e)
                self._emulator_controller = None
        return self._emulator_controller

    def _limited_adb_reboot(self, serial: str) -> tuple[bool, str]:
        """受限 adb reboot 兜底（hidden helper + 超时 + 返回码，绝不伪报成功）。"""
        if not serial:
            return False, "未解析到有效串口，无法 adb reboot"
        try:
            from backend.runtime.adb_env import build_adb_command
            import xuan_process as xp
            argv = build_adb_command("-s", serial, "reboot")
            if not argv:
                return False, "adb 可执行文件不可用"
            done = xp.run_hidden(argv, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=10)
            if int(getattr(done, "returncode", 1) or 0) != 0:
                detail = ((getattr(done, "stderr", "") or getattr(done, "stdout", "")
                           or "").strip())
                return False, detail or f"adb reboot 退出码 {getattr(done, 'returncode', '')}"
            return True, "adb reboot 指令已发送"
        except Exception as e:
            return False, f"adb reboot 失败: {e}"

    def restart_emulator(self) -> bool:
        self._set_phase(RecoveryPhase.EMULATOR_STOPPING, "关闭模拟器")
        controller = self._get_emulator_controller()
        supported = bool(controller is not None and getattr(controller, "supported", False))
        if supported:
            try:
                with self.controller.operationer.ignoring_stop():
                    ok, detail = controller.stop()
            except Exception as e:
                ok, detail = False, f"模拟器关闭指令异常: {e}"
            if not ok:
                self._set_phase(RecoveryPhase.FAILED, f"模拟器关闭指令失败: {detail}")
                return False
            if not self._wait_emulator_exit():
                return False
            self._set_phase(RecoveryPhase.EMULATOR_STARTING, "启动模拟器")
            try:
                with self.controller.operationer.ignoring_stop():
                    ok, detail = controller.start()
            except Exception as e:
                ok, detail = False, f"模拟器启动指令异常: {e}"
            if not ok:
                self._set_phase(RecoveryPhase.FAILED, f"模拟器启动指令失败: {detail}")
                return False
            if not self._wait_emulator_process():
                return False
        else:
            # 明确没有可用的实例关闭控制器（other/未找到控制台）才允许受限 rebot 兜底。
            self._set_phase(RecoveryPhase.EMULATOR_REBOOTING,
                            "控制器不支持单独关闭实例，改用受限 adb reboot")
            try:
                from backend.core.control_health import resolve_control_serial
                serial = resolve_control_serial(getattr(self.controller, "device", None))
            except Exception:
                serial = ""
            if not serial:
                cfg = getattr(getattr(self.controller, "service", None), "config", None)
                try:
                    serial = str(cfg.get_config("串口", "") or "") if cfg is not None else ""
                except Exception:
                    serial = ""
            try:
                with self.controller.operationer.ignoring_stop():
                    ok, detail = self._limited_adb_reboot(str(serial).strip())
            except Exception as e:
                ok, detail = False, f"模拟器重启指令异常: {e}"
            if not ok:
                self._set_phase(RecoveryPhase.FAILED, f"模拟器重启指令失败: {detail}")
                return False

        if not self._wait_emulator_boot():
            return False
        if not self._reconnect_device():
            return False
        self._set_phase(RecoveryPhase.STARTING_GAME, "拉起游戏")
        try:
            with self.controller.operationer.ignoring_stop():
                self.controller.operationer.app_start()
        except Exception as e:
            self._set_phase(RecoveryPhase.FAILED, f"拉起游戏失败: {e}")
            return False
        return self._wait_game_ready()


__all__ = [
    "RecoveryPhase", "RecoverySnapshot", "RecoveryCancelled",
    "RecoveryBudgetExceeded", "RecoveryStateMachine",
]
