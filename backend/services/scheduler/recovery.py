"""卡死/无法识别的恢复流程（v0.18）：L1 脱困 → L2 重启游戏 → L3 启停模拟器 → L4 通知。

与 v0.17 的区别（见 docs/v18开发计划.md §4）：

- 不再"先让任务自救"：任务被停止后，由本控制器在**独立线程**里操作设备
  （`operationer.ignoring_stop()` 内），每一步都做"动作 → 等待 → 帧差"的响应判定；
- **场景停留不是卡死**：只有"长时间无法识别"才走 L1；画面停滞（全局判定）直接 L2；
- 升级链固定：L1（X 模板 → 固定坐标 X → 返回）→ L2（重启游戏）→
  L3（关闭模拟器实例 → 启动 → 重连 → 拉起游戏）→ L4（通知 + 停调度器）；
- 恢复期间置 `service.recovery_in_progress`，扫描循环不启动新任务（避免抢设备）；
- 连续多次"画面都有响应但始终恢复不了" → 判 XUAN 自身问题（通知 + 停调度器）。

阈值全部是代码常量（用户确认不进 UI）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from backend.core.control_health import control_health, resolve_control_serial
from backend.core.legacy.Exceptions import STOP_REASON_FROZEN, STOP_REASON_STUCK
from backend.services.watchdog_service import (
    FreezeLevel, WATCHDOG_PROBE_WAIT_SECONDS, _level_name,
)
from backend.services.scheduler.recovery_state import (
    RecoveryBudgetExceeded, RecoveryCancelled, RecoveryStateMachine,
)

# 恢复链总体预算（用户确认：不允许超过 10 分钟；超时停止调度器）
RECOVERY_TOTAL_BUDGET = 600.0
# 连续恢复失败达到该次数（且每次都"画面有响应"、从未触发重启）→ 判 XUAN 自身问题
RECOVERY_STREAK_LIMIT = 3
# 输入通道失效时主动重建控制的节拍（秒）：完全被动等待会一直耗到 10 分钟预算
CONTROL_ACTIVE_RECONNECT_INTERVAL = 10.0
# 主动重建连续失败多少次后，升级为重启模拟器（ADB transport 可能已彻底丢失）
CONTROL_ACTIVE_RESTART_AFTER = 3


@dataclass
class EnvironmentSnapshot:
    """未知场景恢复前的设备环境快照（用户 2026-12-09 反馈 1）。

    恢复前必须先确认"模拟器还能不能截图/控制"以及"火影是否在前台"：
    游戏闪退/被切走时继续点屏幕毫无意义；模拟器半死时点击也发不出去。
    """

    screen_ok: bool = True
    control_ok: bool = True
    foreground: str = ""
    foreground_query_failed: bool = True
    detail: str = ""


@dataclass(frozen=True)
class RecoveryIncident:
    """一次恢复事故的不可变事实（替代直接传递外部事件对象）。"""

    level: FreezeLevel
    task_name: str = ""
    scene_name: str = ""
    detail: str = ""
    started_at: float = field(default_factory=time.monotonic)

    @classmethod
    def from_event(cls, event: Any) -> "RecoveryIncident":
        return cls(
            level=event.level,
            task_name=str(getattr(event, "task_name", "") or ""),
            scene_name=str(getattr(event, "scene_name", "") or ""),
            detail=str(getattr(event, "detail", "") or ""),
        )

    def as_dict(self) -> dict:
        return {
            "level": _level_name(self.level),
            "task_name": self.task_name,
            "scene_name": self.scene_name,
            "detail": self.detail,
            "started_at": self.started_at,
        }


@dataclass
class RecoveryStats:
    """恢复链累计统计（连续失败/响应/重启），不再散落为 controller 私有字段。"""

    streak: int = 0
    responsive_streak: int = 0
    restart_issued: int = 0
    last_result: str = ""

    def as_dict(self) -> dict:
        return {
            "streak": self.streak,
            "responsive_streak": self.responsive_streak,
            "restart_issued": self.restart_issued,
            "last_result": self.last_result,
        }


class RecoveryTracker:
    """恢复统计的唯一写入口。"""

    def __init__(self) -> None:
        self.stats = RecoveryStats()

    def begin_attempt(self) -> None:
        self.stats.streak += 1

    def mark_responsive(self) -> None:
        self.stats.responsive_streak += 1

    def mark_restart(self) -> None:
        self.stats.restart_issued += 1

    def mark_result(self, result: str) -> None:
        self.stats.last_result = str(result or "")

    def reset_after_recovered(self) -> None:
        self.stats.streak = 0
        self.stats.responsive_streak = 0
        self.stats.restart_issued = 0
        self.stats.last_result = "recovered"

    def self_diagnosis(self) -> bool:
        return (self.stats.streak >= RECOVERY_STREAK_LIMIT
                and self.stats.responsive_streak >= RECOVERY_STREAK_LIMIT
                and self.stats.restart_issued == 0)


class RecoveryController:
    """把一次事故从"检测"推进到"恢复/通知"的状态机。"""

    def __init__(self, service: Any):
        self.service = service
        self.tracker = RecoveryTracker()
        self._state_machine: RecoveryStateMachine | None = None

    # ---------------- 依赖读取 ----------------

    @property
    def logger(self):
        return self.service.logger

    @property
    def watchdog(self):
        return getattr(self.service, "watchdog", None)

    @property
    def device(self):
        return getattr(self.service, "device", None)

    @property
    def operationer(self):
        return getattr(self.service, "operationer", None)

    def recovery_state(self) -> dict:
        """当前恢复状态机快照（供 scheduler.snapshot/UI 展示）。

        恢复结束后不再把最后一次的 ready/failed 当成“当前恢复中”状态；
        失败原因由 stop_error 展示，避免 UI 永远挂着“恢复完成”。
        """
        machine = self._state_machine
        if machine is not None:
            snap = machine.snapshot()
            in_progress = False
            try:
                in_progress = bool(self.service.recovery_in_progress)
            except Exception:
                in_progress = False
            if snap.get("state") in ("ready", "failed", "cancelled") and not in_progress:
                return {
                    "state": "idle", "detail": "", "attempt": snap.get("attempt", 0),
                    "elapsed": snap.get("elapsed", 0.0),
                    "budget": RECOVERY_TOTAL_BUDGET,
                    "stats": self.tracker.stats.as_dict(),
                }
            return snap
        return {
            "state": "idle", "detail": "", "attempt": 0,
            "elapsed": 0.0, "budget": RECOVERY_TOTAL_BUDGET,
            "stats": self.tracker.stats.as_dict(),
        }

    # ---------------- 环境探测（未知场景恢复前置） ----------------

    def _probe_environment(self) -> EnvironmentSnapshot:
        """探测截图/控制实例/前台应用；任何一项失败都不在这里抛异常。"""
        device = self.device
        if device is None:
            return EnvironmentSnapshot(False, False, "", True, "设备未初始化")

        screen_ok = self._probe_screen(device)
        control_ok = self._probe_control(device)
        foreground, query_failed = self._probe_foreground(device)
        detail = (f"截图={'正常' if screen_ok else '失败'}，"
                  f"控制={'正常' if control_ok else '异常'}，"
                  f"前台={'查询失败' if query_failed else (foreground or '空')}")
        return EnvironmentSnapshot(screen_ok, control_ok, foreground,
                                   query_failed, detail)

    def _probe_screen(self, device) -> bool:
        try:
            try:
                frame = device.screen_cap(allow_reuse=False)
            except TypeError:
                frame = device.screen_cap()
            return frame is not None
        except Exception as e:
            self.logger.debug("[恢复] 环境检查：截图异常: %s", e)
            return False

    def _probe_control(self, device) -> bool:
        try:
            # 测试/旧设备适配器可能没有 device_ready：无法判断时按“未发现问题”处理，
            # 避免把正常脱困流程误判成模拟器异常。
            if not hasattr(device, "device_ready"):
                return True
            if not bool(getattr(device, "device_ready", False)):
                return False
            serial = str(getattr(device, "serial", "") or "")
            if not serial:
                # 没有串口就无法分桶查询健康总线；device_ready 为真已足够
                return True
            snap = control_health.snapshot(serial)
            return bool(getattr(snap, "ok", False))
        except Exception as e:
            self.logger.debug("[恢复] 环境检查：控制实例异常: %s", e)
            return False

    def _probe_foreground(self, device) -> tuple[str, bool]:
        try:
            raw = device.current_app_package
            package = str(raw or "").strip().split("/")[0].strip()
            return package, not bool(package)
        except Exception as e:
            self.logger.debug("[恢复] 环境检查：读取前台应用失败: %s", e)
            return "", True

    def _game_package(self) -> str:
        try:
            return str(getattr(self.device, "package_name", "") or "").strip()
        except Exception:
            return ""

    def _is_game_foreground(self, env: EnvironmentSnapshot) -> bool:
        package = self._game_package()
        return bool(package and env.foreground and env.foreground == package)

    def _try_reconnect_control(self) -> bool:
        """输入通道/控制实例异常时先尝试一次重连；失败返回 False。"""
        device = self.device
        if device is None:
            return False
        try:
            self.logger.warning("[恢复] 控制实例异常，先尝试重连设备")
            return bool(device.reconnect())
        except Exception as e:
            self.logger.warning("[恢复] 重连设备失败: %s", e)
            return False

    # ---------------- 入口 ----------------

    def handle(self, event) -> bool:
        """处理一次事故（在冻结告警线程里调用）；返回是否恢复成功。"""
        incident = (event if isinstance(event, RecoveryIncident)
                    else RecoveryIncident.from_event(event))
        if not self.service.begin_recovery():
            self.logger.warning(
                "[恢复] 已有恢复流程在执行，忽略本次告警 [%s]",
                _level_name(incident.level))
            return False
        watchdog = self.watchdog
        self.tracker.begin_attempt()
        self.logger.warning(
            "[恢复] 开始处理 [%s] 任务=%s 场景=%s 详情=%s",
            _level_name(incident.level), incident.task_name,
            incident.scene_name, incident.detail)
        self._state_machine = RecoveryStateMachine(
            self, budget_seconds=RECOVERY_TOTAL_BUDGET, incident=incident)
        try:
            self._stop_running_tasks(incident)
            recovered = self._recover(incident)
            if recovered:
                self.tracker.reset_after_recovered()
                if watchdog is not None:
                    watchdog.resume("recovery-done")
                # 恢复成功：上一轮卡死任务留下的“结束后关闭”意图作废，
                # 避免后续其它恢复失败时误关模拟器。
                clear_intent = getattr(
                    self.service, "_clear_recovery_close_intent", None)
                if callable(clear_intent):
                    clear_intent("恢复成功")
                self.logger.info("[恢复] 已恢复，任务将在下一轮扫描继续")
            else:
                self.tracker.mark_result("failed")
            return recovered
        except RecoveryBudgetExceeded as e:
            self.logger.error("[恢复] 总体恢复超时：%s", e)
            if self._state_machine is not None:
                self._state_machine.mark_failed(str(e))
            self._fail(f"恢复总时长超过 {RECOVERY_TOTAL_BUDGET / 60:.0f} 分钟：{e}")
            self.tracker.mark_result("timeout")
            return False
        except RecoveryCancelled as e:
            self.logger.warning("[恢复] 恢复被取消：%s", e)
            if self._state_machine is not None:
                self._state_machine.mark_cancelled(str(e))
            self.tracker.mark_result("cancelled")
            return False
        except Exception as e:
            # 恢复流程自身异常：记录后按 L4 处理（绝不静默）
            self.logger.error("[恢复] 恢复流程异常: %s", e, exc_info=True)
            self._fail(f"恢复流程异常：{e}")
            self.tracker.mark_result("exception")
            return False
        finally:
            self.service.end_recovery()
            if watchdog is not None:
                try:
                    watchdog.notify_recovery_done(event.level)
                except Exception as e:
                    self.logger.warning("[恢复] 通知监视器失败: %s", e)
            # 恢复结束后推一次快照，让 UI 从“恢复中”切回正常生命周期。
            try:
                self.service._push_snapshot()
            except Exception as e:
                self.logger.debug("[恢复] 推送恢复结束快照失败: %s", e)
            self.logger.info("[恢复] 处理结束（结果=%s）",
                             self.tracker.stats.last_result)

    # ---------------- 停止任务 ----------------

    def _stop_running_tasks(self, incident: RecoveryIncident) -> None:
        """停止当前正在执行的任务，并等连点/任务线程收尾（释放设备）。"""
        running = []
        try:
            running = self.service.task_queue.get_tasks_by_status(0)
        except Exception as e:
            self.logger.warning("[恢复] 读取执行中任务失败: %s", e)
        reason = (STOP_REASON_STUCK
                  if incident.level == FreezeLevel.UNRECOGNIZED
                  else STOP_REASON_FROZEN)
        for task in running:
            self.logger.warning("[恢复] 停止任务 [%s]（原因=%s）",
                                getattr(task, "task_name", "?"), reason)
            try:
                self.service.executor.stop_task(task, reason=reason)
            except Exception as e:
                self.logger.warning("[恢复] 停止任务失败: %s", e)
        if running:
            try:
                self.service._wait_clicker_stopped(running[0])
                self.service._join_task_threads(running, timeout=5.0)
            except Exception as e:
                self.logger.warning("[恢复] 等待任务线程收尾失败（继续恢复）: %s", e)

    # ---------------- 恢复主流程 ----------------

    def _recover(self, incident: RecoveryIncident) -> bool:
        level = incident.level
        # 输入通道失效：与画面无关，**不点屏幕、不重启游戏/模拟器**。
        # 点都点不了的时候，L1 的"点 X"与 L2/L3 的重启只会让情况更糟。
        if level == FreezeLevel.CONTROL_LOST:
            return self._recover_control(incident)

        if level == FreezeLevel.UNRECOGNIZED:
            env = self._probe_environment()
            self.logger.info("[恢复] 未知场景环境检查：%s", env.detail)
            if not env.screen_ok:
                # 截图都拿不到：先重启模拟器，不要再点屏幕（点击也到不了设备）
                self.logger.warning(
                    "[恢复] 截图失败，跳过脱困点击，直接按模拟器异常处理")
                level = FreezeLevel.EMULATOR_FROZEN
            elif not env.control_ok:
                if self._try_reconnect_control():
                    env = self._probe_environment()
                    self.logger.info("[恢复] 重连后环境检查：%s", env.detail)
                if not env.control_ok:
                    self.logger.warning(
                        "[恢复] 控制实例仍不可用，跳过脱困点击，按模拟器异常处理")
                    level = FreezeLevel.EMULATOR_FROZEN
            if level == FreezeLevel.UNRECOGNIZED:
                if (not env.foreground_query_failed
                        and env.foreground and not self._is_game_foreground(env)):
                    # 游戏闪退/被切走：重启火影比点 X/返回更直接，也避免无效点击
                    self.logger.warning(
                        "[恢复] 火影不在前台（当前=%s），直接重启游戏，跳过脱困点击",
                        env.foreground)
                    if self._restart_game():
                        return True
                    level = FreezeLevel.EMULATOR_FROZEN
                else:
                    recovered, any_response = self._escape_sequence()
                    if recovered:
                        return True
                    if not any_response:
                        # 所有脱困动作都没换来画面变化 → 等同于画面停滞
                        self.logger.warning("[恢复] 脱困各步均无画面响应，按画面停滞处理")
                    else:
                        self.tracker.mark_responsive()
                    level = FreezeLevel.PICTURE_FROZEN

        if level in (FreezeLevel.UNRECOGNIZED, FreezeLevel.PICTURE_FROZEN,
                     FreezeLevel.GAME_FROZEN):
            if self._restart_game():
                return True
            self.tracker.mark_responsive()
            level = FreezeLevel.EMULATOR_FROZEN

        if level == FreezeLevel.EMULATOR_FROZEN:
            if self._restart_emulator():
                return True

        self._fail(self._failure_reason(incident, level))
        return False

    def _failure_reason(self, incident: RecoveryIncident, level: FreezeLevel) -> str:
        if self.tracker.self_diagnosis():
            # 连续多次"画面有响应但始终无法推进"，且从未需要重启游戏/模拟器 → XUAN 自身问题
            return (f"连续 {self.tracker.stats.streak} 次自动恢复失败（画面始终有响应，未触发重启），"
                    f"判断为 XUAN 自身问题，请收集日志反馈")
        return (f"自动恢复失败（级别 {_level_name(level)}）："
                f"{incident.detail or '未知原因'}")

    # ---------------- 输入通道失效（CONTROL_LOST） ----------------

    def _recover_control(self, incident: RecoveryIncident) -> bool:
        """输入通道失效：先停任务（handle 已做），再按状态等待 minitouch 自愈。

        与画面恢复链的区别（很关键）：
        * **不点屏幕**（`_escape_sequence` 需要点击，而点击正是坏掉的能力）；
        * **不重启游戏/模拟器**（那是画面恢复的手段，对输入通道无效且代价大）；
        * 不设固定自愈秒数：控制健康总线 + manager.ready 满足才恢复；
        * 一直等到总体恢复预算（10 分钟）耗尽才停调度器。

        v0.19.1 修复：必须按**设备实际串口**读取健康总线。旧实现读空串桶，
        空桶永远健康 → 恢复流程立即返回，327 次 CONTROL_LOST 全部"重建 0 次已恢复"。
        """
        serial = resolve_control_serial(self.device)
        serial_text = serial or "聚合"
        self.logger.warning(
            "[恢复] 输入通道失效 → 已停止执行中的任务，等待 minitouch 自愈"
            "（串口=%s）", serial_text)

        # 主动恢复：10054 后 MiniTouch 会自己尝试重建，但如果 ADB transport
        # 一起丢了，单靠点击路径没人再触发重建。这里按节拍调用
        # ControlManager.recover_control()，连续失败后升级重启模拟器，
        # 避免旧实现一直被动等到 10 分钟预算耗尽。
        active_attempts = 0
        last_active_at = 0.0
        restart_attempted = False

        def _active_control_reconnect() -> None:
            nonlocal active_attempts, last_active_at, restart_attempted
            now = time.monotonic()
            if now - last_active_at < CONTROL_ACTIVE_RECONNECT_INTERVAL:
                return
            last_active_at = now
            try:
                if self._shutdown_pending():
                    return
            except Exception:
                pass
            device = self.device
            if device is None:
                return
            manager = getattr(device, "control_manager", None)
            current_serial = resolve_control_serial(device) or serial
            try:
                snap = control_health.snapshot(current_serial)
                if snap.ok and manager is not None and bool(getattr(manager, "ready", False)):
                    return
            except Exception as e:
                self.logger.debug("[恢复] 主动重连前读取健康状态失败: %s", e)

            active_attempts += 1
            self.logger.warning(
                "[恢复] 主动重建输入通道（第 %d 次，串口=%s）",
                active_attempts, serial_text)
            recovered = False
            try:
                recover = getattr(manager, "recover_control", None)
                if not callable(recover):
                    # 生产 ControlManager 一定提供该入口；测试/旧替身没有时
                    # 不要退回 device.reconnect()（会重建截图实例并连真实 ADB），
                    # 只依靠等待/状态总线，避免把测试拖成设备探测。
                    return
                recovered = bool(recover())
            except Exception as e:
                self.logger.warning("[恢复] 主动重建输入通道异常: %s", e)
            if recovered:
                self.logger.info("[恢复] 主动重建输入通道成功（第 %d 次）",
                                 active_attempts)
                return
            self.logger.warning(
                "[恢复] 主动重建输入通道失败（第 %d/%d 次）",
                active_attempts, CONTROL_ACTIVE_RESTART_AFTER)

            if (not restart_attempted
                    and active_attempts >= CONTROL_ACTIVE_RESTART_AFTER):
                restart_attempted = True
                self.logger.warning(
                    "[恢复] 主动重连 %d 次仍未恢复，升级为重启模拟器",
                    active_attempts)
                try:
                    if self._restart_emulator():
                        self.logger.info("[恢复] 重启模拟器后控制通道已恢复")
                except Exception as e:
                    self.logger.warning("[恢复] 升级重启模拟器失败: %s", e)

        try:
            return self._machine().wait_control_ready(
                on_poll=_active_control_reconnect)
        except RecoveryBudgetExceeded:
            try:
                snap = control_health.snapshot(serial)
                reason = snap.reason or "minitouch 重建失败"
            except Exception:
                reason = "minitouch 重建失败"
            detail = (f"输入通道不可用（串口={serial_text}，{reason}，"
                      f"恢复总时长超过 {RECOVERY_TOTAL_BUDGET / 60:.0f} 分钟），"
                      f"已停止调度器。请检查模拟器/ADB 后重试")
            if self._state_machine is not None:
                self._state_machine.mark_failed(detail)
            self._fail(detail)
            return False
        except RecoveryCancelled:
            self.logger.info("[恢复] 等待输入通道自愈期间调度器已停止")
            return False

    def _shutdown_pending(self) -> bool:
        """调度器已经在停/已停 → 恢复流程没必要继续等。"""
        try:
            return not bool(getattr(self.service, "running", False))
        except Exception:
            return False

    # ---------------- L1 脱困 ----------------

    def _escape_sequence(self) -> tuple[bool, bool]:
        """依次尝试 X 模板 / 固定坐标 X / 返回；返回 (是否恢复, 是否有响应)。"""
        any_response = False
        steps = (
            ("S1 点主场景 X 模板", self._tap_x_templates),
            ("S2 点固定坐标 X", self._tap_fixed_x),
            ("S3 点返回", self._tap_back),
        )
        for label, action in steps:
            responded = self._act_and_detect(action)
            any_response = any_response or responded
            if responded:
                self.logger.info("[脱困] %s → 有响应", label)
                if self._is_recognizable():
                    self.logger.info("[脱困] 画面已可识别，恢复成功")
                    return True, any_response
            else:
                self.logger.info("[脱困] %s → 无响应", label)
        return False, any_response

    def _act_and_detect(self, action) -> bool:
        """执行动作并判定画面是否有响应（两次取帧，避免过渡动画误判）。"""
        watchdog = self.watchdog
        before = watchdog.capture_small() if watchdog is not None else None
        try:
            with self.operationer.ignoring_stop():
                action()
        except Exception as e:
            self.logger.warning("[脱困] 动作执行失败: %s", e)
            return False
        time.sleep(float(WATCHDOG_PROBE_WAIT_SECONDS))
        after = watchdog.capture_small() if watchdog is not None else None
        if watchdog is not None and watchdog.changed(before, after):
            return True
        time.sleep(1.0)
        after2 = watchdog.capture_small() if watchdog is not None else None
        return bool(watchdog is not None and watchdog.changed(before, after2))

    def _tap_x_templates(self) -> None:
        self.operationer.search_and_click(
            [
                self.operationer.get_element("X-普通", "主场景"),
                self.operationer.get_element("X-广告-1", "主场景"),
                self.operationer.get_element("X-广告-2", "主场景"),
            ],
            [],
            max_attempts=2,
            once_max_attempts=1,
            wait_time=0,
        )

    def _tap_fixed_x(self) -> None:
        element = self.operationer.get_element("X", "主场景")
        if element is not None:
            self.operationer.click_and_wait(element, wait_time=0)

    def _tap_back(self) -> None:
        element = self.operationer.get_element("返回", "主场景")
        if element is not None:
            self.operationer.click_and_wait(element, wait_time=0)

    def _is_recognizable(self) -> bool:
        watchdog = self.watchdog
        return bool(watchdog is not None and watchdog.is_recognizable())

    # ---------------- L2 重启游戏 ----------------

    def _machine(self) -> RecoveryStateMachine:
        if self._state_machine is None:
            self._state_machine = RecoveryStateMachine(
                self, budget_seconds=RECOVERY_TOTAL_BUDGET)
        return self._state_machine

    def _restart_game(self) -> bool:
        self.tracker.mark_restart()
        self.logger.warning("[恢复] L2 重启游戏（状态机）")
        watchdog = self.watchdog
        if watchdog is not None:
            watchdog.suspend("game-restart")
        return self._machine().restart_game()

    # ---------------- L3 启停模拟器 ----------------

    def _restart_emulator(self) -> bool:
        self.tracker.mark_restart()
        self.logger.warning("[恢复] L3 启停模拟器（状态机）")
        watchdog = self.watchdog
        if watchdog is not None:
            watchdog.suspend("emulator-restart")
        return self._machine().restart_emulator()

    # ---------------- L4 通知用户 ----------------

    def _fail(self, reason: str) -> None:
        self.logger.error("[恢复] %s", reason)
        try:
            store = getattr(self.service, "task_failure_store", None)
            if store is None:
                store = getattr(self.service, "failure_store", None)
            if store is None:
                raise AttributeError("服务没有失败条幅存储")
            store.record_system(
                "system", "自动恢复失败", reason,
                self.tracker.stats.last_result)
        except Exception as e:
            self.logger.warning("[恢复] 记录系统条幅失败: %s", e)
        try:
            self.service._notify_user("Xuan 自动恢复失败", reason)
        except Exception as e:
            self.logger.warning("[恢复] 发送桌面通知失败: %s", e)
        try:
            self.service._push_snapshot()
        except Exception as e:
            self.logger.warning("[恢复] 推送快照失败: %s", e)
        self.service.request_stop(f"自动恢复失败：{reason}")


__all__ = [
    "RecoveryController", "RecoveryIncident", "RecoveryTracker", "RecoveryStats",
    "RECOVERY_STREAK_LIMIT", "RECOVERY_TOTAL_BUDGET",
]
