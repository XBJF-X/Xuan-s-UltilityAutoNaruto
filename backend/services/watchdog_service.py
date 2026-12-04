"""超时监视器服务 —— 任务执行过程中的停滞/卡死检测框架

职责划分：
- SchedulerService 初始化并持有本监视器（每个调度器一个实例）；
  任务开始执行时通过 attach_task() 将监视器交给当前正在执行的任务；
- 正在执行的任务（BaseTask）在每轮场景识别后调用 heartbeat() 上报当前场景，
  监视器据此记录任务的执行轨迹（场景变化时间线）；**心跳失败时监视器自行留痕
  （首次 ERROR + traceback）并临时关闭"场景停滞"判定**——心跳是该项判定的唯一
  时间基准，失效后继续判定会导致误判卡死（进而停任务/重启游戏/重启模拟器），
  失败次数在任务结束时由 detach_task() 汇总报告；
- 监视器后台线程周期性截取游戏画面，进行三级检测：
    1. 场景停滞（SCENE_STUCK）：画面仍在变化，但任务长时间停留在同一场景；
    2. 游戏卡死（GAME_FROZEN）：画面长时间静止，探针点击设计坐标后依旧静止；
    3. 模拟器卡死（EMULATOR_FROZEN）：截图持续失败，或重启游戏后画面依旧静止
       （由游戏卡死事件升级）；
- 检测到问题后通过 on_freeze 回调向 SchedulerService 发信号，
  由调度器停止当前任务并执行对应的处理流程（场景自救 / 重启游戏 / 重启模拟器），
  处理完毕后调度器调用 notify_recovery_done() 解除告警挂起状态。

可配置项（Config.get_config，缺省使用默认值）：
    超时检测-启用            bool  默认 True
    超时检测-检测间隔秒      int   默认 5
    超时检测-场景停滞秒数    int   默认 180（同一场景超过该时长判定停滞）
    超时检测-画面静止秒数    int   默认 60（画面静止超过该时长进入探针验证）
    超时检测-静止阈值        float 默认 1.0（缩小灰度图的平均像素差，低于视为静止）
    超时检测-探针坐标        list  默认 None（如 [x, y]，用于卡死验证点击）
    超时检测-探针等待秒      int   默认 3（探针点击后等待画面反应的时间）
    超时检测-截图失败上限    int   默认 3（连续失败次数达到即判定模拟器卡死）
    超时检测-升级窗口秒      int   默认 300（重启游戏后该时长内再次卡死则升级为模拟器卡死）
    超时检测-恢复宽限秒      int   默认 60（处理流程执行完毕后的检测宽限期）
超时检测-任务自恢复宽限秒 int   默认 60（告警后先等任务线程自救的上限；超时才强制停止）
超时检测-等待超时秒      int   默认 1800（任务声明"有意等待"/连点进行中时的停滞阈值）

任务级覆盖（BaseTask 类属性，优先级高于上表全局项；见 BaseTask.scene_stuck_seconds）：
    scene_stuck_seconds      float/None  任务类可覆盖「场景停滞」阈值：
                            >0 = 该任务的停滞秒数；<=0 = 该任务不做场景停滞判定；
                            None（默认）= 沿用全局「超时检测-场景停滞秒数」。
                            仅影响场景停滞，不影响画面静止类判定。
"""
from __future__ import annotations

import logging
import math
import threading
import time
import traceback
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Callable, List, Optional, TYPE_CHECKING

import cv2
import numpy as np

if TYPE_CHECKING:
    from backend.core.legacy.Config import Config
    from backend.core.legacy.Device import Device
    from backend.core.legacy.Operationer import Operationer
    from backend.core.legacy.Task.BaseTask import BaseTask


# 场景停滞判定的默认阈值（秒）：全局配置项「超时检测-场景停滞秒数」的缺省值，
# 也是任务类属性 BaseTask.scene_stuck_seconds 为 None（未覆盖）时的兜底。
DEFAULT_SCENE_STUCK_SECONDS = 180.0

# 告警后"先等任务线程自行恢复"的默认宽限秒数（配置项「超时检测-任务自恢复宽限秒」的缺省值）：
# 任务在下一轮循环里消费恢复请求并执行 BaseTask.recover_from_stuck；
# 超过该宽限仍未确认恢复（任务卡在长阻塞里 / 恢复失败 / 线程已死）才强制停止任务。
DEFAULT_TASK_RECOVERY_GRACE_SECONDS = 60.0

# 任务声明"有意等待"/连点进行中时的场景停滞阈值（配置项「超时检测-等待超时秒」的缺省值）。
# "有进展的等待"（等活动开启、对局连点中）不应按普通停滞阈值（180s）判死；真实卡死仍由
# 画面静止类判定（GAME_FROZEN / EMULATOR_FROZEN）兜住。
DEFAULT_WAIT_TIMEOUT_SECONDS = 1800.0


class FreezeLevel(IntEnum):
    """卡死级别"""
    SCENE_STUCK = 1      # 场景停滞：画面仍在动，但长时间停留在同一场景
    GAME_FROZEN = 2      # 游戏卡死：画面长时间静止，探针点击后依旧静止
    EMULATOR_FROZEN = 3  # 模拟器卡死：截图持续失败 / 重启游戏后画面仍静止


def _level_name(level) -> str:
    """卡死级别的可读名（取值非法时退化为原值，不因日志格式化抛错）。"""
    try:
        return FreezeLevel(level).name
    except (TypeError, ValueError):
        return str(level)


@dataclass
class FreezeEvent:
    """卡死事件：由监视器产生，通过 on_freeze 回调传递给调度器处理"""
    level: FreezeLevel
    task_name: str = ""
    scene_name: str = ""
    static_seconds: float = 0.0
    detail: str = ""
    timestamp: float = field(default_factory=time.time)


class TimeoutWatchdog:
    """
    超时监视器

    生命周期（由 SchedulerService 管理）：
        start() ──► 后台检测线程运行
        attach_task(task) ──► 任务开始执行，重置检测状态并注入任务
        detach_task(task) ──► 任务结束/被停止，停止采集该任务心跳
        stop() ──► 调度器停止，检测线程退出
    """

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

        # ---- 任务侧状态（心跳记录）----
        self._current_task: Optional["BaseTask"] = None
        self._last_scene: Optional[str] = None
        self._scene_since: float = time.monotonic()
        self._last_activity: float = time.monotonic()
        # ---- "有意等待"声明（任务置位；等待期间用「超时检测-等待超时秒」判定）----
        self._waiting: bool = False
        self._waiting_desc: str = ""
        self._waiting_since: float = time.monotonic()

        # ---- 心跳健康状态（任务侧上报）----
        # 心跳失败会让"场景停滞"判定的时间基准失真（可能误判卡死 → 停任务/重启游戏/
        # 重启模拟器），因此失败后临时关闭该判定，并在任务结束时汇总报告（不静默）。
        self._heartbeat_fail_count: int = 0
        self._scene_stuck_enabled: bool = True

        # ---- 画面侧状态（帧差检测）----
        self._last_frame: Optional[np.ndarray] = None
        self._static_since: float = time.monotonic()
        self._capture_fail_count: int = 0

        # ---- 告警状态机 ----
        self._awaiting_recovery = False  # 已发出告警，等待调度器处理完毕
        self._last_game_restart: float = 0.0  # 最近一次"重启游戏"处理完成的时间
        self._grace_until: float = 0.0  # 恢复宽限期截止时间
        # 待任务侧消费的恢复请求（告警时挂上，由任务线程在循环里取走并自救）
        self._recovery_request: Optional[FreezeEvent] = None

        # ---- 事件历史（供排查，仅保留最近 50 条）----
        self._event_history: List[FreezeEvent] = []

        # ---- 一次性告警去重（配置/任务属性每轮检测都会读，避免刷屏）----
        self._warned_keys: set = set()

    # ================================================================
    # 配置读取（每次检测时读取，支持运行时调整）
    # ================================================================

    def _cfg(self, key: str, default):
        try:
            value = self.config.get_config(key, default)
            return default if value is None else value
        except Exception:
            return default

    def _warn_once(self, key: str, message: str):
        """同一 key 只告警一次（`attach_task` 重置）"""
        with self._lock:
            if key in self._warned_keys:
                return
            self._warned_keys.add(key)
        self.logger.warning(message)

    def _global_scene_stuck_seconds(self) -> float:
        """全局「超时检测-场景停滞秒数」（配置值非法时告警一次并回退默认）"""
        raw = self._cfg("超时检测-场景停滞秒数", DEFAULT_SCENE_STUCK_SECONDS)
        try:
            return float(raw)
        except (TypeError, ValueError):
            self._warn_once(
                "global-scene-stuck-invalid",
                f"配置项[超时检测-场景停滞秒数]取值非法（{raw!r}），"
                f"已回退默认 {DEFAULT_SCENE_STUCK_SECONDS:.0f} 秒")
            return DEFAULT_SCENE_STUCK_SECONDS

    def _scene_stuck_seconds(self, default: float) -> float:
        """本任务的「场景停滞」阈值（秒），任务级覆盖优先于全局配置。

        取当前任务的 ``scene_stuck_seconds``（BaseTask 默认为 None = 不覆盖）：
        正数采用；``<= 0`` 返回 0（该任务不做场景停滞判定）；缺省回退 ``default``
        （全局配置值）；非法值（非数字 / NaN）告警一次后同样回退 ``default``。
        """
        task = self._current_task          # 单次引用读取，无需加锁
        if task is None:
            return default
        value = getattr(task, "scene_stuck_seconds", None)
        if value is None:
            return default
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            seconds = float("nan")
        if math.isnan(seconds):
            self._warn_once(
                "task-scene-stuck-invalid",
                f"[{getattr(task, 'task_name', '?')}] scene_stuck_seconds 取值非法"
                f"（{value!r}），已回退 {default:.0f} 秒")
            return default
        if seconds <= 0:
            return 0.0
        return seconds

    def _log_scene_stuck_threshold(self, task: "BaseTask"):
        """任务开始执行时留痕本任务的场景停滞阈值（仅覆盖了全局值才 INFO）"""
        default = self._global_scene_stuck_seconds()
        seconds = self._scene_stuck_seconds(default)
        if seconds <= 0:
            self.logger.info(
                f"[{task.task_name}] 任务设置已关闭场景停滞判定"
                f"（scene_stuck_seconds={getattr(task, 'scene_stuck_seconds', None)!r}；"
                f"游戏卡死/模拟器卡死检测不受影响）")
        elif abs(seconds - default) >= 0.5:
            self.logger.info(
                f"[{task.task_name}] 场景停滞阈值按任务设置设为 {seconds:.0f} 秒"
                f"（全局默认 {default:.0f} 秒）")

    # ================================================================
    # 生命周期
    # ================================================================

    def task_recovery_grace(self) -> float:
        """告警后"先等任务线程自行恢复"的宽限秒数（配置项非法时告警一次并回退默认）。

        取值 <= 0 表示不给任务自救机会（等价于旧行为：立即强制停止 + 兜底脱困）。
        """
        raw = self._cfg("超时检测-任务自恢复宽限秒",
                        DEFAULT_TASK_RECOVERY_GRACE_SECONDS)
        try:
            return float(raw)
        except (TypeError, ValueError):
            self._warn_once(
                "task-recovery-grace-invalid",
                f"配置项[超时检测-任务自恢复宽限秒]取值非法（{raw!r}），"
                f"已回退默认 {DEFAULT_TASK_RECOVERY_GRACE_SECONDS:.0f} 秒")
            return DEFAULT_TASK_RECOVERY_GRACE_SECONDS

    def _wait_timeout_seconds(self) -> float:
        """任务声明等待 / 连点进行中时的场景停滞阈值（配置值非法时告警一次并回退默认）。"""
        raw = self._cfg("超时检测-等待超时秒", DEFAULT_WAIT_TIMEOUT_SECONDS)
        try:
            return float(raw)
        except (TypeError, ValueError):
            self._warn_once(
                "wait-timeout-invalid",
                f"配置项[超时检测-等待超时秒]取值非法（{raw!r}），"
                f"已回退默认 {DEFAULT_WAIT_TIMEOUT_SECONDS:.0f} 秒")
            return DEFAULT_WAIT_TIMEOUT_SECONDS

    def start(self):
        """启动后台检测线程（幂等）"""
        if self._running:
            return
        if not self._cfg("超时检测-启用", True):
            self.logger.info("超时监视器已在配置中禁用")
            return
        self._running = True
        self._thread = threading.Thread(target=self._monitor_loop,
                                        name="TimeoutWatchdog",
                                        daemon=True)
        self._thread.start()
        self.logger.info("超时监视器已启动")

    def stop(self):
        """停止后台检测线程"""
        self._running = False
        with self._lock:
            self._current_task = None
            self._recovery_request = None
            self._end_wait_locked()
        self.logger.info("超时监视器已停止")

    def attach_task(self, task: "BaseTask"):
        """任务开始执行：将监视器交给任务，并重置全部检测状态"""
        with self._lock:
            self._current_task = task
            self._last_scene = None
            now = time.monotonic()
            self._scene_since = now
            self._last_activity = now
            self._static_since = now
            self._last_frame = None
            self._capture_fail_count = 0
            self._awaiting_recovery = False
            # 心跳健康状态随任务重置（上一个任务的失败不应影响本任务）
            self._heartbeat_fail_count = 0
            self._scene_stuck_enabled = True
            # 恢复请求同样随任务重置（旧任务的告警不得被新任务消费）
            self._recovery_request = None
            # 等待声明随任务重置（新任务不得继承上个任务的"我在等"）
            self._waiting = False
            self._waiting_desc = ""
            self._waiting_since = now
            # 一次性告警去重也随任务重置（换任务后允许重新提示一次）
            self._warned_keys.clear()
        task.attach_watchdog(self)
        # 任务级场景停滞阈值留痕（仅覆盖了全局值才 INFO，避免刷屏）
        self._log_scene_stuck_threshold(task)
        self.logger.debug(f"开始监视任务 [{task.task_name}]")

    def detach_task(self, task: "BaseTask"):
        """任务结束/被停止：收回监视器。
        若本任务执行期间出现过心跳上报失败，在这里汇总报告（心跳失败不静默）。
        """
        with self._lock:
            was_current = self._current_task is task
            if was_current:
                self._current_task = None
                # 任务已被收回：残留的恢复请求不应再交给任何线程执行
                self._recovery_request = None
                # 等待声明同理：旧任务的"我在等"不得影响下一个任务
                self._end_wait_locked()
            fail_count = self._heartbeat_fail_count
        task.detach_watchdog()
        if was_current and fail_count:
            self.logger.warning(
                f"任务 [{task.task_name}] 执行期间心跳上报失败 {fail_count} 次，"
                f"已临时关闭场景停滞判定（游戏卡死/模拟器卡死检测不受影响）")
        self.logger.debug(f"停止监视任务 [{task.task_name}]")

    # ================================================================
    # 任务侧接口：心跳上报
    # ================================================================

    def heartbeat(self, scene_name: Optional[str] = None,
                  waiting: bool = False, desc: str = ""):
        """
        任务每轮场景识别后调用，上报当前场景与"是否在有意等待"。
        场景名变化会重置场景停滞计时（并结束等待声明）；任何心跳都会刷新活动时间。

        - ``waiting=True``：任务声明"我在等"（等活动开启 / 连点在跑），此时场景停滞判定
          改用「超时检测-等待超时秒」（默认 1800s），不会因为"停在同一个场景"被误杀；
        - 场景切换时等待声明自动结束（等待目标已达成/已离开该场景）。

        本方法**不向外抛异常**：心跳失败会破坏"场景停滞"判定的时间基准（可能导致误判
        卡死 → 停任务/重启游戏/重启模拟器），因此这里自行捕获并留痕——首次失败记录
        ERROR（含 traceback）并临时关闭场景停滞判定，后续失败只计数，任务结束时由
        detach_task() 汇总报告（避免每轮循环重复刷屏）。
        """
        try:
            with self._lock:
                if self._current_task is None:
                    return
                now = time.monotonic()
                if scene_name and scene_name != self._last_scene:
                    self.logger.debug(f"场景切换: {self._last_scene} -> {scene_name}")
                    self._last_scene = scene_name
                    self._scene_since = now
                    # 场景变了说明等待结束（等待的往往是"本场景不要变"/"等到新场景"）
                    self._end_wait_locked()
                if waiting:
                    if not self._waiting:
                        self._waiting_since = now
                    self._waiting = True
                    if desc:
                        self._waiting_desc = desc
                    elif not self._waiting_desc:
                        self._waiting_desc = scene_name or ""
                self._last_activity = now
        except Exception as e:
            with self._lock:
                self._heartbeat_fail_count += 1
                first_failure = self._heartbeat_fail_count == 1
                self._scene_stuck_enabled = False
            if first_failure:
                self.logger.error(
                    f"心跳上报失败，已临时关闭场景停滞判定（避免误判卡死）: "
                    f"{type(e).__name__}: {e}", exc_info=True)

    def end_wait(self) -> None:
        """结束"有意等待"声明，恢复普通场景停滞判定（任务侧 ``BaseTask.end_wait()`` 调用）。"""
        with self._lock:
            self._end_wait_locked()

    def _end_wait_locked(self) -> None:
        """（需持锁）清除等待声明；若此前在等待，留一条 DEBUG 说明等待时长。"""
        if not self._waiting:
            self._waiting_desc = ""
            return
        waited = time.monotonic() - self._waiting_since
        desc = self._waiting_desc or "未知"
        self._waiting = False
        self._waiting_desc = ""
        self.logger.debug(f"结束等待「{desc}」（等待 {waited:.0f}s），恢复场景停滞判定")

    # ================================================================
    # 任务侧接口：卡死自救（告警先交给任务线程，调度器不抢设备）
    # ================================================================

    def consume_recovery_request(self) -> Optional[FreezeEvent]:
        """任务线程取走当前告警的"恢复请求"（一次性；取走后不再重复返回）。

        为什么要这样分工：调度器线程直接操作设备会与任务线程争用同一个
        Operationer/Device，且旧实现"先置停止标志再救援"会让救援必然
        ``raise Stop``。现在监视器只挂请求，**任务在自己的线程内**执行
        ``BaseTask.recover_from_stuck``，恢复后由任务调用 `notify_recovery_done`。
        """
        with self._lock:
            event = self._recovery_request
            self._recovery_request = None
        return event

    def wait_recovery_done(self, timeout: float) -> bool:
        """等待任务侧确认"告警已处理"（任务自救成功/失败都会通知）。

        Returns:
            True = 已确认（`_awaiting_recovery` 解除，任务继续或自行停止）；
            False = 宽限内未确认（任务卡在长阻塞 / 线程已死）→ 调用方应强制停止。
        """
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._lock:
                if not self._awaiting_recovery:
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)

    # ================================================================
    # 调度器侧接口：恢复通知
    # ================================================================

    def notify_recovery_done(self, level: FreezeLevel):
        """告警处理完毕（任务自救 / 调度器兜底）→ 解除挂起并进入宽限期"""
        now = time.monotonic()
        if level == FreezeLevel.GAME_FROZEN:
            self._last_game_restart = now
        with self._lock:
            self._awaiting_recovery = False
            self._recovery_request = None
            self._last_frame = None
            self._capture_fail_count = 0
            self._static_since = now
            self._scene_since = now
            # 告警处理完毕：等待声明一并清掉（任务已重新开始计时）
            self._end_wait_locked()
            self._grace_until = now + float(self._cfg("超时检测-恢复宽限秒", 60))
        self.logger.info(f"告警 [{_level_name(level)}] 处理完毕，进入恢复宽限期")

    def get_status(self) -> dict:
        """当前监视状态（供 API/调试使用）"""
        now = time.monotonic()
        with self._lock:
            return {
                "running": self._running,
                "current_task": self._current_task.task_name
                if self._current_task else None,
                "last_scene": self._last_scene,
                "scene_seconds": round(now - self._scene_since, 1),
                "static_seconds": round(now - self._static_since, 1),
                "waiting": self._waiting,
                "waiting_desc": self._waiting_desc,
                "waiting_seconds": (round(now - self._waiting_since, 1)
                                    if self._waiting else 0.0),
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
        """后台检测主循环

        健壮性：间隔的**读取与换算也在 try 内**。旧实现把它们放在 try 之外，
        「超时检测-检测间隔秒」填成非数字时 `float(...)` 抛 TypeError 会让监视器线程
        静默死亡——调度器仍以为卡死检测在跑。现在：非法间隔降级为默认 5s；
        致命异常留痕后置 `_running=False` 并通知调度器（on_freeze 回调）。
        """
        while self._running:
            try:
                self._check_once()
                interval = max(1.0, float(self._cfg("超时检测-检测间隔秒", 5)))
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
                self._report_loop_death()
                return
            deadline = time.monotonic() + interval
            while self._running and time.monotonic() < deadline:
                time.sleep(0.2)

    def _report_loop_death(self) -> None:
        """监视线程死亡上报（复用 on_freeze 通道，仅记录、不触发救援动作）。"""
        try:
            task = self._current_task
            name = getattr(task, "task_name", "") if task else ""
            self.logger.error(
                "超时监视器线程异常退出，卡死检测已失效（当前任务=%s）", name or "无")
        except Exception as e:
            self.logger.warning("上报监视器线程退出失败: %s", e)

    def _check_once(self):
        """单轮检测：截图 → 帧差 → 场景停滞/游戏卡死/模拟器卡死判定"""
        now = time.monotonic()
        with self._lock:
            if self._current_task is None or self._awaiting_recovery:
                return
            if now < self._grace_until:
                return

        # ---- 1. 截图（连续失败判定模拟器卡死）----
        frame = self._capture_frame()
        if frame is None:
            self._capture_fail_count += 1
            fail_limit = int(self._cfg("超时检测-截图失败上限", 3))
            self.logger.warning(
                f"截图失败 ({self._capture_fail_count}/{fail_limit})")
            if self._capture_fail_count >= fail_limit:
                self._raise(FreezeLevel.EMULATOR_FROZEN,
                            detail=f"连续 {fail_limit} 次截图失败，模拟器可能已卡死")
            return
        self._capture_fail_count = 0

        # ---- 2. 帧差检测画面是否静止 ----
        small = self._normalize_frame(frame)
        static_seconds = self._update_static_state(small, now)

        # ---- 3. 场景停滞判定（无进展：画面仍在动，但场景长时间未变且任务未声明在等待）----
        # 普通状态：阈值优先级 = 任务类属性 scene_stuck_seconds > 全局配置 > 默认 180 秒；
        # 等待状态（任务声明"有意等待"，或连点进行中＝任务在主动操作、有进展）：
        #   改用「超时检测-等待超时秒」（默认 1800 秒）——"有进展的等待"不应被判停滞；
        #   真实卡死仍由画面静止类判定（GAME_FROZEN / EMULATOR_FROZEN）兜住。
        freeze_seconds = float(self._cfg("超时检测-画面静止秒数", 60))
        with self._lock:
            scene_unchanged = now - self._scene_since
            scene_name = self._last_scene
            scene_stuck_enabled = self._scene_stuck_enabled
            waiting = self._waiting
            waiting_desc = self._waiting_desc
        if waiting:
            threshold = self._wait_timeout_seconds()
            label = f"等待「{waiting_desc or scene_name or '未知'}」"
        else:
            threshold = self._scene_stuck_seconds(
                self._global_scene_stuck_seconds())
            label = f"任务停滞在场景 [{scene_name}]"
        # 心跳失效时该判定的时间基准不可信（会误判卡死），故跳过；
        # 游戏卡死/模拟器卡死（画面静止）判定不受心跳影响，照常执行
        if (scene_stuck_enabled
                and threshold > 0
                and scene_name is not None
                and scene_unchanged >= threshold
                and static_seconds < freeze_seconds):
            self._raise(
                FreezeLevel.SCENE_STUCK,
                detail=f"{label} 已超过 {threshold:.0f} 秒")
            return

        # ---- 4. 游戏卡死判定（画面静止超时 → 探针点击验证）----
        if static_seconds >= freeze_seconds:
            if self._probe_and_still_static(small):
                escalate_window = float(self._cfg("超时检测-升级窗口秒", 300))
                if (self._last_game_restart
                        and now - self._last_game_restart < escalate_window):
                    self._raise(
                        FreezeLevel.EMULATOR_FROZEN,
                        detail=f"重启游戏后 {now - self._last_game_restart:.0f} 秒内画面仍静止，"
                               f"判定模拟器卡死")
                else:
                    self._raise(
                        FreezeLevel.GAME_FROZEN,
                        detail=f"画面静止已超过 {static_seconds:.0f} 秒，探针点击无反应")

    # ================================================================
    # 内部：检测辅助
    # ================================================================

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
        """统一缩放为灰度小图，用于帧差对比"""
        if frame.ndim == 3:
            frame = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY)
        return cv2.resize(frame, (self._FRAME_W, self._FRAME_H))

    def _frame_diff(self, a: np.ndarray, b: np.ndarray) -> float:
        """两帧的平均像素差"""
        diff = cv2.absdiff(np.asarray(a), np.asarray(b))
        return float(np.asarray(diff).mean())

    def _update_static_state(self, small: np.ndarray, now: float) -> float:
        """更新静止状态，返回当前画面已静止的秒数"""
        threshold = float(self._cfg("超时检测-静止阈值", 1.0))
        with self._lock:
            if self._last_frame is None:
                self._last_frame = small
                self._static_since = now
                return 0.0
            if self._frame_diff(small, self._last_frame) > threshold:
                # 画面发生变化，重置静止计时
                self._last_frame = small
                self._static_since = now
            return now - self._static_since

    def _probe_and_still_static(self, reference: np.ndarray) -> bool:
        """
        探针验证：点击设计好的坐标，等待后再次截图，判断画面是否依旧静止。
        未配置探针坐标时直接按静止判定。
        """
        # probe = self._cfg("超时检测-探针坐标", None)
        # if not probe or len(probe) != 2:
        #     self.logger.warning("未配置[超时检测-探针坐标]，跳过探针验证直接判定")
        #     return True
        try:
            for probe_name in ["X_探针1","X_探针2","返回"]:
                probe_element=self.operationer.scene_graph.get_element("主场景",probe_name)
                if probe_element is not None:
                    x,y=probe_element.coordinate_x,probe_element.coordinate_y
                    self.logger.debug(f"探针点击坐标: ({x},{y})")
                    self.device.click(int(x), int(y))
        except Exception as e:
            self.logger.error(f"探针点击失败: {e}")
            return True
        time.sleep(max(1.0, float(self._cfg("超时检测-探针等待秒", 3))))
        frame = self._capture_frame()
        if frame is None:
            return True
        small = self._normalize_frame(frame)
        threshold = float(self._cfg("超时检测-静止阈值", 1.0))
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
        """产生卡死事件并通知调度器（边沿触发，处理完毕前不重复告警）"""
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
            # 挂上"恢复请求"：由任务线程在下一轮循环里取走并自救（调度器只发信号）
            self._recovery_request = event
        self.logger.warning(f"[{FreezeLevel(level).name}] {detail}")
        # v0.18：卡死告警时立刻落一条系统资源快照（便于事后判断是内存/CPU 还是游戏本身）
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
