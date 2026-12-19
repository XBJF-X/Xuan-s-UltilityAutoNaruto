"""超时/卡死监视器 —— 无法识别判定、画面停滞判定、冷启动冻结（v0.18 重构）。

职责（与 v0.17 的差异）：

1. **不再有"场景停留 = 卡死"判定**。任务在同一个场景停留多久都是正常的（任务执行器
   自己用 `task_max_duration` 兜底）；只有"长时间**无法识别**"才进入脱困流程。
2. **无法识别（UNRECOGNIZED）**：`未知场景` / `未知含X场景` 连续超过 `T_UNKNOWN`（60s），
   且（画面最近 `STATIC_RECENT`（30s）无明显变化 **或** 未知已超过 `T_UNKNOWN_HARD`（180s））。
   后半个条件避免把"长加载动画/过场"当成卡死。
3. **画面停滞（PICTURE_FROZEN）**：全局判定（与场景无关）；但任务可通过
   `static_picture_scenes` / `allows_static_picture(scene)` 声明“任务设计上就要在此场景
   长时间静止”（如冬日烟花季主页连点约 3 小时），命中时跳过 PICTURE_FROZEN 与探针点击并
   重置静止计时（无法识别/输入通道/截图失败检测保留）。其余情况帧差无变化 ≥
   `WATCHDOG_STATIC_SECONDS`（固定 60s）→ 探针点击（X_探针1/2、返回）→ 仍静止才告警。
4. **冷启动冻结（SUSPENDED）**：重启游戏/模拟器期间不判任何事故；看到第一个可识别画面
   （连续 `SUSPEND_CONFIRM_FRAMES` 帧）自动解冻；`T_SUSPEND_MAX`（300s）兜底解冻。
   冻结能力开放给任务（`BaseTask.expect_restart`），"游戏版本更新 → 点重启游戏"也能用。
5. 截图连续失败达到上限 → `EMULATOR_FROZEN`（很可能模拟器/控制实例已崩）。

事故处置（脱困 → 重启游戏 → 启停模拟器 → 通知用户）不在本模块：由
`services/scheduler/recovery.py` 的 `RecoveryController` 负责。

固定判定参数：全部为代码常量（WATCHDOG_*），不读取 Config。
"""
from __future__ import annotations

import logging
import threading
import time
import traceback
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Callable, List, Optional, TYPE_CHECKING

import cv2
import numpy as np

from backend.core.control_health import control_health, resolve_control_serial

# 看门狗固定参数（2026-12-11 用户原则：不是用户参数，禁止从 Config 读取）。
WATCHDOG_ENABLED = True
WATCHDOG_INTERVAL_SECONDS = 5.0
WATCHDOG_STATIC_SECONDS = 60.0
WATCHDOG_STATIC_THRESHOLD = 1.0
WATCHDOG_PROBE_WAIT_SECONDS = 3.0
WATCHDOG_SCREENSHOT_FAIL_LIMIT = 3
WATCHDOG_CONTROL_LOST_GRACE_SECONDS = 5.0

if TYPE_CHECKING:
    from backend.core.legacy.Config import Config
    from backend.core.legacy.Device import Device
    from backend.core.legacy.Operationer import Operationer
    from backend.core.legacy.Task.BaseTask import BaseTask

# ===== 判定阈值（v0.18 用户确认：T_UNKNOWN=60s） =====
T_UNKNOWN = 60.0
"""未知场景持续多久触发脱困。"""

T_UNKNOWN_HARD = 180.0
"""无论画面是否在变化，未知超过它就脱困（兜住长加载）。"""

STATIC_RECENT = 30.0
"""判"画面最近是否稳定"的窗口（配合 T_UNKNOWN）。"""

T_SUSPEND_MAX = 300.0
"""冷启动冻结的兜底上限：超过后强制解冻并重新计时。"""

SUSPEND_CONFIRM_FRAMES = 2
"""解冻需要连续识别到几帧已知场景（防单帧误识别）。"""

# 未知场景名（两者互换不重置计时）
UNKNOWN_WITH_X_SCENE = "未知含X场景"
UNKNOWN_SCENES = {"未知场景", UNKNOWN_WITH_X_SCENE}


from backend.services.scheduler.watchdog_state import (  # noqa: E402
    SceneCategory,
    SceneHoldState,
    SuspensionState,
)

# 场景分类策略：先放 watchdog 内部常量；后续你补充加载/维护场景名时直接扩展。
SCENE_LOGIN_PREFIXES: tuple[str, ...] = ("登录界面",)
SCENE_UPDATE_NAMES: frozenset[str] = frozenset({
    "版本更新1", "版本更新2", "安装包更新异常",
})
SCENE_LOADING_NAMES: frozenset[str] = frozenset()
SCENE_MAINTENANCE_NAMES: frozenset[str] = frozenset()


class FreezeLevel(IntEnum):
    """事故级别（与 recovery.py 的升级链对应）"""
    UNRECOGNIZED = 1      # 长时间无法识别 → 脱困
    PICTURE_FROZEN = 2    # 画面停滞（探针无响应）→ 重启游戏
    GAME_FROZEN = 3       # 重启游戏后仍无响应 → 启停模拟器
    EMULATOR_FROZEN = 4   # 截图持续失败 / 模拟器重启后仍无响应 → 通知用户
    CONTROL_LOST = 5      # 输入通道不可用（minitouch 挂了）→ 停任务 → 等重连 → 停调度器


def _level_name(level) -> str:
    """级别的可读名（取值非法时退化为原值，不因日志格式化抛错）。"""
    try:
        return FreezeLevel(level).name
    except (TypeError, ValueError):
        return str(level)


def _scene_name(scene) -> str:
    """场景对象/字符串 → 场景名（None/异常返回空串）。"""
    if scene is None:
        return ""
    name = getattr(scene, "name", None)
    if isinstance(name, str) and name:
        return name
    return scene if isinstance(scene, str) else ""


def is_known_scene(scene) -> bool:
    """是否识别到"已知场景"（未知组/空场景都算未识别）。"""
    name = _scene_name(scene)
    return bool(name) and name not in UNKNOWN_SCENES


def is_playable_scene(scene) -> bool:
    """是否可操作场景：已知场景，或“未知含X场景”（可点 X 关掉，不算卡死）。"""
    name = _scene_name(scene)
    return bool(name) and (name == UNKNOWN_WITH_X_SCENE
                           or name not in UNKNOWN_SCENES)


@dataclass
class FreezeEvent:
    """卡死事件：由监视器产生，通过 on_freeze 回调交给调度器恢复流程。"""
    level: FreezeLevel
    task_name: str = ""
    scene_name: str = ""
    static_seconds: float = 0.0
    detail: str = ""
    timestamp: float = field(default_factory=time.time)


class TimeoutWatchdog:
    """超时/卡死监视器（每个调度器一个实例，随调度器 start/stop 启停）。"""

    # 帧对比时统一缩放到的尺寸（足够小以降低开销，且保留画面结构差异）
    _FRAME_W, _FRAME_H = 160, 90

    def __init__(self,
                 config: "Config",
                 device: "Device",
                 operationer: "Operationer",
                 logger: logging.Logger,
                 on_freeze: Optional[Callable[[FreezeEvent], None]] = None):
        self.config = config
        self.device = device
        self.operationer = operationer
        self.logger = logger.getChild("Watchdog")
        self.on_freeze = on_freeze

        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

        # ---- 任务侧状态 ----
        self._current_task: Optional["BaseTask"] = None
        self._last_scene: Optional[str] = None
        self._unknown_since: Optional[float] = None

        # ---- 画面侧状态 ----
        self._last_frame: Optional[np.ndarray] = None
        self._static_since: float = time.monotonic()
        self._capture_fail_count: int = 0
        # 当前处于“任务声明允许长时间静止”的场景（仅用于一次性日志/离开提示）
        self._static_exempt_scene: Optional[str] = None

        # ---- 告警状态机 ----
        self._awaiting_recovery = False
        self._last_game_restart: float = 0.0

        # ---- 冷启动冻结（状态对象，批次 B4b）----
        self._suspend = SuspensionState()

        # ---- 场景分类 hold（登录/更新/加载/停服；与冷启动 suspend 分开）----
        self._scene_hold = SceneHoldState()

        # ---- 事件历史（供排查，仅保留最近 50 条）----
        self._event_history: List[FreezeEvent] = []

        # ---- 一次性告警去重 ----
        self._warned_keys: set = set()

    # ================================================================
    # 固定判定参数（仅代码常量，不读 Config）
    # ================================================================

    def _warn_once(self, key: str, message: str):
        with self._lock:
            if key in self._warned_keys:
                return
            self._warned_keys.add(key)
        self.logger.warning(message)

    def static_threshold(self) -> float:
        """画面静止判定阈值（固定 60s，代码常量）。"""
        return WATCHDOG_STATIC_SECONDS

    def probe_wait(self) -> float:
        """探针等待秒数（固定 3s，代码常量）。"""
        return WATCHDOG_PROBE_WAIT_SECONDS

    # ================================================================
    # 生命周期
    # ================================================================

    def start(self):
        """启动后台检测线程（幂等）"""
        if self._running:
            return
        if not WATCHDOG_ENABLED:
            self.logger.info("超时监视器已在配置中禁用")
            return
        self._running = True
        self._thread = threading.Thread(target=self._monitor_loop,
                                        name="TimeoutWatchdog",
                                        daemon=True)
        self._thread.start()
        self.logger.info("超时监视器已启动（v0.18：无法识别 + 画面停滞 + 冷启动冻结）")

    def stop(self):
        """停止后台检测线程"""
        self._running = False
        with self._lock:
            self._current_task = None
            self._suspend.reset()
            self._static_exempt_scene = None
        self.logger.info("超时监视器已停止")

    def attach_task(self, task: "BaseTask"):
        """任务开始执行：将监视器交给任务并重置检测状态（**保留冷启动冻结**）。

        保留冻结的原因：任务可能在游戏加载页启动，此时冻结期还没结束，
        不该马上开始"无法识别"计时。
        """
        now = time.monotonic()
        with self._lock:
            self._current_task = task
            self._last_scene = None
            self._unknown_since = None
            self._static_since = now
            self._last_frame = None
            self._capture_fail_count = 0
            self._awaiting_recovery = False
            self._static_exempt_scene = None
            self._suspend.clear_confirm()
            self._scene_hold.clear()
            self._warned_keys.clear()
        task.attach_watchdog(self)
        self.logger.debug(f"开始监视任务 [{task.task_name}]")

    def detach_task(self, task: "BaseTask"):
        """任务结束/被停止：收回监视器。"""
        with self._lock:
            if self._current_task is task:
                self._current_task = None
                self._unknown_since = None
                self._static_exempt_scene = None
                self._suspend.clear_confirm()
                self._scene_hold.clear()
        task.detach_watchdog()
        self.logger.debug(f"停止监视任务 [{task.task_name}]")

    # ================================================================
    # 任务侧接口：心跳 / 冻结
    # ================================================================

    def _classify_scene(self, name: str) -> Optional[SceneCategory]:
        """场景名 → 看门狗分类；None 表示“未识别/无信息”，不改变当前 hold。"""
        if not name:
            return None
        if any(name.startswith(prefix) for prefix in SCENE_LOGIN_PREFIXES):
            return SceneCategory.LOGIN
        if name in SCENE_UPDATE_NAMES:
            return SceneCategory.UPDATE
        if name in SCENE_LOADING_NAMES:
            return SceneCategory.LOADING
        if name in SCENE_MAINTENANCE_NAMES:
            return SceneCategory.MAINTENANCE
        if name in UNKNOWN_SCENES:
            return None
        return SceneCategory.NORMAL

    def _is_playable_scene(self, name: str) -> bool:
        """是否“可操作场景”：已知可操作场景，或可点 X 的未知场景。"""
        return (self._classify_scene(name) is SceneCategory.NORMAL
                or name == UNKNOWN_WITH_X_SCENE)

    def _apply_scene_category_locked(self, category: Optional[SceneCategory]) -> None:
        """在锁内更新场景分类并 hold/release（调用方必须持有 self._lock）。"""
        if category is None:
            return
        now = time.monotonic()
        if category is SceneCategory.NORMAL:
            if not self._scene_hold.clear():
                return
            self._last_frame = None
            self._static_since = now
            self._unknown_since = None
            self.logger.info("看门狗场景冻结解除（回到可操作场景）")
            return
        if self._scene_hold.active:
            return
        self._scene_hold.enter(category, now)
        self._unknown_since = None
        self._last_frame = None
        self._static_since = now
        self.logger.info(
            "看门狗场景冻结（%s）：%s 期间不判 UNRECOGNIZED/PICTURE_FROZEN",
            self._scene_hold.reason, category.value)

    def is_scene_held(self) -> bool:
        with self._lock:
            return self._scene_hold.active

    def heartbeat(self, scene_name: Optional[str] = None):
        """任务每轮场景识别后上报当前场景。

        - 更新“无法识别”计时；
        - 按场景分类自动 hold/release（登录/更新/加载/停服）；
        - 冷启动冻结期间，只有**可操作场景**连续 2 帧才解冻。
        """
        name = scene_name if isinstance(scene_name, str) else _scene_name(scene_name)
        now = time.monotonic()
        should_resume = False
        with self._lock:
            if self._current_task is None:
                return
            self._last_scene = name or self._last_scene
            category = self._classify_scene(name)
            self._apply_scene_category_locked(category)
            if name in UNKNOWN_SCENES:
                if self._unknown_since is None:
                    self._unknown_since = now
            else:
                # 识别出任何已知场景（或未上报）→ 未知计时从零开始
                self._unknown_since = None if name else self._unknown_since
            if self._suspend.active(now):
                if self._is_playable_scene(name):
                    should_resume = (
                        self._suspend.confirm() >= SUSPEND_CONFIRM_FRAMES)
                else:
                    self._suspend.clear_confirm()
        if should_resume:
            self.resume("recognized")

    def suspend(self, reason: str = "", max_seconds: Optional[float] = None) -> None:
        """冻结监视器（重启游戏/模拟器期间不判任何事故；幂等）。"""
        limit = T_SUSPEND_MAX if max_seconds is None else max(1.0, float(max_seconds))
        now = time.monotonic()
        with self._lock:
            self._suspend.suspend(reason or "restart", limit, now)
            # 冻结期不计入"无法识别"，解冻后重新计时
            self._unknown_since = None
            self._last_frame = None
            self._static_since = now
            self._static_exempt_scene = None
        self.logger.info(f"监视器已冻结（{self._suspend.reason}，最多 {limit:.0f}s，"
                         f"识别到第一个可操作场景后解冻）")

    def resume(self, reason: str = "") -> None:
        """解冻并重置全部计时。"""
        now = time.monotonic()
        with self._lock:
            was = self._suspend.resume(now)
            self._unknown_since = None
            self._last_frame = None
            self._static_since = now
            self._capture_fail_count = 0
            self._static_exempt_scene = None
            # 显式 resume 也解除场景 hold；若当前仍是登录/更新页，下一次 heartbeat 会重新 hold
            self._scene_hold.clear()
        if was:
            self.logger.info(f"监视器已解冻（{reason or 'ok'}）")

    def is_suspended(self) -> bool:
        return self._suspend.active()

    def _control_serial(self) -> str:
        """当前控制通道的串口（健康总线按串口分桶）。

        优先取**控制实例自己的 serial**：MuMu 端口被占自动 +1 时，实际串口与
        配置里的不同（`MiniTouch.serial` 会改成实际值），用配置值会查错桶。
        解析逻辑与 recovery 共用 `resolve_control_serial`，避免两套口径。
        """
        return resolve_control_serial(self.device)

    def suspend_remaining(self) -> float:
        return self._suspend.remaining()

    def is_recognizable(self) -> bool:
        """当前画面是否是可操作场景（供恢复流程验证）。"""
        frame = self._capture_frame()
        if frame is None:
            return False
        return self._is_playable_scene(self._recognize(frame))

    def read_scene_name(self) -> str:
        """读当前场景名（供启动/恢复状态机使用）；截图失败返回空串。"""
        frame = self._capture_frame()
        if frame is None:
            return ""
        try:
            return self._recognize(frame)
        except Exception as e:
            self.logger.debug("读取当前场景失败: %s", e)
            return ""

    def is_login_scene(self, name: str | None = None) -> bool:
        name = self.read_scene_name() if name is None else str(name or "")
        return bool(name and name.startswith("登录界面"))

    def is_playable_scene(self, name: str | None = None) -> bool:
        name = self.read_scene_name() if name is None else str(name or "")
        return bool(name and self._is_playable_scene(name))

    def wait_recognizable(self, timeout: float = 180.0,
                          confirm_frames: int = SUSPEND_CONFIRM_FRAMES) -> bool:
        """等待第一个**可操作**画面（解冻后返回 True；超时解冻并返回 False）。

        登录/更新/加载页虽然“已知”，但不是可操作画面，不能提前解冻重启冻结。
        """
        deadline = time.monotonic() + max(0.1, float(timeout))
        confirm = 0
        while time.monotonic() < deadline:
            frame = self._capture_frame()
            if frame is not None and self._is_playable_scene(self._recognize(frame)):
                confirm += 1
                if confirm >= max(1, int(confirm_frames)):
                    self.resume("recognized")
                    return True
            else:
                confirm = 0
            time.sleep(1.0)
        self.logger.warning(f"等待可操作画面超时（{timeout:.0f}s），解冻并重新计时")
        self.resume("wait-timeout")
        return False

    def notify_recovery_done(self, level):
        """告警处理完毕：解除挂起并重置计时（恢复流程结束时调用）。"""
        now = time.monotonic()
        with self._lock:
            self._awaiting_recovery = False
            self._last_frame = None
            self._capture_fail_count = 0
            self._static_since = now
            self._unknown_since = None
            self._static_exempt_scene = None
            self._suspend.clear_confirm()
            if level == FreezeLevel.GAME_FROZEN:
                self._last_game_restart = now
        self.logger.info(f"告警 [{_level_name(level)}] 处理完毕")

    def get_status(self) -> dict:
        """当前监视状态（供 API/调试使用）"""
        now = time.monotonic()
        with self._lock:
            return {
                "running": self._running,
                "current_task": self._current_task.task_name
                if self._current_task else None,
                "last_scene": self._last_scene,
                "unknown_seconds": (round(now - self._unknown_since, 1)
                                    if self._unknown_since else 0.0),
                "static_seconds": round(now - self._static_since, 1),
                **self._suspend.snapshot(now),
                "awaiting_recovery": self._awaiting_recovery,
                "recent_events": [{
                    "level": FreezeLevel(e.level).name,
                    "task": e.task_name,
                    "scene": e.scene_name,
                    "detail": e.detail,
                    "time": time.strftime("%H:%M:%S", time.localtime(e.timestamp)),
                } for e in self._event_history[-10:]],
            }

    # ================================================================
    # 内部：后台检测循环
    # ================================================================

    def _monitor_loop(self):
        """后台检测主循环（间隔/换算异常只降级本轮，不让线程静默死亡）。"""
        while self._running:
            try:
                self._check_once()
                interval = max(1.0, float(WATCHDOG_INTERVAL_SECONDS))
            except (TypeError, ValueError) as e:
                self.logger.warning("检测间隔配置非法（%s），本轮按默认 5 秒处理", e)
                interval = 5.0
            except Exception:
                self.logger.error("超时监视器检测异常:\n%s", traceback.format_exc())
                interval = 5.0
            except BaseException:
                self.logger.error("超时监视器致命异常，监视线程退出:\n%s",
                                  traceback.format_exc())
                self._running = False
                return
            deadline = time.monotonic() + interval
            while self._running and time.monotonic() < deadline:
                time.sleep(0.2)

    def _check_once(self):
        """单轮检测：输入通道 → 截图 → 帧差 → 无法识别 / 画面停滞 / 截图失败。"""
        now = time.monotonic()
        with self._lock:
            if self._current_task is None or self._awaiting_recovery:
                return
            task = self._current_task
            last_scene = self._last_scene or ""
            suspended = self._suspend.active(now)
            suspend_until = self._suspend.until
            unknown_since = self._unknown_since
        if suspended:
            self._try_autoresume(now, suspend_until)
            return

        # ---- 0. 输入通道（minitouch）不可用：点不动就等于跑不了 ----
        # 以前这里没人管：`MiniTouch.click()` 在未就绪时直接 return，任务会一直
        # "点"但屏幕上什么都不发生。现在由健康总线（每次点击/重建上报）驱动。
        # 按串口分桶：多配置并行时，A 的 minitouch 挂了不能把 B 也判成失效。
        control = control_health.snapshot(self._control_serial())
        if not control.ok:
            # 注意不能用 `x or 5`：配置成 0 表示"不宽限"，`0 or 5` 会把它变回 5。
            raw_grace = WATCHDOG_CONTROL_LOST_GRACE_SECONDS
            try:
                grace = max(0.0, float(raw_grace))
            except (TypeError, ValueError):
                grace = 5.0
            failed_for = control.failed_for(now)
            if failed_for >= grace:
                self._raise(FreezeLevel.CONTROL_LOST,
                            f"输入通道失效 {failed_for:.0f}s：{control.reason or 'minitouch 不可用'}")
                return

        # ---- 1. 截图（连续失败 → 模拟器卡死）----
        frame = self._capture_frame()
        if frame is None:
            self._capture_fail_count += 1
            fail_limit = int(WATCHDOG_SCREENSHOT_FAIL_LIMIT)
            self.logger.warning(f"截图失败 ({self._capture_fail_count}/{fail_limit})")
            if self._capture_fail_count >= fail_limit:
                self._raise(FreezeLevel.EMULATOR_FROZEN,
                            detail=f"连续 {fail_limit} 次截图失败，模拟器可能已卡死")
            return
        self._capture_fail_count = 0

        # ---- 场景分类 hold：登录/更新/加载/停服期间跳过场景相关判定 ----
        # 控制通道/截图失败仍在上方检测，保证设备真死时仍能告警。
        with self._lock:
            scene_held = self._scene_hold.active
        if scene_held:
            return

        small = self._normalize_frame(frame)
        static_seconds = self._update_static_state(small, now)

        # ---- 2. 无法识别判定（优先于画面停滞：先用轻量的脱困，而不是直接重启游戏）----
        unknown_seconds = (now - unknown_since) if unknown_since else 0.0
        if (unknown_seconds >= T_UNKNOWN
                and (static_seconds >= STATIC_RECENT
                     or unknown_seconds >= T_UNKNOWN_HARD)):
            self._raise(
                FreezeLevel.UNRECOGNIZED,
                detail=(f"已 {unknown_seconds:.0f} 秒无法识别场景"
                        f"（最近静止 {static_seconds:.0f}s），任务可能卡在渲染异常/加载页"))
            return

        # ---- 3. 画面停滞判定（全局；任务声明允许静止的场景除外）----
        if self._task_allows_static_picture(task, last_scene):
            # 任务设计上就要在此场景长时间静止（如冬日烟花季主页连点约 3h）：
            # 不判 PICTURE_FROZEN、也不做探针点击；持续重置静止计时，离开后重新按 60s 观察。
            if self._static_exempt_scene != last_scene:
                self._static_exempt_scene = last_scene
                task_name = str(getattr(task, "task_name", "") or "")
                self.logger.info(
                    "任务 [%s] 在场景 [%s] 声明允许长时间静止：跳过 PICTURE_FROZEN/探针点击"
                    "（无法识别、输入通道与截图失败检测保留）", task_name, last_scene)
            with self._lock:
                self._last_frame = small
                self._static_since = now
            return
        if self._static_exempt_scene is not None:
            self.logger.info(
                "离开允许静止场景 [%s]，恢复 PICTURE_FROZEN 判定（重新累计 60s 静止）",
                self._static_exempt_scene)
            self._static_exempt_scene = None
        if static_seconds >= self.static_threshold():
            if self._probe_and_still_static(small):
                self._raise(
                    FreezeLevel.PICTURE_FROZEN,
                    detail=f"画面静止已超过 {static_seconds:.0f} 秒，探针点击无反应")

    def _task_allows_static_picture(self, task, scene_name: str) -> bool:
        """任务是否声明当前场景可以长时间画面静止（默认不允许）。

        优先调用任务方法 ``allows_static_picture(scene)``；兼容仅声明
        ``static_picture_scenes`` 的轻量对象/测试替身。
        """
        if task is None or not scene_name:
            return False
        checker = getattr(task, "allows_static_picture", None)
        if callable(checker):
            try:
                return bool(checker(scene_name))
            except Exception as e:
                self.logger.debug("任务静止豁免检查失败（按不允许处理）: %s", e)
                return False
        scenes = getattr(task, "static_picture_scenes", ()) or ()
        return scene_name in scenes

    def _try_autoresume(self, now: float, suspend_until: float) -> None:
        """冻结期间：识别到连续已知场景自动解冻；到兜底时间强制解冻。"""
        with self._lock:
            confirm = self._suspend.known_confirm
        if confirm >= SUSPEND_CONFIRM_FRAMES:
            self.resume("recognized")
            return
        if now >= suspend_until:
            self.logger.warning(
                f"冷启动冻结超时（{_level_name(FreezeLevel.UNRECOGNIZED)} 兜底），"
                f"强制解冻并重新计时")
            self.resume("suspend-timeout")

    # ================================================================
    # 内部：检测辅助
    # ================================================================

    def _recognize(self, frame) -> str:
        """识别场景名（失败/异常返回空串）。"""
        try:
            recognizer = getattr(self.operationer, "recognizer", None)
            if recognizer is None:
                return ""
            return _scene_name(recognizer.scene(frame, False))
        except Exception as e:
            self.logger.debug("冻结期识别场景失败: %s", e)
            return ""

    def _capture_frame(self) -> Optional[np.ndarray]:
        """安全截图，失败返回 None"""
        try:
            if self.device is None:
                return None
            img = self.device.screen_cap()
            if img is None:
                return None
            return np.array(img)
        except Exception:
            return None

    def _normalize_frame(self, frame: np.ndarray) -> np.ndarray:
        if frame.ndim == 3:
            frame = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY)
        return cv2.resize(frame, (self._FRAME_W, self._FRAME_H))

    def _frame_diff(self, a: np.ndarray, b: np.ndarray) -> float:
        diff = cv2.absdiff(np.asarray(a), np.asarray(b))
        return float(np.asarray(diff).mean())

    # ---- 供恢复流程使用的公共小工具（不暴露内部状态）----

    def capture_small(self) -> Optional[np.ndarray]:
        """截一张小图（失败返回 None），供恢复流程做"动作后画面是否有响应"判断。"""
        frame = self._capture_frame()
        if frame is None:
            return None
        return self._normalize_frame(frame)

    def changed(self, before, after) -> bool:
        """两帧小图是否"有变化"（超过静止阈值）；任一为空按无变化处理。"""
        if before is None or after is None:
            return False
        return self._frame_diff(after, before) > float(
            WATCHDOG_STATIC_THRESHOLD)

    def _update_static_state(self, small: np.ndarray, now: float) -> float:
        threshold = float(WATCHDOG_STATIC_THRESHOLD)
        with self._lock:
            if self._last_frame is None:
                self._last_frame = small
                self._static_since = now
                return 0.0
            if self._frame_diff(small, self._last_frame) > threshold:
                self._last_frame = small
                self._static_since = now
            return now - self._static_since

    def _probe_and_still_static(self, reference: np.ndarray) -> bool:
        """探针验证：点击设计好的坐标，等待后再次截图，判断画面是否依旧静止。"""
        try:
            for probe_name in ("X_探针1", "X_探针2", "返回"):
                probe_element = self.operationer.scene_graph.get_element("主场景", probe_name)
                if probe_element is not None:
                    x, y = probe_element.coordinate_x, probe_element.coordinate_y
                    self.logger.debug(f"探针点击坐标: ({x},{y})")
                    self.device.click(int(x), int(y))
        except Exception as e:
            # 探针点击失败时不能证明画面已恢复 → 仍按静止处理（交给恢复流程）
            self.logger.error(f"探针点击失败: {e}")
            return True
        time.sleep(self.probe_wait())
        frame = self._capture_frame()
        if frame is None:
            return True
        small = self._normalize_frame(frame)
        threshold = float(WATCHDOG_STATIC_THRESHOLD)
        if self._frame_diff(small, reference) <= threshold:
            return True
        # 探针点击后画面有变化：误报，重置静止计时
        with self._lock:
            self._last_frame = small
            self._static_since = time.monotonic()
        self.logger.debug("探针点击后画面恢复变化，解除卡死预警")
        return False

    # ================================================================
    # 内部：告警触发
    # ================================================================

    def _raise(self, level: FreezeLevel, detail: str):
        """产生事故事件并通知调度器（边沿触发，处理完毕前不重复告警）"""
        with self._lock:
            if self._awaiting_recovery or self._current_task is None:
                return
            self._awaiting_recovery = True
            event = FreezeEvent(
                level=level,
                task_name=self._current_task.task_name,
                scene_name=self._last_scene or "",
                static_seconds=round(time.monotonic() - self._static_since, 1),
                detail=detail,
            )
            self._event_history.append(event)
            if len(self._event_history) > 50:
                self._event_history = self._event_history[-50:]
        self.logger.warning(f"[{_level_name(level)}] {detail}")
        # v0.18：事故发生时立刻落一条系统资源快照（判断是内存/CPU 还是游戏本身）
        try:
            from backend.services.system_monitor import get_system_monitor
            get_system_monitor().sample(f"watchdog:{_level_name(level)}")
        except Exception as e:
            self.logger.debug("卡死告警的资源快照失败: %s", e)
        if self.on_freeze:
            try:
                self.on_freeze(event)
            except Exception as e:
                self.logger.error(f"告警回调执行失败: {e}")


__all__ = [
    "T_UNKNOWN", "T_UNKNOWN_HARD", "STATIC_RECENT", "T_SUSPEND_MAX",
    "SUSPEND_CONFIRM_FRAMES", "UNKNOWN_SCENES", "FreezeLevel", "FreezeEvent",
    "TimeoutWatchdog", "is_known_scene", "is_playable_scene",
    "UNKNOWN_WITH_X_SCENE",
]
