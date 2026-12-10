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
from dataclasses import dataclass
from typing import Any

from backend.core.control_health import control_health, resolve_control_serial
from backend.core.legacy.Exceptions import STOP_REASON_FROZEN, STOP_REASON_STUCK
from backend.services.watchdog_service import (
    FreezeLevel, WATCHDOG_PROBE_WAIT_SECONDS, _level_name,
)

# 重启游戏后等回前台的上限
GAME_FRONT_TIMEOUT = 120.0
# 重启游戏/模拟器后等"可识别场景"的上限
T_RECOVER = 180.0
# 输入通道失效后等 minitouch 自愈的预算（它有 3/6/12→30s 退避重建）
CONTROL_RECOVER_TIMEOUT = 30.0
# 等模拟器进程退出/设备就绪
EMU_STOP_TIMEOUT = 60.0
DEVICE_READY_TIMEOUT = 120.0
# 连续恢复失败达到该次数（且每次都"画面有响应"、从未触发重启）→ 判 XUAN 自身问题
RECOVERY_STREAK_LIMIT = 3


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


class RecoveryController:
    """把一次事故从"检测"推进到"恢复/通知"的状态机。"""

    def __init__(self, service: Any):
        self.service = service
        self._streak = 0            # 连续进入恢复流程的次数
        self._responsive_streak = 0  # 其中"画面始终有响应"的次数
        self._restart_issued = 0    # 触发过 L2/L3 的次数（用于区分游戏/模拟器问题）
        self._last_result = ""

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
        if not self.service.begin_recovery():
            self.logger.warning(
                "[恢复] 已有恢复流程在执行，忽略本次告警 [%s]", _level_name(event.level))
            return False
        watchdog = self.watchdog
        self._streak += 1
        self.logger.warning(
            "[恢复] 开始处理 [%s] 任务=%s 场景=%s 详情=%s",
            _level_name(event.level), getattr(event, "task_name", ""),
            getattr(event, "scene_name", ""), getattr(event, "detail", ""))
        try:
            self._stop_running_tasks(event)
            recovered = self._recover(event)
            if recovered:
                self._streak = 0
                self._responsive_streak = 0
                self._restart_issued = 0
                self._last_result = "recovered"
                if watchdog is not None:
                    watchdog.resume("recovery-done")
                self.logger.info("[恢复] 已恢复，任务将在下一轮扫描继续")
            else:
                self._last_result = "failed"
            return recovered
        except Exception as e:
            # 恢复流程自身异常：记录后按 L4 处理（绝不静默）
            self.logger.error("[恢复] 恢复流程异常: %s", e, exc_info=True)
            self._fail(f"恢复流程异常：{e}")
            self._last_result = "exception"
            return False
        finally:
            self.service.end_recovery()
            if watchdog is not None:
                try:
                    watchdog.notify_recovery_done(event.level)
                except Exception as e:
                    self.logger.warning("[恢复] 通知监视器失败: %s", e)
            self.logger.info("[恢复] 处理结束（结果=%s）", self._last_result)

    # ---------------- 停止任务 ----------------

    def _stop_running_tasks(self, event) -> None:
        """停止当前正在执行的任务，并等连点/任务线程收尾（释放设备）。"""
        running = []
        try:
            running = self.service.task_queue.get_tasks_by_status(0)
        except Exception as e:
            self.logger.warning("[恢复] 读取执行中任务失败: %s", e)
        reason = (STOP_REASON_STUCK
                  if event.level == FreezeLevel.UNRECOGNIZED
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

    def _recover(self, event) -> bool:
        level = event.level
        # 输入通道失效：与画面无关，**不点屏幕、不重启游戏/模拟器**。
        # 点都点不了的时候，L1 的"点 X"与 L2/L3 的重启只会让情况更糟。
        if level == FreezeLevel.CONTROL_LOST:
            return self._recover_control(event)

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
                        self._responsive_streak += 1
                    level = FreezeLevel.PICTURE_FROZEN

        if level in (FreezeLevel.UNRECOGNIZED, FreezeLevel.PICTURE_FROZEN,
                     FreezeLevel.GAME_FROZEN):
            if self._restart_game():
                return True
            self._responsive_streak += 1
            level = FreezeLevel.EMULATOR_FROZEN

        if level == FreezeLevel.EMULATOR_FROZEN:
            if self._restart_emulator():
                return True

        self._fail(self._failure_reason(event, level))
        return False

    def _failure_reason(self, event, level) -> str:
        if (self._streak >= RECOVERY_STREAK_LIMIT
                and self._responsive_streak >= RECOVERY_STREAK_LIMIT
                and self._restart_issued == 0):
            # 连续多次"画面有响应但始终无法推进"，且从未需要重启游戏/模拟器 → XUAN 自身问题
            return (f"连续 {self._streak} 次自动恢复失败（画面始终有响应，未触发重启），"
                    f"判断为 XUAN 自身问题，请收集日志反馈")
        return (f"自动恢复失败（级别 {_level_name(level)}）："
                f"{getattr(event, 'detail', '') or '未知原因'}")

    # ---------------- 输入通道失效（CONTROL_LOST） ----------------

    def _recover_control(self, event) -> bool:
        """输入通道失效：先停任务（handle 已做），再等 minitouch 自愈；仍不行就停调度器。

        与画面恢复链的区别（很关键）：
        * **不点屏幕**（`_escape_sequence` 需要点击，而点击正是坏掉的能力）；
        * **不重启游戏/模拟器**（那是画面恢复的手段，对输入通道无效且代价大）；
        * minitouch 自己有 3/6/12→30s 退避重建，这里只是"等它"；
        * 超过预算仍不可用 → 记 ERROR + 停调度器（不能点就等于跑不了）。

        v0.19.1 修复：必须按**设备实际串口**读取健康总线。旧实现读空串桶，
        空桶永远健康 → 恢复流程立即返回，327 次 CONTROL_LOST 全部"重建 0 次已恢复"。
        """
        serial = resolve_control_serial(self.device)
        serial_text = serial or "聚合"
        self.logger.warning(
            "[恢复] 输入通道失效 → 已停止执行中的任务，等待 minitouch 自愈"
            "（串口=%s）", serial_text)
        deadline = time.monotonic() + CONTROL_RECOVER_TIMEOUT
        snap = control_health.snapshot(serial)
        while time.monotonic() < deadline:
            snap = control_health.snapshot(serial)
            manager = getattr(self.device, "control_manager", None)
            # 没有 device/manager 的测试桩：只按健康总线判断，保持兼容
            control_ready = (True if manager is None
                             else bool(getattr(manager, "ready", False)))
            if snap.ok and control_ready:
                self.logger.info(
                    "[恢复] 输入通道已恢复（串口=%s，重建 %d 次），任务将在下一轮扫描继续",
                    serial_text, snap.rebuilds)
                return True
            if self._shutdown_pending():
                return False
            time.sleep(1.0)

        # 输入通道坏不代表模拟器一定坏：若截图也失败/设备未就绪，先尝试重启模拟器；
        # 若截图正常，则保持原语义（停调度器 + 通知），不为纯 MiniTouch 问题重启模拟器。
        env = self._probe_environment()
        self.logger.info("[恢复] 输入通道恢复超时后环境检查（串口=%s）：%s",
                         serial_text, env.detail)
        if not env.screen_ok:
            self.logger.warning(
                "[恢复] 输入通道不可用且截图失败，尝试重启模拟器")
            if self._restart_emulator():
                return True
        detail = (f"输入通道不可用（串口={serial_text}，"
                  f"{snap.reason or 'minitouch 重建失败'}，"
                  f"已等待 {CONTROL_RECOVER_TIMEOUT:.0f}s），已停止调度器。"
                  f"请检查模拟器/ADB 后重试")
        # `_fail()` 内已有"记录失败条 → 桌面通知 → 推送快照 → request_stop（停调度器）"，
        # 与其它级别的终局一致，这里不再另起线程重复停一次。
        self._fail(detail)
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

    def _restart_game(self) -> bool:
        self._restart_issued += 1
        self.logger.warning("[恢复] L2 重启游戏")
        watchdog = self.watchdog
        if watchdog is not None:
            watchdog.suspend("game-restart")
        try:
            with self.operationer.ignoring_stop():
                self.operationer.app_restart()
        except Exception as e:
            self.logger.error("[恢复] 重启游戏失败: %s", e)
            return False
        if not self._wait_front(GAME_FRONT_TIMEOUT):
            self.logger.warning("[恢复] 重启后游戏未回到前台")
        recovered = bool(watchdog is not None
                         and watchdog.wait_recognizable(T_RECOVER))
        if recovered:
            self.logger.info("[恢复] 重启游戏后画面已恢复")
        return recovered

    def _wait_front(self, timeout: float) -> bool:
        """等游戏回到前台（用包名比较，兼容 dict/元组两种 current_app 返回）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.device.current_app_package == self.device.package_name:
                    return True
            except Exception as e:
                self.logger.debug("[恢复] 查询前台应用失败: %s", e)
            time.sleep(5.0)
        return False

    # ---------------- L3 启停模拟器 ----------------

    def _restart_emulator(self) -> bool:
        self._restart_issued += 1
        self.logger.warning("[恢复] L3 启停模拟器")
        watchdog = self.watchdog
        if watchdog is not None:
            watchdog.suspend("emulator-restart")
        stopped = False
        try:
            with self.operationer.ignoring_stop():
                stopped = bool(self.device.stop_emulator())
        except Exception as e:
            self.logger.error("[恢复] 关闭模拟器失败: %s", e)
        if stopped:
            self._wait_device_gone(EMU_STOP_TIMEOUT)
            try:
                with self.operationer.ignoring_stop():
                    started = bool(self.device.start_emulator())
            except Exception as e:
                self.logger.error("[恢复] 启动模拟器失败: %s", e)
                started = False
            if not started:
                self.logger.error("[恢复] 模拟器启动指令失败")
                return False
        else:
            # 其它模拟器：没有单独关闭能力，退化为 adb reboot
            self.logger.warning("[恢复] 当前模拟器不支持按实例关闭，改用 adb 重启")
            try:
                with self.operationer.ignoring_stop():
                    if not self.device.restart_emulator():
                        return False
            except Exception as e:
                self.logger.error("[恢复] adb 重启模拟器失败: %s", e)
                return False
        self._wait_device_ready(DEVICE_READY_TIMEOUT)
        try:
            if not self.device.reconnect():
                self.logger.error("[恢复] 模拟器重连失败")
                return False
            with self.operationer.ignoring_stop():
                self.operationer.app_start()
        except Exception as e:
            self.logger.error("[恢复] 模拟器重连/启动游戏失败: %s", e)
            return False
        recovered = bool(watchdog is not None
                         and watchdog.wait_recognizable(T_RECOVER))
        if recovered:
            self.logger.info("[恢复] 模拟器重启后画面已恢复")
        return recovered

    def _wait_device_gone(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.device.screen_cap() is None:
                return
            time.sleep(2.0)
        self.logger.warning("[恢复] 等待模拟器退出超时（%.0fs）", timeout)

    def _wait_device_ready(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.device.screen_cap() is not None:
                    return True
            except Exception as e:
                self.logger.debug("[恢复] 等待设备就绪: %s", e)
            time.sleep(2.0)
        self.logger.warning("[恢复] 等待设备就绪超时（%.0fs）", timeout)
        return False

    # ---------------- L4 通知用户 ----------------

    def _fail(self, reason: str) -> None:
        self.logger.error("[恢复] %s", reason)
        try:
            self.service.failure_store.record_system(
                "system", "自动恢复失败", reason, self._last_result)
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
    "RecoveryController", "RECOVERY_STREAK_LIMIT",
    "GAME_FRONT_TIMEOUT", "T_RECOVER", "EMU_STOP_TIMEOUT", "DEVICE_READY_TIMEOUT",
]
