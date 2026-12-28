"""调度器服务 - 严格遵循原版 Scheduler.py 逻辑，剥离 PySide6，衔接新版前端"""
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Callable, List, TYPE_CHECKING
from zoneinfo import ZoneInfo

import cv2

from backend.core.config_model import Config, ConfigLoadState
from backend.core.scene_graph import SceneGraph
from backend.core.scheduler.state import SchedulerStatus
from backend.core.legacy.Exceptions import STUCK_STOP_REASONS
from backend.core.task_state import TaskStatus, task_status
# 阶段 3.4：旁路日志 handler 走注册表（services 不再反向 import api.ws）
from backend.runtime.log_sinks import get_handlers
# 阶段 4.1：设备/连点引擎运行时协作者
from backend.services.scheduler.device_runtime import DeviceRuntime
# 批次 2：设备就绪状态机（原 _init_device_with_retry 的重试/阶段/快照收口）
from backend.services.scheduler.device_readiness import (  # noqa: F401
    DeviceReadiness,
    DEVICE_READY_MAX_ATTEMPTS,
    DEVICE_READY_TIMEOUT,
)
# 批次 A：启动就绪门禁状态机（显式状态对象，替代 _ensure_game_ready 局部变量）
from backend.services.scheduler.game_ready_gate import (
    GAME_LOGIN_SCENE,
    GameReadyGate,
    GameReadyHooks,
)
# 阶段 4.2：临时预设运行器
from backend.services.scheduler.preset_runner import PresetRunner
# 阶段 4.3：桌面通知（空闲/预设完成）
from backend.services.scheduler.idle_notifier import IdleNotifier
# 阶段 4.4a：激活管理（临时启用登记/恢复、启用切换、手动执行窗口预检）
from backend.services.scheduler.activation_manager import ActivationManager
# 阶段 4.5：扫描循环（后台线程 + 三态推进 + 抢占）
from backend.services.scheduler.scan_loop import ScanLoop
# 阶段 4.6：卡死告警处理（先自救、后强制 + 兜底脱困）
from backend.services.scheduler.freeze_handler import FreezeIncidentHandler
# v0.18：卡死恢复流程（脱困 → 重启游戏 → 启停模拟器 → 通知）
from backend.services.scheduler.recovery import RecoveryController
# 阶段 4.7：任务状态存储（快照读写 + 推送 + 订阅）
from backend.services.scheduler.task_queue import TaskQueue
from backend.services.scheduler.task_finish_action import TaskFinishAction
from backend.services.scheduler.task_state_store import TaskStateStore
# 批次 A3：停止序列（显式步骤，消除 stop() 内重复清理）
from backend.services.scheduler.stop_sequence import StopSequence
# v0.18：任务/框架级错误记录（总览条幅 + 调度过滤）
from backend.services.scheduler.failure_store import TaskFailureStore
# 截图运行守卫（本次运行计数 / 完全重复画面跳过 / 超限提醒）
from backend.services.scheduler.screenshot_guard import ScreenshotGuard
# 每日截图配额（内存索引 + 批量删最早，见 services/screenshot_quota.py）
from backend.services.screenshot_quota import (
    get_shared_quota,
    normalize_daily_limit,
)
# 说明：`STOP_REASON_STUCK` / `STOP_REASON_FROZEN` / `Stop` 的使用点已随卡死处理搬到
# freeze_handler（阶段 4.6），本模块不再需要这些导入


# ===== 配置模式名称映射（用于调度器启动横幅，便于反馈定位） =====
_CONTROL_MODE_NAMES = {0: "MiniTouch", 1: "U2"}
_SCREEN_MODE_NAMES = {0: "DroidCastRaw", 2: "U2", 3: "MuMu", 4: "LD"}

# ===== 账号配置模式“告一段落”判定 =====
# 阈值常量的唯一实现已移至 services/scheduler/constants.py（阶段 4.3：避免
# "协作者 ← 服务"的循环导入）；此处保留同名引用，既有调用点与文档不受影响

# ===== 立即执行的触发来源 =====
# 常量唯一实现已移至 services/scheduler/constants.py（阶段 4.4b：ActivationManager 也要用）；
# 此处保留同名引用，3 个测试脚本 `from backend.services.scheduler_service import SOURCE_*`
# 与既有调用点不受影响（SOURCE_ACTIVATION 本模块不直接用，故 F401 豁免）。
from backend.services.scheduler.constants import (  # noqa: E402,F401
    SOURCE_ACTIVATION,
    SOURCE_MANUAL,
    TASK_FINISH_STOP_REASON,
)

if TYPE_CHECKING:  # 仅用于 `state` property 的返回注解（运行时按需局部导入，避免循环导入）
    from backend.core.scheduler import SchedulerState


# ===== 全局共享 SceneGraph 单例 =====
# 所有配置的调度器复用同一个 SceneGraph（构建后只读，场景/元素识别不写库），
# 避免每个配置在首次访问调度器 API 时各自解码全部 ~845 张元素图（秒级成本）。
_shared_scene_graph: Optional[SceneGraph] = None
_shared_resource_db = None


def get_shared_scene_graph() -> SceneGraph:
    global _shared_scene_graph, _shared_resource_db
    if _shared_scene_graph is None:
        from backend.tools.resource_db import ResourceDBManager
        from backend.runtime import app_paths
        _shared_resource_db = ResourceDBManager(app_paths.database_path().parent)
        _shared_scene_graph = SceneGraph(_shared_resource_db)
    return _shared_scene_graph


def peek_shared_scene_graph() -> Optional[SceneGraph]:
    """取已构建的共享 SceneGraph；未构建时返回 None（**不触发构建**）。

    供"只需在已存在时做失效/清理"的场景使用（如资源管理器改边后失效候选集索引），
    避免为一次轻量操作付出全量解码（~1.3s）的代价。
    """
    return _shared_scene_graph


# 设备就绪常量/状态机见 backend/services/scheduler/device_readiness.py
# （DEVICE_READY_* 由上方 import 保持模块级兼容）。

# StartOutcome 的原因码（前端/日志据此区分"正在启动中"与"真失败"）
START_CODE_STARTED = "started"
START_CODE_ALREADY_RUNNING = "already_running"
START_CODE_VERSION_BLOCKED = "version_blocked"
START_CODE_INIT_FAILED = "init_failed"
START_CODE_DEVICE_NOT_READY = "device_not_ready"
START_CODE_ENV_FAILED = "env_failed"
START_CODE_PRESET_EMPTY = "preset_empty"
#: 火影没到"可操作画面"（登录页/加载页/黑屏），不启动（用户第十二轮：门禁不重启火影）
START_CODE_GAME_NOT_READY = "game_not_ready"
#: 启动就绪门禁等待期间被用户取消（不是失败，UI 不应显示错误条）
START_CODE_CANCELLED = "cancelled"
#: 串口被另一个正在启动/运行的调度器占用（绝对不允许同一串口双开）
START_CODE_SERIAL_CONFLICT = "serial_conflict"
#: 配置未填写串口，无法做互斥校验
START_CODE_SERIAL_MISSING = "serial_missing"

# 启动就绪门禁常量/状态机见 backend/services/scheduler/game_ready_gate.py

@dataclass
class StartOutcome:
    """`start_with_outcome()` 的返回值。

    Attributes:
        ok: 是否真的启动成功
        code: 原因码（START_CODE_*），用于区分同一种"启动失败"提示背后的不同原因
        detail: 面向用户的一句话（API 层直接作为 400/409 的 detail）
    """

    ok: bool
    code: str = START_CODE_STARTED
    detail: str = ""

    @property
    def already_running(self) -> bool:
        return self.code == START_CODE_ALREADY_RUNNING


class SchedulerService:
    """
    无头调度器 — 严格遵循原版 Scheduler.py 的三态（等待→就绪→执行）扫描逻辑，
    剥离 PySide6/TimerThread，改用 threading.Timer 实现定时触发扫描。
    通过回调（on_status_change/on_task_state_change）与前端的 WebSocket 衔接。
    """

    def __init__(self,
                 config: Config,
                 scene_graph: Optional[SceneGraph] = None,
                 on_status_change: Optional[Callable] = None,
                 on_task_state_change: Optional[Callable] = None,
                 on_snapshot: Optional[Callable] = None,
                 on_screenshot_limit: Optional[Callable] = None,
                 on_run_state_change: Optional[Callable] = None,
                 on_task_notice: Optional[Callable] = None):
        self.logger = logging.getLogger(
            f"SchedulerService_{config.config_path.stem}")
        # 全局状态事件：只上报“状态可能变化”，不携带权威 finished 集合。
        self._on_run_state_change = on_run_state_change
        self._runtime_generation = 0
        #: 是否真正启动过：只构造未启动的实例不参与全局结束判定。
        self._ever_started = False
        #: 本轮是否达到“自然结束”条件（预设全结束 / 账号配置 1 小时内无活跃任务）。
        #: 仅它允许触发全局结束后动作；用户手动停止/框架错误停止不算结束事件。
        self._finished_naturally = False
        # 显式绑定 config_id：副本配置（Config_N_副本）靠 logger 名正则会被错判成源配置，
        # 导致副本日志面板空白、源面板混入副本日志（见 backend/log_setup.bind_config_id）
        from backend.log_setup import bind_config_id
        bind_config_id(self.logger, config.config_path.stem)
        self.config = config
        # v0.19：调度器状态唯一源（SchedulerState 状态机）。先建 TaskStateStore，
        # 后续所有 running/lifecycle 读写都经它；不再有独立的 self.running 字段。
        self._task_state_store_instance = TaskStateStore(self)
        # 场景图：可传入或为 None（为 None 时 _lazy_init 使用全局共享单例，
        # 避免每个配置重复解码全部元素图——场景图构建后只读，可安全共享）
        self.scene_graph = scene_graph

        self.on_status_change = on_status_change
        self.on_task_state_change = on_task_state_change
        # 完整状态快照回调（WS scheduler_snapshot 推送，前端据此零轮询）
        self.on_snapshot = on_snapshot
        # 任务主动发出的 UI 横幅通知（如每周胜场无增长提醒），可选。
        self.on_task_notice = on_task_notice

        self.transition_manager = None
        self.operationer = None
        self.device = None
        # 启动边界解析出的串口快照：Manager 启动前 set_start_target 注入，
        # _consume_start_target 消费到 _active_target 后透传 Device→ControlManager→MiniTouch。
        self._start_target = None
        self._active_target = None
        # 超时监视器（_lazy_init 时创建，随调度器 start/stop 启停）
        self.watchdog = None

        # 中间派重构组件：状态快照 / 纯逻辑决策 / 执行层
        from backend.core.scheduler import TaskPlanner, TaskExecutor
        # 内存状态快照自阶段 4.7 起由 TaskStateStore 持有（同名 property，含 setter）
        self.planner = TaskPlanner()
        self.executor = TaskExecutor(logger=self.logger)

        # 有序任务池 + 三态管理
        self.task_queue: TaskQueue = TaskQueue()

        # 扫描防重入标志与后台线程自阶段 4.5 起由 ScanLoop 持有（同名 property）
        self._lock = threading.Lock()

        # 异步启停（v0.18 M4）：HTTP 只受理，真正的工作在后台线程；进度写进
        # SchedulerState 的生命周期字段 → WS snapshot 与 GET /status 都能看到。
        self._life_lock = threading.Lock()
        self._start_thread: Optional[threading.Thread] = None
        self._stop_thread: Optional[threading.Thread] = None
        # 启动线程尚未进入 start_with_outcome 时（running 还是 False）用户点取消：
        # 用事件让启动线程在入口/门禁尽早退出，不能因为 not_running 直接忽略。
        self._start_cancel = threading.Event()

        # 临时预设（配置类型=临时）：只执行一遍、按顺序执行，跑完自动关闭调度器
        self.run_once = (config.config_type == "临时")
        # 阶段 4.2：预设状态（待执行队列/计数）由 PresetRunner 持有，
        # 本类以同名 property 暴露（见下方"临时预设"小节），既有调用点逐字不变
        # 待激活任务列表：任务执行期间通过 _on_task_activate_request 登记，
        # 待当前任务结束后（_execute_done_callback）统一激活并立即执行，
        # 避免在任务执行线程中直接激活对扫描循环时序的依赖（更稳定）。
        self._pending_activate_tasks: List[str] = []
        # 跨任务临时启用登记：{任务名: 激活前是否已启用}。
        # 仅登记"原本未激活、被其他任务临时启用"的任务，执行结束后恢复其原状态。
        self._temp_activated_tasks: dict[str, bool] = {}
        # 截图保存回调（_lazy_init 时注入，供卡死告警截图使用）
        self._save_screenshot = None
        # 截图运行守卫：本次运行计数 / 完全重复画面跳过 / 超限提醒（每次 start() 重置）
        self.screenshot_guard = ScreenshotGuard(
            config.config_path.stem, self.logger,
            alert_callback=on_screenshot_limit)
        # 每日截图上限告警去重（设置值非法时只提示一次，避免每张截图刷屏）
        self._limit_warned = ""
        # 调度器启动时间 / 停止原因（供停止横幅与问题定位）
        self.started_at: Optional[datetime] = None
        self._stop_reason = ""
        # 框架级错误请求停止：由任务/救援线程置位，扫描线程消费后真正 stop()
        # （stop() 会 join 任务线程，在任务线程里直接调会等自己）
        self._framework_stop_reason = ""
        # 任务级“结束后关闭模拟器和调度器”状态（Q2）
        self._task_finish_action: Optional[TaskFinishAction] = None
        self._close_emulator_after_task_finish = False
        # 卡死恢复中的任务级关闭意图：任务配置了“结束后关闭模拟器和调度器”且被
        # 卡死类停止时登记；恢复成功则清除，恢复最终失败、调度器被迫停止时才关闭。
        self._recovery_close_task = ""
        self._recovery_close_pending = False
        # 通过 _activate_another_task(delay=...) 明确排到未来时间的任务：
        # 任务级结束动作只有对这些任务才允许“等待未来执行”，
        # 普通等待任务（窗口跳过/正常排期）不等待。
        self._delayed_activation_tasks: set[str] = set()
        # 停止完成事件：request_stop() 清零，stop() 真正收尾（含设备释放/残留清理）后置位。
        # 运行结束动作等“停止完成”而不是轮询 running（STOPPING 时 running 已为 False）。
        self._stop_done_event = threading.Event()
        self._stop_done_error = ""
        # v0.18：卡死恢复进行中（扫描循环暂停启动新任务，避免和救援动作抢设备）
        self._recovery_in_progress = False

        # 桌面通知（仅 Windows）：预设跑完 / 账号配置模式告一段落时提醒用户
        # 去抖标记 _idle_notified 自阶段 4.3 起由 IdleNotifier 持有（同名 property）
        # 已执行完任务数与预设任务总数：阶段 4.2 起由 PresetRunner 持有（同名 property）

        # 为当前 config 添加专属文件处理器（log/<日期>/<config_id>/Xuan.log）
        username = config.get_config("用户名", "unknown")
        config_id = str(getattr(config, "config_path", "").stem or "unknown")
        from backend.log_setup import get_config_file_handler
        self._config_file_handler = get_config_file_handler(config_id)
        if self._config_file_handler not in self.logger.handlers:
            self.logger.addHandler(self._config_file_handler)
        # v0.18：也把本配置注册为 System.log 写入目标（与 Config 侧注册幂等）
        try:
            from backend.services.system_monitor import get_system_monitor
            get_system_monitor().register_writer(config.config_path.stem, username)
        except Exception as e:
            self.logger.warning("注册 System.log 监控失败（不影响任务）: %s", e)
        # 前端实时日志推送：旁路 handler 由组合根 main.py 注册到 runtime.log_sinks
        # （阶段 3.4：services 不再反向 import api.ws）
        registered_sinks = get_handlers()
        self._ws_handler = registered_sinks[0] if registered_sinks else None
        for sink in registered_sinks:
            if sink not in self.logger.handlers:
                self.logger.addHandler(sink)
        # config 专属日志只写入专属文件（log/<用户>/<日期>/Xuan.log）并推送前端，
        # 不再传播到 root logger，避免大量 config 日志混入 Main.log（Main.log 只留主程序级日志）
        self.logger.propagate = False

        # 阶段 4：协作者（DeviceRuntime/PresetRunner/IdleNotifier）由属性**懒加载**创建，
        # 见下方"协作者访问器"——这样也能兼容用 object.__new__ 构造、绕过本 __init__ 的测试

        self.logger.info("SchedulerService 初始化完成")

    def _pre_start_environment_check(self):
        """
        启动前环境检测：截图路径文件 / 实例 / 分辨率16:9 / 后台保活。
        不通过时返回 (False, messages)，调度器提示并拒绝启动。
        """
        messages = []
        mode = self.config.get_config("截图模式", 2)
        try:
            if mode == 3:  # MuMu
                base = self.config.get_config("MuMu安装路径", "")
                index = self.config.get_config("MuMu实例索引", 0)
                if not base:
                    return False, ["未配置 MuMu安装路径"]
                # 候选路径与实例解析统一由 core/emulator_env.py 提供（阶段 3 单点化）
                from backend.core.emulator_env import (
                    check_mumu_files, find_mumu_manager, probe_mumu_instance,
                )
                dll_ok, manager_ok = check_mumu_files(base)
                manager = find_mumu_manager(base)
                missing = []
                if not dll_ok:
                    missing.append("external_renderer_ipc.dll (MuMu 动态库)")
                if not manager_ok:
                    missing.append("MuMuManager.exe")
                if missing:
                    return False, ["MuMu 截图路径缺少文件: " + ", ".join(missing)]
                messages.append("MuMu 截图路径文件检查通过")
                if manager is not None:
                    info = probe_mumu_instance(manager, index)
                    if info is not None and not info.running:
                        messages.append("提示: MuMu 实例未运行（走后台保活）")
            elif mode == 4:  # LD 雷电
                from backend.core.emulator_env import (
                    LD_CONSOLE_NAME, LD_DLL_NAME, find_ld_console,
                    missing_files, probe_ld_instances,
                )
                base = self.config.get_config("雷电安装路径", "")
                index = self.config.get_config("雷电实例索引", 0)
                if not base:
                    return False, ["未配置 雷电安装路径"]
                missing = missing_files(base, (LD_CONSOLE_NAME, LD_DLL_NAME))
                if missing:
                    return False, ["雷电截图路径缺少文件: " + ", ".join(missing)]
                messages.append("雷电截图路径文件检查通过")
                console = find_ld_console(base)
                if console is not None:
                    instance = probe_ld_instances(console).get(index)
                    if instance is None:
                        return False, ["未在 ldconsole list2 中找到雷电实例索引 %d" % index]
                    resolution = instance.resolution
                    if resolution:
                        rw, rh = resolution
                        messages.append("雷电实例%d 分辨率 %dx%d（%s），状态 %s" % (
                            index, rw, rh,
                            "16:9 符合" if instance.is_16_9 else "非16:9",
                            "运行中" if instance.running else "未运行(后台保活)"))
                        if not instance.is_16_9:
                            return False, ["雷电实例%d 分辨率 %dx%d 不是16:9，请在模拟器设置中调整" % (index, rw, rh)]
                    if not instance.running:
                        messages.append("提示: 实例未运行，请确认已开启后台保活")
            else:
                messages.append("截图模式 %d 无需路径/实例检测" % mode)
        except Exception as e:
            return False, ["环境检测异常: %s" % e]
        return True, messages

    @staticmethod
    def _unique_screenshot_path(filepath: str) -> str:
        """同毫秒内多张截图不得互相覆盖（快机器/CI 上正常截图与错误截图可能紧邻）。

        文件名精度只有毫秒（``%f`` 截断到 3 位）；两次保存落在同一毫秒时后者会覆盖
        前者，导致"错误截图丢失/当日计数偏少"。目标已存在时依次尝试
        ``<stem>_1.png``、``<stem>_2.png``…，极端情况下用 uuid 兜底，
        保证**永不因为命名冲突覆盖已有截图**。
        """
        if not os.path.exists(filepath):
            return filepath
        stem, ext = os.path.splitext(filepath)
        for index in range(1, 1000):
            candidate = f"{stem}_{index}{ext}"
            if not os.path.exists(candidate):
                return candidate
        return f"{stem}_{uuid.uuid4().hex[:8]}{ext}"

    def _build_save_screenshot_callback(self):
        """构造截图保存回调（`_lazy_init` 注入给 Operationer 与卡死处理）。

        抽成方法以便单测直接构造并调用真实实现（回归脚本无需拉起真实设备）。
        """
        def _save_screenshot(task_name: str, reason: str = ""):
            """保存当前设备截图到 log/<日期>/<config_id>/screenshot/<任务名>/ 目录。
            reason 非空表示错误/超时/卡死自动截图，**始终保存**（用户不可关闭）；
            与"保存截图"开关独立。

            保存成功后会：
            - 按 [助手设置] 每日截图上限 清理当天最早的截图（任务自动/错误及用户手动截图
              均计入，见 services/screenshot_quota.py）；
            - 累计"本次运行"张数，超过上限时广播一次提醒（提示关闭日志面板右上角截图开关）；
            - 跳过与上一张**完全相同**的画面（默认截图路径），减少静止画面期间的磁盘写入。
            """
            try:
                if not reason and not self.config.get_config("保存截图", 0):
                    # 普通自动截图受「保存截图」开关控制；错误/超时/卡死截图始终保存。
                    return
                if self.device is None:
                    self.logger.warning("设备不存在")
                    return
                img = self.device.screen_cap()
                if img is None:
                    self.logger.warning("截图为空")
                    return
                import numpy as np
                arr = np.array(img)
                # M5：与上一张逐像素完全相同的画面跳过写盘（错误/超时/卡死截图永不跳过）
                if self.screenshot_guard.should_skip(task_name, arr, reason=reason):
                    return
                from backend.runtime.log_paths import (
                    screenshot_root as _shot_root, task_screenshot_dir,
                )
                config_id = str(self.config.config_path.stem)
                ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
                save_dir = str(task_screenshot_dir(config_id, task_name or "unknown"))
                screenshot_root = str(_shot_root(config_id))
                filepath = os.path.join(
                    save_dir, f"{ts}{('_' + reason) if reason else ''}.png")
                filepath = self._unique_screenshot_path(filepath)
                cv2.imencode('.png', arr)[1].tofile(filepath)
                self.logger.info(
                    f"保存截图到{filepath}" + (f"（原因: {reason}）" if reason else ""))
                # 每日配额 + 本次运行计数/超限提醒（任何异常都不得影响截图主流程）
                try:
                    self._enforce_screenshot_quota(screenshot_root, filepath)
                except Exception as _e:
                    self.logger.warning(
                        f"截图配额处理失败（截图已保存）: {type(_e).__name__}: {_e}")
            except Exception as e:
                # 截图保存失败不影响任务主流程，但必须留痕（原实现静默吞掉异常）
                self.logger.warning(f"截图保存失败: {type(e).__name__}: {e}")

        return _save_screenshot

    def _lazy_init(self):
        """延迟导入重型依赖（与原版 Scheduler.start 中的初始化一致）"""
        from backend.runtime.memory_probe import memory_probe
        memory_probe.mark("scheduler:lazy_init:begin", logger_=self.logger)
        self._cleanup_stale_before_init()
        # 未显式注入 SceneGraph 时使用全局共享单例（避免每个配置重复解码元素图）
        if self.scene_graph is None:
            self.scene_graph = get_shared_scene_graph()
        memory_probe.mark("scheduler:scene_graph", logger_=self.logger)
        from backend.core.legacy.Device import Device
        from backend.core.legacy.Operationer import Operationer
        from backend.core.legacy.Scene.TransitionManager import TransitionManager
        from backend.core.legacy.Task import TASK_TYPE_MAP
        from backend.core.legacy.Task.BaseTask import BaseTask, TaskType

        _save_screenshot = self._build_save_screenshot_callback()

        self._save_screenshot = _save_screenshot

        self.transition_manager = TransitionManager(self.config, self.logger)
        memory_probe.mark("scheduler:transition_manager", logger_=self.logger)
        self.device = None
        try:
            from backend.core.serial_authority import get_serial_authority

            target = self.start_target
            self.device = Device(
                self.config, parent_logger=self.logger,
                target=target, authority=get_serial_authority())
        finally:
            memory_probe.mark(
                "scheduler:device", logger_=self.logger,
                ready=bool(getattr(self.device, "device_ready", False)),
                init_error=str(getattr(self.device, "init_error", "") or "")[:120])
        # 卡片墙的实时缩略图：把识别帧顺手喂给共享缓存（只有 UI 在看时才编码，
        # 见 backend/services/frame_cache.py）。挂不上不影响任何识别逻辑。
        try:
            from backend.services.frame_cache import frame_cache

            config_id = str(getattr(self.config, "config_id", "") or "")
            if config_id:
                self.device.frame_sink = (
                    lambda frame, cid=config_id: frame_cache.publish(cid, frame))
        except Exception as e:
            self.logger.warning("挂载缩略图帧回调失败（卡片墙将按需截图）: %s", e)
        self.operationer = None
        try:
            self.operationer = Operationer(
                "",
                self.config,
                self.device,
                self.scene_graph,
                _save_screenshot,
                parent_logger=self.logger,
            )
        finally:
            memory_probe.mark("scheduler:operationer", logger_=self.logger,
                              created=bool(self.operationer is not None))
        # 创建超时监视器：调度器持有，任务执行时通过 attach_task 交给任务
        from backend.services.watchdog_service import TimeoutWatchdog
        self.watchdog = TimeoutWatchdog(
            self.config,
            self.device,
            self.operationer,
            self.logger,
            on_freeze=self._on_watchdog_freeze,
        )
        memory_probe.mark("scheduler:lazy_init:done", logger_=self.logger)
        self.executor.set_watchdog(self.watchdog)
        return TASK_TYPE_MAP, BaseTask, TaskType

    def _cleanup_stale_before_init(self) -> None:
        """M-09：下一次 _lazy_init 前确保上次残留资源已释放（幂等）。"""
        names = [name for name in (
            "device", "operationer", "watchdog", "transition_manager")
            if getattr(self, name, None) is not None]
        if not names:
            return
        self.logger.warning("启动前发现上次残留资源，先执行幂等释放：%s",
                            "、".join(names))
        try:
            self._release_device()
        except Exception as e:
            self.logger.error("启动前释放残留设备失败: %s", e, exc_info=True)
        op = getattr(self, "operationer", None)
        if op is not None:
            try:
                op.stop()
            except Exception as e:
                self.logger.error("启动前停止残留操作器失败: %s", e, exc_info=True)
        self.operationer = None
        self.transition_manager = None
        try:
            self.executor.set_watchdog(None)
        except Exception:
            pass
        try:
            if getattr(self, "watchdog", None) is not None:
                self.watchdog.stop()
        except Exception:
            pass
        self.watchdog = None
        readiness = self.__dict__.get("_device_readiness_instance")
        if readiness is not None:
            readiness.reset()

    # ================================================================
    # 每日截图配额与运行计数（R6：尽量少读写，且不影响截图主流程）
    # ================================================================

    def _quota_for(self, screenshot_root: str):
        """取某个 screenshot 根目录的共享配额实例（与手动截图 API 共用同一索引）。

        跨天目录变化会创建新根实例；旧根按共享缓存上限淘汰。
        """
        return get_shared_quota(screenshot_root, self.logger)

    def _daily_screenshot_limit(self) -> int:
        """读取每日截图上限：非数字/越界值会被夹取或回退默认值（只提示一次，避免刷屏）"""
        raw = None
        try:
            from backend.core.settings_store import SettingsService
            raw = SettingsService().get("助手设置", "每日截图上限")
        except Exception as e:
            if self._limit_warned != "error":
                self._limit_warned = "error"
                self.logger.warning(f"读取[助手设置] 每日截图上限 失败，按默认值处理: {e}")
            from backend.services.screenshot_quota import DEFAULT_DAILY_LIMIT
            return DEFAULT_DAILY_LIMIT
        limit = normalize_daily_limit(raw)
        if not self._limit_warned:
            if raw is None or str(raw).strip() == "":
                self._limit_warned = "missing"
                self.logger.warning(
                    "未读到[助手设置] 每日截图上限，按默认值 %d 张处理", limit)
            else:
                try:
                    raw_num = int(float(str(raw).strip()))
                except (TypeError, ValueError):
                    raw_num = None
                if raw_num is None:
                    self._limit_warned = "invalid"
                    self.logger.warning(
                        "每日截图上限设置值非法（%r），按默认值 %d 处理", raw, limit)
                elif raw_num < limit:
                    self._limit_warned = "clamped"
                    self.logger.warning(
                        "每日截图上限最小为 %d，已按 %d 生效（设置值 %d）", limit, limit, raw_num)
        return limit

    def _enforce_screenshot_quota(self, screenshot_root: str, filepath: str) -> dict:
        """截图落盘后的配额清理与"本次运行"计数/提醒。

        返回 ``{deleted, total, run_count, limit, alerted}``（供单测断言）。
        """
        quota = self._quota_for(screenshot_root)
        limit = self._daily_screenshot_limit()
        result = quota.prune(filepath, limit)
        if result.skipped:
            # 不在本配额根管辖范围（目录外文件）：不计数、不提醒
            return {"deleted": 0, "total": result.total, "run_count": self.screenshot_guard.run_count,
                    "limit": limit, "alerted": False}
        stats = self.screenshot_guard.note_saved()
        alerted = self.screenshot_guard.maybe_alert(
            run_count=stats["run_count"], limit=stats["limit"], today_count=result.total)
        return {"deleted": result.deleted, "total": result.total,
                "run_count": stats["run_count"], "limit": stats["limit"],
                "alerted": alerted}

    def _log_start_banner(self) -> None:
        """记录调度器启动横幅（启动时间 / 控制模式 / 截图模式 / 串口 / 版本等基本信息），
        写入 config 专属日志 log/<日期>/<config_id>/Xuan.log，便于反馈时定位筛选。"""
        from backend.runtime_info import get_client_version, get_runtime_commit
        cfg = self.config

        def _to_int(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return -1

        control_mode = _to_int(cfg.get_config("控制模式", 0))
        screen_mode = _to_int(cfg.get_config("截图模式", 0))
        target = self.start_target
        serial_text = ""
        if target is not None:
            serial_text = str(getattr(target, "actual_serial", "") or "")
        if not serial_text:
            try:
                from backend.core.emulator_env import detect_emulator_kind
                if detect_emulator_kind(cfg) not in ("ld", "mumu"):
                    serial_text = str(cfg.get_config("串口", "") or "")
            except Exception:
                serial_text = str(cfg.get_config("串口", "") or "")
        width = 56
        lines = [
            "=" * width,
            "调度器启动",
            f"启动时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"配置: {self.config.config_path.stem}",
            f"用户名: {cfg.get_config('用户名', '')}",
            f"配置类型: {cfg.get_config('配置类型', '')}",
            f"控制模式: {_CONTROL_MODE_NAMES.get(control_mode, '未知')} ({control_mode})",
            f"截图模式: {_SCREEN_MODE_NAMES.get(screen_mode, '未知')} ({screen_mode})",
            f"串口: {serial_text}",
            f"模拟器分辨率: {cfg.get_config('模拟器分辨率', '')}",
            f"调试模式: {cfg.get_config('调试模式', 0)}",
            f"执行模式: {'预设模式' if self.run_once else '持久模式'}",
            f"客户端版本: {get_client_version()}",
            f"Commit: {get_runtime_commit()}",
            "=" * width,
        ]
        self.logger.info("\n".join(lines))

    # ================================================================
    # 残留触点（粘滞多点触摸）自检 / 自愈
    # ================================================================

    def _join_task_threads(self, tasks, timeout: float = 5.0) -> list[str]:
        """等待任务执行线程退出（共享超时预算），返回未退出者任务名。

        `stop()` 过去完全不等任务线程：设备/控制实例被 release 并置 None 后，任务线程
        仍可能继续访问它们（脱困动作同理）。这里只保证"尽力等待 + 留痕"，不阻塞退出。
        """
        current = threading.current_thread()
        deadline = time.time() + max(0.0, timeout)
        pending: list[tuple[str, threading.Thread]] = []
        for task in tasks:
            thread = getattr(task, "_execution_thread", None)
            if isinstance(thread, threading.Thread) and thread.is_alive() \
                    and thread is not current:
                pending.append((getattr(task, "task_name", "?"), thread))
        still_alive: list[str] = []
        for name, thread in pending:
            remaining = deadline - time.time()
            if remaining <= 0:
                still_alive.append(name)
                continue
            thread.join(timeout=remaining)
            if thread.is_alive():
                still_alive.append(name)
        if still_alive:
            self.logger.warning(
                "以下任务线程在 %.1fs 内未退出（将随进程结束）: %s",
                timeout, still_alive)
        return still_alive

    # ================================================================
    # 协作者访问器（阶段 4）
    # 懒加载：既避免 __init__ 里堆积装配代码，也兼容测试用
    # `object.__new__(SchedulerService)` 绕过 __init__ 后直接调用被搬走的方法
    # ================================================================

    def _collaborator(self, attr: str, factory):
        instance = self.__dict__.get(attr)
        if instance is None:
            instance = factory(self)
            self.__dict__[attr] = instance
        return instance

    @property
    def device_runtime(self) -> DeviceRuntime:
        """设备/连点引擎运行时（阶段 4.1）"""
        return self._collaborator("_device_runtime_instance", DeviceRuntime)

    @property
    def device_readiness(self) -> DeviceReadiness:
        """设备就绪状态机（批次 2）：阶段/重试/快照的唯一 owner。"""
        return self._collaborator("_device_readiness_instance", DeviceReadiness)

    @property
    def stop_sequence(self) -> StopSequence:
        """停止序列（批次 A3：固定步骤 + 单一收尾）"""
        return self._collaborator("_stop_sequence_instance", StopSequence)

    @property
    def game_ready_gate(self) -> GameReadyGate:
        """启动就绪门禁（批次 A：独立状态机）"""
        # 注意：不能直接传 self._build_game_ready_gate（已绑定 self）；
        # _collaborator 会再调用 factory(self)，导致 "takes 1 positional argument
        # but 2 were given" 的启动崩溃（2026-12-12 现场）。
        return self._collaborator("_game_ready_gate_instance",
                                  lambda _service: self._build_game_ready_gate())

    @property
    def preset_runner(self) -> PresetRunner:
        """临时预设运行器（阶段 4.2）"""
        return self._collaborator("_preset_runner_instance", PresetRunner)

    @property
    def idle_notifier(self) -> IdleNotifier:
        """桌面通知（阶段 4.3）"""
        return self._collaborator("_idle_notifier_instance", IdleNotifier)

    @property
    def activation_manager(self) -> ActivationManager:
        """激活管理：临时启用登记/恢复、启用切换、手动执行窗口预检（阶段 4.4a）"""
        return self._collaborator("_activation_manager_instance", ActivationManager)

    @property
    def task_state_store(self) -> TaskStateStore:
        """任务状态存储：快照读写 + 推送 + 订阅（阶段 4.7）"""
        return self._collaborator("_task_state_store_instance", TaskStateStore)

    @property
    def task_failure_store(self) -> TaskFailureStore:
        """任务/框架级错误记录（本轮活跃关闭 + 持久化历史条幅，写回 Config）。"""
        return self._collaborator("_task_failure_store_instance", TaskFailureStore)

    @property
    def running(self) -> bool:
        """是否在运行（派生自唯一状态机；外部只读）。

        兼容旧测试/调用：setter 仍可用，但内部会走 SchedulerState 状态机，
        不允许再出现"只改 running、不改生命周期"的双源写法。
        """
        store = self.__dict__.get("_task_state_store_instance")
        if store is None:
            return bool(self.__dict__.get("_running_compat", False))
        return bool(store.state.get_status().get("running"))

    @running.setter
    def running(self, value: bool) -> None:
        store = self.__dict__.get("_task_state_store_instance")
        if store is None:
            # object.__new__ 构造的测试桩：保留兼容值，等真实 state 挂上后再迁移
            self.__dict__["_running_compat"] = bool(value)
            return
        if value:
            store.state.start_succeeded()
        else:
            store.state.mark_not_running()

    @property
    def state(self) -> "SchedulerState":
        """内存状态快照（阶段 4.7 起由 TaskStateStore 持有；既有读写不变）"""
        return self.task_state_store.state

    @state.setter
    def state(self, value) -> None:
        # 既有测试会整体替换（verify_task_schedules / verify_touch_residue_fix）
        self.task_state_store.state = value

    # ================================================================
    # 全局运行时快照 / 事件（SchedulerManager / Coordinator 使用）
    # ================================================================

    def runtime_generation(self) -> int:
        return int(getattr(self, "_runtime_generation", 0))

    def local_finish_action(self) -> str:
        """当前配置的“结束后执行”：none / close_scheduler / close_emulator。"""
        try:
            raw = str(self.config.get_config("结束后执行", "none") or "").strip().lower()
        except Exception:
            return "none"
        return raw if raw in ("none", "close_scheduler", "close_emulator") else "none"

    def is_quiescent(self) -> bool:
        """当前配置是否无活跃任务（用于全局动作判定，不缓存）。"""
        try:
            status = self.state.status
        except Exception:
            status = None
        if status is not None:
            name = getattr(status, "value", str(status))
            if name in ("starting", "stopping"):
                return False
            if name == "idle":
                return True
            if name == "error":
                return True
            if name != "running":
                return not bool(getattr(self, "running", False))
        if not bool(getattr(self, "running", False)):
            return True
        try:
            if self._pending_activate_tasks:
                return False
            if self.task_queue.get_tasks_by_status(0):
                return False
            if self.task_queue.get_tasks_by_status(1):
                return False
        except Exception:
            return False
        return True

    def runtime_snapshot(self) -> dict:
        """不可变运行时快照的 dict 形式（Manager 负责转 dataclass）。"""
        status = "created"
        error = ""
        try:
            raw = self.state.status
            status = str(getattr(raw, "value", raw) or "created")
            status = {"idle": "stopped"}.get(status, status)
            error = str(getattr(self.state, "get_status", lambda: {})().get("error", "") or "")
        except Exception as e:
            status = "error"
            error = str(e)
        active = 0
        pending = False
        try:
            active = (len(self.task_queue.get_tasks_by_status(0))
                      + len(self.task_queue.get_tasks_by_status(1)))
            pending = bool(self._pending_activate_tasks)
        except Exception:
            pass
        return {
            "config_id": self.config.config_path.stem,
            "status": status,
            "quiescent": self.is_quiescent(),
            "active_tasks": active,
            "pending_activation": pending,
            "local_finish_action": self.local_finish_action(),
            "finished_naturally": bool(getattr(self, "_finished_naturally", False)),
            "generation": self.runtime_generation(),
            "participating": bool(
                getattr(self, "_ever_started", False)
                or status in ("starting", "running", "stopping")),
            "error": error,
        }

    def notify_run_state(self, kind: str) -> None:
        """上报状态变化（事件只触发协调器重算，不携带 finished 集合）。"""
        self._runtime_generation = self.runtime_generation() + 1
        callback = getattr(self, "_on_run_state_change", None)
        if not callable(callback):
            return
        try:
            callback(self.runtime_snapshot(), kind)
        except Exception as e:
            self.logger.debug("上报运行状态失败（忽略）: %s", e)

    @property
    def freeze_handler(self) -> FreezeIncidentHandler:
        """卡死告警处理（阶段 4.6）"""
        return self._collaborator("_freeze_handler_instance", FreezeIncidentHandler)

    @property
    def recovery_controller(self) -> RecoveryController:
        """卡死恢复流程（v0.18：L1 脱困 → L2 重启游戏 → L3 启停模拟器 → L4 通知）"""
        return self._collaborator("_recovery_controller_instance", RecoveryController)

    @property
    def scan_loop(self) -> ScanLoop:
        """扫描循环：后台线程 + 三态推进 + 抢占（阶段 4.5）"""
        return self._collaborator("_scan_loop_instance", ScanLoop)

    @property
    def _scanning(self) -> bool:
        """扫描防重入标志（阶段 4.5 起由 ScanLoop 持有）"""
        return self.scan_loop.scanning

    @_scanning.setter
    def _scanning(self, value: bool) -> None:
        self.scan_loop.scanning = value

    @property
    def _scan_thread(self):
        """后台扫描线程（阶段 4.5 起由 ScanLoop 持有）"""
        return self.scan_loop.thread

    @_scan_thread.setter
    def _scan_thread(self, value) -> None:
        self.scan_loop.thread = value

    @property
    def _temp_activated_tasks(self) -> dict:
        """跨任务临时启用登记（阶段 4.4a 起由 ActivationManager 持有）"""
        return self.activation_manager.temp_activated_tasks

    @_temp_activated_tasks.setter
    def _temp_activated_tasks(self, value: dict) -> None:
        # 既有测试会直接整体替换（object.__new__ 构造的服务），故提供 setter
        self.activation_manager.temp_activated_tasks = dict(value)

    @property
    def _pending_activate_tasks(self) -> List[str]:
        """待激活任务登记（阶段 4.4b 起由 ActivationManager 持有）"""
        return self.activation_manager.pending_activate_tasks

    @_pending_activate_tasks.setter
    def _pending_activate_tasks(self, value: List[str]) -> None:
        self.activation_manager.pending_activate_tasks = list(value)

    # ================================================================
    # 设备运行时（实现见 services/scheduler/device_runtime.py，阶段 4.1 抽出）
    # 保留同名转发：API 与 14 个测试脚本的调用点无需改动
    # ================================================================

    def _shutdown_clicker_engine(self):
        """关闭本设备的长驻连点引擎（调度器停止路径专用）"""
        return self.device_runtime.shutdown_clicker_engine()

    def _device_serial(self) -> str:
        """当前配置的串口（供残留触点自检/清理使用，取不到时返回空串）。"""
        return self.device_runtime.device_serial()

    def configured_serial(self) -> str:
        """配置里填写的串口（启动前可用；不依赖 Device 已初始化）。"""
        try:
            return self.device_runtime.device_serial()
        except Exception as e:
            self.logger.debug("读取配置串口失败（按空串处理）: %s", e)
            return ""

    def active_serial(self) -> str:
        """当前实际控制通道串口；设备未初始化时回退到配置串口。"""
        configured = self.configured_serial()
        try:
            from backend.core.control_health import resolve_control_serial
            return resolve_control_serial(getattr(self, "device", None)) or configured
        except Exception as e:
            self.logger.debug("读取实际控制串口失败（回退配置串口）: %s", e)
            return configured

    def _ensure_no_stale_contacts(self, reason: str) -> bool:
        """设备端残留触点自检 + 裸 evdev 兜底清理（v0.17.46）"""
        return self.device_runtime.ensure_no_stale_contacts(reason)

    def _wait_clicker_stopped(self, task, timeout: float = 3.0) -> bool:
        """等待任务内的连点线程真正退出"""
        return self.device_runtime.wait_clicker_stopped(task, timeout)

    # ================================================================
    # 公开接口
    # ================================================================

    def _lifecycle_status(self) -> SchedulerStatus:
        """取当前状态机的状态；兼容 object.__new__ 构造的测试桩（只有 running 属性）。"""
        store = self.__dict__.get("_task_state_store_instance")
        if store is not None:
            return store.state.status
        return SchedulerStatus.RUNNING if self.running else SchedulerStatus.IDLE

    def _mark_start_failed(self) -> None:
        """启动失败/取消时把**两个状态源**同时收敛。

        2026-12-10 现场：就绪门禁失败只置了 ``self.running=False``，没有清
        ``TaskStateStore`` 的 running 快照；前端读到 running=True + 无当前任务，
        于是显示“空闲”，暂停后又被旧快照拉回“空闲”。这里统一收敛。
        """
        try:
            # 兼容旧快照契约（running=False）；ERROR 状态由 _finish_lifecycle 保留，
            # 不会被 mark_not_running() 静默清掉。
            self.state.mark_not_running()
            self.task_state_store.reset_tasks()
        except Exception as e:
            self.logger.debug("收敛启动失败状态失败（继续走生命周期收尾）: %s", e)
        # 门禁失败前已经登记了 OCR 活跃；失败后必须释放，否则 OCR 永不回收。
        try:
            self._note_ocr_running(False)
        except Exception as e:
            self.logger.debug("释放启动失败的 OCR 登记失败（继续收尾）: %s", e)
        self.notify_run_state("error")

    def start(self) -> bool:
        """启动调度器（兼容旧调用：只关心成功/失败）。

        需要区分"正在启动中 / 版本被拦 / 设备未就绪 / 环境检测未通过"时用
        :meth:`start_with_outcome`（API 层据此返回 409 或带原因的 400）。
        """
        outcome = self.start_with_outcome()
        if not outcome.ok and not outcome.already_running:
            self._mark_start_failed()
            if outcome.code == START_CODE_CANCELLED:
                self._finish_lifecycle("start")
            else:
                self._finish_lifecycle("start", error=outcome.detail or outcome.code)
        return outcome.ok

    # ---------------------------------------------------------------- 异步启停
    def _set_phase(self, kind: str, phase: str, message: str = "",
                   error: str = "") -> None:
        """写入启动/停止阶段并推一次快照（前端"实时回报"的来源）。

        **必须在锁外调用 ``_push_snapshot()``**：这里不由调用方持锁，避免死锁。
        """
        previous = ""
        try:
            previous = str(self.state.get_status().get(f"{kind}_message") or "")
        except Exception:
            pass
        try:
            if kind == "start":
                self.state.update_start_phase(phase, message, error)
            elif kind == "stop":
                self.state.update_stop_phase(phase, message, error)
        except Exception:      # 状态写入失败不能影响启停主流程
            self.logger.debug("写入生命周期状态失败: %s", phase, exc_info=True)
        # 同一阶段文案只记一次：GameReadyGate 每次轮询都会 set_phase 同一句，
        # 不能把“等待可操作画面”按 1.5s 一次刷进配置日志。
        if message and message != previous:
            self.logger.info(message)
        try:
            self._push_snapshot()
        except Exception:
            self.logger.debug("推送生命周期快照失败: %s", phase, exc_info=True)

    def _finish_lifecycle(self, kind: str, error: str = "") -> None:
        """收尾：启动/停止成功或失败统一交给生命周期状态机。"""
        if kind == "start":
            if error:
                self.state.finish_start("start:failed", error=error)
            else:
                self.state.finish_start("start:done")
        elif kind == "stop":
            if error:
                self.state.finish_stop("stop:failed", error=error)
            else:
                self.state.finish_stop("stop:done")
        try:
            self._push_snapshot()
        except Exception:
            self.logger.debug("推送生命周期快照失败", exc_info=True)

    def start_async(self) -> StartOutcome:
        """受理启动请求（异步）：立即返回，真正的工作在后台线程里跑。

        - 已在运行 / 正在停止 → ``already_running``（API 返回 409，前端按 info 处理）；
        - 受理成功 → ``StartOutcome(ok=True)``，进度见 ``get_status()['start_phase']``。
        """
        with self._life_lock:
            if self._stop_thread is not None and self._stop_thread.is_alive():
                return StartOutcome(
                    ok=False, code=START_CODE_ALREADY_RUNNING,
                    detail="调度器正在停止中，请稍候再启动")
            if self._start_thread is not None and self._start_thread.is_alive():
                return StartOutcome(
                    ok=False, code=START_CODE_ALREADY_RUNNING,
                    detail="调度器正在启动或已在运行中，请稍候（无需重复点击）")
            if self.running:
                return StartOutcome(
                    ok=False, code=START_CODE_ALREADY_RUNNING,
                    detail="调度器已在运行中，无需重复启动")
            # 注意：**不要**在这里提前置 running=True。`start_with_outcome()` 的入口
            # 就是 `if self.running: return already_running`（它自己负责置位），预先置位
            # 会让后台线程立刻判定"已在运行中"→ 每次启动都假失败（用户反馈的第 3 条：
            # 模拟器已启动时点一键启动，直接报"调度器正在启动或已在运行中"）。
            # 防重复靠 `_start_thread` 存活判断，不靠 running。
            cancel_event = getattr(self, "_start_cancel", None)
            if cancel_event is not None:
                cancel_event.clear()
            self._set_phase("start", "start:prepare", "正在准备启动…")
            self._start_thread = threading.Thread(
                target=self._run_start, name=f"start-{id(self)}", daemon=True)
            self._start_thread.start()
        return StartOutcome(ok=True, code="accepted", detail="已开始启动")

    def _run_start(self) -> None:
        """后台线程：跑同步启动流程，异常也必须收敛成 start_error。"""
        try:
            outcome = self.start_with_outcome()
            if outcome.ok:
                self._finish_lifecycle("start")
            elif outcome.code == START_CODE_ALREADY_RUNNING:
                # 竞争落败（另一个入口已启动成功）：不算失败，保持 running 不动
                self._finish_lifecycle("start")
            elif outcome.code == START_CODE_CANCELLED:
                # 启动中取消：按正常 start:done 收尾，不写错误条/不弹失败提示
                self.state.cancel_start()
                self._mark_start_failed()
                self._finish_lifecycle("start")
            else:
                # 兜底：任何失败分支都不能让 running 保持 True（否则前端永远"启动中"）
                self._mark_start_failed()
                self._finish_lifecycle("start", error=outcome.detail or outcome.code)
        except Exception as e:                       # 线程内异常不能静默
            self.logger.error("后台启动线程异常: %s", e, exc_info=True)
            self._mark_start_failed()
            self._finish_lifecycle("start", error=f"{type(e).__name__}: {e}")
        finally:
            with self._life_lock:
                self._start_thread = None

    def stop_async(self, reason: str = "") -> StartOutcome:
        """受理停止请求（异步）：``running`` 立刻置 False，释放工作在后台继续。"""
        with self._life_lock:
            if self._stop_thread is not None and self._stop_thread.is_alive():
                return StartOutcome(ok=True, code="already_stopping",
                                    detail="正在停止中")
            start_thread = self._start_thread
            if not self.running:
                if start_thread is not None and start_thread.is_alive():
                    # 启动线程还在初始化（running 尚未置 True）：置取消标记，
                    # 让 start_with_outcome 入口/门禁尽早退出，然后走停止收尾。
                    cancel_event = getattr(self, "_start_cancel", None)
                    if cancel_event is not None:
                        cancel_event.set()
                    self._set_phase("stop", "stop:begin", "正在取消启动…")
                    self._stop_thread = threading.Thread(
                        target=self._run_stop, args=(reason or "用户取消启动",),
                        name=f"stop-{id(self)}", daemon=True)
                    self._stop_thread.start()
                    return StartOutcome(ok=True, code="accepted",
                                        detail="已请求取消启动")
                # M-09：ERROR/残留资源必须走幂等清理，不能把“running=False”
                # 当作已清理完成。
                try:
                    status = self._lifecycle_status()
                except Exception:
                    status = None
                has_resources = any(
                    getattr(self, name, None) is not None
                    for name in ("device", "operationer", "watchdog",
                                 "transition_manager"))
                if status is SchedulerStatus.ERROR or has_resources:
                    self._set_phase("stop", "stop:begin",
                                    "正在清理异常退出后的资源…")
                    self._stop_thread = threading.Thread(
                        target=self._run_stop,
                        args=(reason or "清理异常退出资源",),
                        name=f"stop-{id(self)}", daemon=True)
                    self._stop_thread.start()
                    return StartOutcome(ok=True, code="accepted",
                                        detail="已开始清理异常退出资源")
                return StartOutcome(ok=False, code="not_running",
                                    detail="调度器未在运行")
            self._set_phase("stop", "stop:begin", "正在停止调度器…")
            self._stop_thread = threading.Thread(
                target=self._run_stop, args=(reason,),
                name=f"stop-{id(self)}", daemon=True)
            self._stop_thread.start()
            # 看门狗：停止流程里有 adb/连点/设备释放等不可控阻塞，
            # 万一卡住不能让界面永远停在"停止中"（用户反馈第 4 条）。
            threading.Thread(target=self._stop_watchdog, daemon=True,
                             name=f"stop-watch-{id(self)}").start()
        return StartOutcome(ok=True, code="accepted", detail="已开始停止")

    def _stop_watchdog(self, timeout: float = 30.0) -> None:
        """停止超时兜底：把生命周期收敛成"失败"，界面才能退出"停止中"。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            thread = self._stop_thread
            if thread is None or not thread.is_alive():
                return                      # 正常收尾，什么都不用做
            time.sleep(0.5)
        thread = self._stop_thread
        if thread is not None and thread.is_alive():
            self.logger.error("停止调度器超过 %.0fs 仍未完成，强制收敛状态", timeout)
            self.state.fail_stop(
                f"停止超时（>{timeout:.0f}s），请查看日志或重启程序")
            try:
                self.task_state_store.reset_tasks()
            except Exception as e:
                self.logger.debug("停止超时清任务快照失败（忽略）: %s", e)
            try:
                self._note_ocr_running(False)
            except Exception as e:
                self.logger.debug("停止超时释放 OCR 登记失败（忽略）: %s", e)
            self._push_snapshot()

    def _run_stop(self, reason: str) -> None:
        try:
            self.stop(reason)
        except Exception as e:
            self.logger.error("后台停止线程异常: %s", e, exc_info=True)
            self.state.fail_stop(f"{type(e).__name__}: {e}")
            self._mark_stop_done(f"{type(e).__name__}: {e}")
            try:
                self.task_state_store.reset_tasks()
                self._note_ocr_running(False)
            except Exception as inner:
                self.logger.debug("停止异常收尾失败（忽略）: %s", inner)
            self._push_snapshot()
        finally:
            with self._life_lock:
                self._stop_thread = None

    def start_with_outcome(self) -> StartOutcome:
        # 新一轮运行开始：停止完成事件回到“未完成”，避免复用上一次 stop:done。
        self._reset_stop_done()
        with self._lock:
            cancel_event = getattr(self, "_start_cancel", None)
            if cancel_event is not None and cancel_event.is_set():
                self.state.cancel_start()
                return StartOutcome(ok=False, code=START_CODE_CANCELLED,
                                    detail="启动已被取消")
            if self.running or (
                    self.state.status is SchedulerStatus.STARTING
                    and threading.current_thread() is not getattr(self, "_start_thread", None)):
                # 已在启动/运行中：与"启动失败"是两件事。旧实现同样返回 False，
                # 于是用户点第二下会看到"启动失败，请检查设备连接"——而调度器其实
                # 正在初始化、随后会正常跑起来（"假报错"的来源之一）。
                return StartOutcome(
                    ok=False, code=START_CODE_ALREADY_RUNNING,
                    detail="调度器正在启动或已在运行中，请稍候（无需重复点击）")
            self.state.begin_start("start:prepare", "正在启动调度器…")
            self.notify_run_state("started")
            # 新一轮运行：历史错误条幅从配置重载为 active=False（保留展示、不阻塞
            # 调度），只清理上一轮的停止请求；错误条幅持久化见 TaskFailureStore。
            self.task_failure_store.begin_run()
            self._framework_stop_reason = ""

        # 依赖库版本拦截（兜底：API 层 start_scheduler 已拦截，这里防止绕过 API 直接调用，
        # 保证任何入口都不会在依赖库版本不满足时启动调度器）
        try:
            from backend.core.version_info import (  # 阶段 3.4：服务层不再依赖 api 层
                read_client_version as _read_local_version,
                read_min_release_tag as _read_min_release_tag,
                version_gt as _version_gt,
            )
            local_version = _read_local_version()
            required_tag, required_version = _read_min_release_tag()
            if required_version and local_version and _version_gt(required_version, local_version):
                self.logger.error(
                    "当前版本 %s 低于本版本要求的最低版本 %s，依赖库不完整，禁止启动调度器。"
                    "请前往 Release 下载最新安装包更新。", local_version, required_tag)
                self.state.fail_start("当前版本低于最低要求，依赖库不完整")
                return StartOutcome(
                    ok=False, code=START_CODE_VERSION_BLOCKED,
                    detail=(f"当前版本 {local_version} 低于本版本要求的最低版本 "
                            f"{required_tag}，请前往 Release 下载最新安装包更新"))
        except Exception:
            pass  # 版本检查异常不阻塞启动，避免误伤正常用户

        # 配置损坏（主文件 + 备份都不可用）：禁止启动，避免默认配置掩盖用户数据问题
        if getattr(self.config, "load_state", None) is ConfigLoadState.INVALID:
            reason = str(getattr(self.config, "load_error", "") or "配置文件损坏")
            self.logger.error("配置处于 INVALID 状态，禁止启动调度器：%s", reason)
            self.state.fail_start(f"配置文件损坏：{reason}")
            return StartOutcome(
                ok=False, code=START_CODE_ENV_FAILED,
                detail=f"配置文件损坏且无有效备份：{reason}")

        if self.run_once:
            # 预设模式：本轮启动前先重置上一轮遗留的执行进度（只清进度，不写下次执行时间）。
            # 设备未就绪/环境检测失败等启动失败路径同样保持进度已清理；停止时还会再重置一次。
            self._reset_once_progress()

        # 启动边界快照（Manager 已解析并注入；直接调用时在设备初始化前补解析一次）。
        self._consume_start_target()
        self.logger.info("正在启动调度器...")
        self._set_phase("start", "start:device", "正在连接模拟器（MiniTouch）…")
        init_result = self._init_device_with_retry()
        if init_result is None:
            snap = self.device_readiness.snapshot()
            reason = str(snap.get("error") or "设备未就绪")
            self.state.fail_start(f"设备未就绪（{reason}）")
            return StartOutcome(
                ok=False, code=START_CODE_DEVICE_NOT_READY,
                detail=(f"设备未就绪（{reason}）：请确认模拟器已启动、"
                        "[助手设置] 中的串口与截图模式正确（详见日志）"))
        TASK_TYPE_MAP, BaseTask, TaskType = init_result

        # 残留触点自检/自愈（v0.17.46）：上一轮连点若在触点按下期间被终止，设备端
        # evdev 的 MT slot 会永久停在按下态（此后任何一次点击都会同时触发这些坐标，
        # 只能重启模拟器），启动前先检测并清理，避免异常状态被继承到本轮。
        self._set_phase("start", "start:stale_contacts", "正在自检残留触点…")
        self._ensure_no_stale_contacts("调度器启动前自检")

        # 启动前环境检测：截图路径文件 / 实例 / 分辨率16:9 / 后台保活，不通过则提示且不启动
        self._set_phase("start", "start:env", "正在检查截图环境…")
        env_ok, env_msgs = self._pre_start_environment_check()
        if not env_ok:
            for msg in env_msgs:
                self.logger.error(msg)
            self.logger.error("环境检测未通过，调度器不启动。请先修正[助手设置]中的截图配置。")
            self.state.fail_start("环境检测未通过：" + "；".join(str(m) for m in env_msgs))
            self._release_device()
            return StartOutcome(
                ok=False, code=START_CODE_ENV_FAILED,
                detail="环境检测未通过：" + "；".join(str(m) for m in env_msgs))
        for msg in env_msgs:
            self.logger.info(msg)

        # 记录调度器启动横幅（环境检测通过，即将真正启动），并记录启动时刻供停止横幅计算运行时长
        self.started_at = datetime.now()
        self._stop_reason = ""
        # 截图运行守卫按本轮重置：本次运行截图计数归零、允许再次弹超限提醒、清空重复画面指纹
        self.screenshot_guard.reset_run()
        # 清空上次运行遗留的待激活任务登记（防止跨轮次残留导致误激活）
        self._pending_activate_tasks.clear()
        # 清空临时启用登记（跨轮次的临时启用不应影响本轮判定）
        self._temp_activated_tasks.clear()
        self._delayed_activation_tasks.clear()
        self._task_finish_action = None
        self._close_emulator_after_task_finish = False
        self._recovery_close_task = ""
        self._recovery_close_pending = False
        # 通知去抖标记与执行计数按本轮重置（避免上一轮的“已通知”状态影响本轮）；
        # 计数由 PresetRunner 持有（阶段 4.2），去抖标记由 IdleNotifier 持有（4.3）
        self.idle_notifier.idle_notified = False
        self.preset_runner.reset_counters()
        self._log_start_banner()

        # 临时任务启动时一律关闭不执行（临时预设除外，其由用户显式勾选），
        # 只允许立即执行或被其他任务激活后执行
        if not self.run_once:
            for task_name, task_info in self.config.tasks.items():
                if task_info.get("是否临时", False):
                    self.config.set_task_base_config(task_name, "是否启用", False)

        self._set_phase("start", "start:tasks",
                        f"正在加载 {len(self.config.tasks)} 个任务…")
        # 关键：同一服务实例失败后再次 start 时，旧队列里的任务对象必须清空；
        # 否则同名任务在队列里出现两份，状态更新只命中其中一份，
        # 扫描会看到旧对象仍是 WAITING，从而反复拉起同一任务（2026-12-12 现场）。
        self.task_queue.clear()
        for task_name, task_info in self.config.tasks.items():
            task_class = TASK_TYPE_MAP.get(task_name)
            if not task_class:
                self.logger.warning(f"[{task_name}] 任务创建出错")
                continue
            # 中间派重构：依赖注入收敛为单个 RuntimeContext
            from backend.core.scheduler.runtime import RuntimeContext
            task_instance = task_class(RuntimeContext(
                task_name=task_name,
                config=self.config,
                transition_manager=self.transition_manager,
                operationer=self.operationer,
                activate_another_task_func=self._on_task_activate_request,
                callback=self._execute_done_callback,
                parent_logger=self.logger,
                request_task_finish_func=self._on_task_finish_request,
                notify_task_notice_func=self._notify_task_notice,
            ))
            self.task_queue.enqueue(task_instance)
            self._sync_task_state(task_instance)

        self.logger.info(f"调度器启动完成，共 {len(self.task_queue)} 个任务")
        self._set_phase("start", "start:ready",
                        f"启动完成，共 {len(self.task_queue)} 个任务")
        # 先把本配置标记为"活跃"：System.log 只写它一份，避免同一行写进 N 个用户目录
        self._mark_active_config()
        # 登记"本配置在跑"：OCR 资源只有在零活跃调度器时才允许释放（B+F）
        self._note_ocr_running(True)
        # OCR 子进程不再在调度器启动时预热：首次真正 OCR 调用时按需启动，
        # 避免"启动后长时间无任务"仍常驻约 260MB；worker 空闲 180s 也会自动停止。
        self._system_sample("sched:start")
        self.logger.debug(f"当前执行模式：[{"预设模式" if self.run_once else "持久模式"}]")
        # 临时预设：生成按序待执行任务列表；未勾选任何任务则不启动
        if self.run_once:
            self._init_once_pending()
            if not self.pending_once_tasks:
                self.logger.warning(
                    "预设队列为空，请先从左侧任务树拖入任务组成任务预设队列")
                self.stop("预设队列为空")
                return StartOutcome(
                    ok=False, code=START_CODE_PRESET_EMPTY,
                    detail="预设队列为空，请先从左侧任务树拖入任务组成任务预设队列")
        if self.on_status_change:
            self.on_status_change({
                "running": True,
                "task_count": len(self.task_queue)
            })
        # 任务已装载但门禁尚未通过：保持 STARTING，不能提前显示 RUNNING/空闲。
        # 阶段文案由 GameReadyGate 按实际状态（等待前台/登录页/等待可操作画面）下发，
        # 这里不再先写一条泛化等待日志，避免启动首启多条语义近似 INFO。

        # 启动就绪门禁（用户第十二轮）：设备连上了 ≠ 游戏能操作。
        # 「一键启动」刚把火影拉起来时，画面通常还停在加载页/登录页，此时起任务
        # 会撞出"等待画面稳定超时"，甚至让 minitouch 在游戏加载期被反复终止。
        # 这里先等"可识别且非登录页"的画面（登录页会自动点掉「开始游戏」），
        # 状态不满足就继续等（不再用固定秒数失败）；用户取消才不启动。
        ready_ok, ready_msg = self._ensure_game_ready()
        if not ready_ok:
            cancelled = (self._lifecycle_status() is SchedulerStatus.STOPPING
                         or self._start_cancel.is_set()
                         or ("取消" in ready_msg))
            if cancelled:
                # 用户在“启动中”点了取消：走正常停止收尾，不能算启动失败
                self.logger.info("启动就绪等待被取消：%s", ready_msg)
                self.state.cancel_start()
                self._mark_start_failed()
                self._release_device()
                return StartOutcome(ok=False, code=START_CODE_CANCELLED,
                                    detail=ready_msg)
            self.logger.error("启动就绪门禁未通过：%s", ready_msg)
            self.state.fail_start(ready_msg)
            self._mark_start_failed()
            self._release_device()
            return StartOutcome(ok=False, code=START_CODE_GAME_NOT_READY,
                                detail=ready_msg)

        # 门禁通过：状态机进入 RUNNING，之后才允许前端显示运行/空闲。
        task_count = len(self.task_queue)
        self.state.start_succeeded(
            task_count, mode="once" if self.run_once else "persistent")
        # 只有真正进入 RUNNING 才算“启动过”，启动失败/取消的实例不参与全局结束判定。
        self._ever_started = True
        self._finished_naturally = False
        if self.on_status_change:
            self.on_status_change({"running": True, "task_count": task_count})
        self._push_snapshot()

        # 启动超时监视器（后台检测线程）
        if self.watchdog:
            self.watchdog.start()

        # 启动后台扫描循环
        self._start_scan_loop()
        return StartOutcome(ok=True, code=START_CODE_STARTED)

    # ----------------------------------------------------------------
    # 启动就绪门禁（等"可操作画面"，不重启火影）
    # ----------------------------------------------------------------

    def _read_scene_name(self) -> str:
        """截一帧识别场景名（识别器与看门狗同一套）；失败返回空串。"""
        try:
            frame = self.device.screen_cap()
        except Exception as e:
            self.logger.debug("就绪门禁截图失败: %s", e)
            return ""
        if frame is None:
            return ""
        try:
            scene = self.operationer.recognizer.scene(frame, False)
        except Exception as e:
            self.logger.debug("就绪门禁识别失败: %s", e)
            return ""
        name = getattr(scene, "name", None)
        if isinstance(name, str) and name:
            return name
        return scene if isinstance(scene, str) else ""

    def _control_ready(self) -> bool:
        """输入通道是否可用（不可用时不要浪费点击次数，等它恢复）。"""
        try:
            manager = getattr(self.device, "control_manager", None)
            return bool(manager is not None and manager.ready)
        except Exception:
            return False

    def _click_login_start(self) -> bool:
        """登录页点「开始游戏」；找不到元素返回 False（不猜坐标）。"""
        try:
            element = self.operationer.get_element("开始游戏", GAME_LOGIN_SCENE)
        except Exception as e:
            self.logger.debug("获取「开始游戏」元素失败: %s", e)
            return False
        if element is None:
            self.logger.warning("登录页未找到「开始游戏」元素，先继续等待画面变化")
            return False
        try:
            with self.operationer.ignoring_stop():
                self.operationer.click_and_wait(element, wait_time=0)
            return True
        except Exception as e:
            self.logger.warning("点击「开始游戏」失败: %s", e)
            return False

    def _ensure_game_ready(self) -> tuple[bool, str]:
        """启动就绪门禁：状态机实现见 ``scheduler/game_ready_gate.py``。"""
        return self.game_ready_gate.ensure_ready().as_tuple()

    def _gate_should_cancel(self) -> bool:
        status = self._lifecycle_status()
        return status in (SchedulerStatus.STOPPING, SchedulerStatus.IDLE) \
            or self._start_cancel.is_set()

    def _app_start_for_gate(self) -> None:
        with self.operationer.ignoring_stop():
            self.operationer.app_start()

    def _recover_control_for_gate(self) -> None:
        manager = getattr(self.device, "control_manager", None)
        recover = getattr(manager, "recover_control", None)
        if callable(recover):
            recover()

    def _build_game_ready_gate(self) -> GameReadyGate:
        return GameReadyGate(
            GameReadyHooks(
                read_scene_name=self._read_scene_name,
                is_foreground=self._game_is_foreground,
                control_ready=self._control_ready,
                recover_control=self._recover_control_for_gate,
                click_login_start=self._click_login_start,
                app_start=self._app_start_for_gate,
                set_phase=lambda msg: self._set_phase(
                    "start", "start:game", msg),
                should_cancel=self._gate_should_cancel,
            ),
            logger=self.logger,
        )

    def _game_is_foreground(self) -> bool:
        """游戏是否在前台；设备/测试桩没有前台能力时视为前台。"""
        try:
            current = str(self.device.current_app_package or "").strip()
            current = current.split("/")[0].strip()
            return bool(current and current == self.device.package_name)
        except AttributeError:
            return True
        except Exception as e:
            self.logger.debug("启动门禁：查询前台应用失败: %s", e)
            return True

    # ----------------------------------------------------------------
    # 设备初始化（含就绪等待与有界重试）
    # ----------------------------------------------------------------
    @property
    def start_target(self):
        """本次启动的串口快照（未消费的 Manager 注入优先于已激活快照）。"""
        return (getattr(self, "_start_target", None)
                or getattr(self, "_active_target", None))

    def set_start_target(self, target) -> None:
        """由 SchedulerManager 在受理启动时注入启动边界解析快照。"""
        lock = getattr(self, "_lock", None)
        if lock is not None:
            with lock:
                self._start_target = target
        else:
            self._start_target = target

    def _consume_start_target(self) -> None:
        """把 Manager 注入的启动快照转为本次运行的 active target；无注入则清空旧值。"""
        lock = getattr(self, "_lock", None)
        if lock is not None:
            with lock:
                target = getattr(self, "_start_target", None)
                self._start_target = None
                self._active_target = target
        else:
            target = getattr(self, "_start_target", None)
            self._start_target = None
            self._active_target = target

    def _ensure_start_target(self):
        """返回启动边界快照；直接调用 start 且无 Manager 注入时补解析一次。"""
        target = self.start_target
        if target is not None:
            return target
        config = getattr(self, "config", None)
        if config is None:
            return None
        try:
            from backend.core.emulator_ports import resolve_target

            target = resolve_target(config)
        except Exception as e:
            self.logger.debug("启动边界串口解析失败（交由设备初始化诊断）: %s", e)
            return None
        lock = getattr(self, "_lock", None)
        if lock is not None:
            with lock:
                self._active_target = target
        else:
            self._active_target = target
        return target

    def _init_device_with_retry(self):
        """初始化设备；委托 `DeviceReadiness`（阶段/重试/快照唯一 owner）。

        Returns:
            ``(TASK_TYPE_MAP, BaseTask, TaskType)``；失败返回 None。
        """
        target = self._ensure_start_target()
        modules = self.device_readiness.ensure_ready(target=target)
        if modules is not None:
            return modules
        # 兼容既有测试/日志：把 Device.init_error 带进错误上下文
        init_error = str(getattr(self.device, "init_error", "") or "")
        snap = self.device_readiness.snapshot()
        detail = str(snap.get("error") or init_error or "设备未就绪")
        self.logger.error("设备未就绪（%s），请检查[助手设置]中串口和截图模式方案设置",
                          detail)
        return None

    def _release_device(self) -> None:
        """释放当前设备/控制/截图/监视器引用（失败重试与退出共用）。"""
        try:
            from backend.runtime.memory_probe import memory_probe
            memory_probe.mark("scheduler:release_device:begin", logger_=self.logger)
        except Exception:
            pass
        watchdog = self.watchdog
        self.watchdog = None
        if watchdog is not None:
            try:
                watchdog.stop()
            except Exception as e:
                self.logger.debug(f"释放超时监视器失败（忽略）: {e}")
            try:
                self.executor.set_watchdog(None)
            except Exception as e:
                self.logger.debug(f"解绑超时监视器失败（忽略）: {e}")
        device = self.device
        self.device = None
        if device is not None:
            for name in ("control_manager", "screen_manager"):
                manager = getattr(device, name, None)
                release = getattr(manager, "release", None)
                if not callable(release):
                    continue
                try:
                    release()
                except Exception as e:
                    self.logger.debug(f"释放 {name} 失败（忽略）: {e}")
        # 设备释放后回到 IDLE；下一次 ensure_ready 会重新进入阶段
        readiness = self.__dict__.get("_device_readiness_instance")
        if readiness is not None:
            readiness.reset()
        try:
            from backend.runtime.memory_probe import memory_probe
            memory_probe.mark("scheduler:release_device:done", logger_=self.logger)
        except Exception:
            pass

    def stop(self, reason: str = "") -> bool:
        """停止调度器（委托 StopSequence 执行固定收尾步骤）。"""
        try:
            from backend.runtime.memory_probe import memory_probe
            memory_probe.mark("scheduler:stop:begin", logger_=self.logger,
                              reason=str(reason or ""))
        except Exception:
            pass
        close_after_recovery = self._consume_recovery_close_before_stop(reason)
        if reason != TASK_FINISH_STOP_REASON:
            self._cancel_task_finish_action(reason or "调度器停止")
        if not getattr(self, "_close_emulator_on_stop_pending", False):
            self._emulator_close_attempted_for_stop = False
            self._emulator_close_succeeded_for_stop = False
        if close_after_recovery:
            # 恢复失败、调度器已无自救机会：按任务配置关闭模拟器
            self._close_emulator_after_task_finish = True
        elif reason != TASK_FINISH_STOP_REASON:
            # 手动停止/普通框架错误：不触发任务级关闭
            self._clear_recovery_close_intent(reason or "调度器停止")
        ok = self.stop_sequence.run(reason)
        if ok:
            # 兼容不执行 _finish 钩子的旧 StopSequence/测试替身；真实收尾已在
            # _mark_stop_done 前由钩子关闭并清空标记，此处为幂等 no-op。
            self._close_emulator_after_task_finish_if_needed()
        try:
            from backend.runtime.memory_probe import memory_probe
            memory_probe.mark("scheduler:stop:done", logger_=self.logger,
                              ok=bool(ok))
        except Exception:
            pass
        return ok

    def get_status(self) -> dict:
        """直接读内存快照（O(1)，不遍历队列/不读 config）——实现见 TaskStateStore"""
        return self.task_state_store.get_status()

    def preset_snapshot(self) -> Optional[dict]:
        """临时预设队列的运行中计划/进度快照（仅运行/启动/停止中返回）。

        停止后不返回旧计划：前端改用保存队列 + alerts（失败标记/条幅）展示，
        避免停止后的旧缓存覆盖/延迟刷新。
        """
        if not getattr(self, "run_once", False):
            return None
        runner = self.__dict__.get("_preset_runner_instance")
        if runner is None or not getattr(runner, "initialized", False):
            return None
        status = None
        try:
            status = self._lifecycle_status()
        except Exception:
            status = None
        active = (bool(self.running)
                  or status in (SchedulerStatus.STARTING, SchedulerStatus.STOPPING))
        if not active:
            return None
        return runner.snapshot()

    def apply_preset_queue(self, queue: List[str]):
        """运行中实时更新任务预设队列（未执行段）；前缀不一致返回 conflict。

        返回 ``(ok, error)``：error 为 ``conflict`` / ``save_failed`` / ``not_preset``。
        与 API 层的校验配合：写盘只改当前配置的队列字段一次，不重载配置列表。
        """
        if not getattr(self, "run_once", False):
            return False, "not_preset"
        status, _detail = self.preset_runner.apply_queue(queue)
        if status == "ok":
            self._push_snapshot()
            return True, ""
        if status == "conflict":
            return False, "conflict"
        if status == "save_failed":
            return False, "save_failed"
        # 计划尚未初始化（启动早期）：只保存当前配置字段，启动完成后按新队列展开
        config = getattr(self, "config", None)
        if config is None:
            return False, "save_failed"
        new_queue = list(queue)
        if not config.mutate(lambda data: data.__setitem__("任务预设队列", new_queue)):
            return False, "save_failed"
        return True, ""

    def fail_preset_entry(self, entry: dict, *, label: str, reason: str,
                          kind: str = "preset", detail: str = "") -> None:
        """预设条目在启动前/任务查找阶段失败：记任务失败条幅 + 标记条目失败。

        用于可执行窗口校验失败、队列中的任务不存在等场景；任务存在时同步
        ``mark_failed`` 与内存快照（任务树失败标签可见），不请求停止调度器。
        """
        if not isinstance(entry, dict):
            return
        name = str(entry.get("name", ""))
        failure = {
            "scope": "task",
            "kind": str(kind or "preset"),
            "label": str(label or "预设任务失败"),
            "reason": str(reason or "任务无法执行"),
            "detail": str(detail or ""),
        }
        task = None
        try:
            task = self.task_queue.get_task(name)
        except Exception:
            task = None
        if task is not None:
            self._close_failed_task(task, failure)
        else:
            try:
                recorded = self.task_failure_store.record_task(
                    name, failure["kind"], failure["label"],
                    failure["reason"], failure["detail"])
                self.logger.error(
                    "✖ 预设任务无法执行：%s | 类别=%s | 累计=%d 次 | 原因=%s",
                    name or "(空任务名)", recorded["label"],
                    recorded["count"], recorded["reason"])
            except Exception as e:
                self.logger.warning("记录预设任务失败条幅失败: %s", e)
        self.preset_runner.mark_failed(entry, failure["reason"], failure["label"])
        self._system_sample(f"preset-fail:{name or 'unknown'}")
        self._push_snapshot()

    def get_tasks_status(self) -> list[dict]:
        """直接读内存快照（O(1)，不遍历任务池/不读 config）——实现见 TaskStateStore"""
        return self.task_state_store.get_tasks_status()

    # ================================================================
    # 状态快照同步（中间派 SchedulerState；实现见 TaskStateStore，阶段 4.7）
    # ================================================================

    def _sync_task_state(self, task):
        """把任务对象的关键字段写入内存快照——实现见 TaskStateStore"""
        return self.task_state_store.sync_task_state(task)

    def _update_task_status(self, task_name: str, new_status: int) -> bool:
        """更新队列中的任务状态并同步到内存快照——实现见 TaskStateStore"""
        return self.task_state_store.update_task_status(task_name, new_status)

    def _push_snapshot(self):
        """推送完整状态快照到前端（WS scheduler_snapshot）——实现见 TaskStateStore"""
        return self.task_state_store.push_snapshot()

    def toggle_task_activation(self, task_name: str, state: bool):
        """切换启用/禁用——实现见 ActivationManager.toggle"""
        return self.activation_manager.toggle(task_name, state)

    def _ensure_task_runnable(self, task_name: str) -> bool:
        """原本未启用时临时启用并登记（执行结束后恢复）——实现见 ActivationManager"""
        return self.activation_manager.ensure_runnable(task_name)

    def _restore_all_temp_activations(self) -> None:
        """停机时恢复全部"临时启用"任务的原状态——实现见 ActivationManager"""
        return self.activation_manager.restore_all()

    def _restore_temp_activation(self, task) -> None:
        """任务执行结束后恢复其激活前状态——实现见 ActivationManager"""
        return self.activation_manager.restore_one(task)

    @staticmethod
    def _retry_runtime_state(task):
        runtime = getattr(task, "_runtime_state", None)
        if runtime is not None:
            return runtime
        ensure = getattr(task, "_ensure_runtime_state", None)
        if callable(ensure):
            try:
                return ensure()
            except Exception:
                return None
        return None

    def _begin_failed_task_retry(self, task_name: str, task, store) -> dict:
        """H-08：手动重试事务开始（原子重置 runtime + 清条幅，失败可回滚）。"""
        runtime = self._retry_runtime_state(task)
        old_runtime = None
        if runtime is not None:
            old_runtime = (runtime.status, runtime.failure, runtime.last_error)
        old_status_attr = None if runtime is not None else getattr(
            task, "status", getattr(task, "current_status", None))
        old_force = bool(getattr(task, "force_execute_now", False))
        store_entry = None
        store_failed = False
        if store is not None:
            try:
                capture = getattr(store, "capture_task", None)
                store_entry = (capture(task_name) if callable(capture) else None)
                store_failed = bool(store.is_failed(task_name))
            except Exception as e:
                self.logger.warning("读取任务[%s]失败条幅失败: %s", task_name, e)
        cfg = getattr(self, "config", None)
        enabled_before = None
        if cfg is not None and callable(getattr(cfg, "get_task_base_config", None)):
            try:
                enabled_before = cfg.get_task_base_config(
                    task_name, "是否启用", False)
            except Exception:
                enabled_before = None
        temp_before = False
        try:
            am = getattr(self, "activation_manager", None)
            if am is not None:
                temp_before = task_name in am.temp_activated_tasks
        except Exception:
            temp_before = True
        tx = {
            "runtime": runtime,
            "old_runtime": old_runtime,
            "old_status_attr": old_status_attr,
            "old_force": old_force,
            "store": store,
            "store_entry": store_entry,
            "store_touched": False,
            "enabled_before": enabled_before,
            "enabled_before_known": enabled_before is not None,
            "temp_before": temp_before,
        }
        # 1) runtime FAILED → WAITING（TaskRuntimeState.retry_reset，锁内原子）
        if runtime is not None:
            if runtime.status is TaskStatus.FAILED:
                runtime.retry_reset()
        elif old_status_attr in (TaskStatus.FAILED, int(TaskStatus.FAILED)):
            reset_fn = getattr(task, "reset_runtime_status", None)
            if callable(reset_fn):
                reset_fn(TaskStatus.WAITING)
            else:
                try:
                    task.status = TaskStatus.WAITING
                except Exception:
                    pass
        # 2) 同一事务顺序内清条幅（含持久化）；写失败立即回滚 runtime
        if store is not None and (store_entry is not None or store_failed):
            tx["store_touched"] = True
            cleared = False
            try:
                cleared = bool(store.clear(task_name))
            except Exception as e:
                self.logger.error("手动重试清除任务[%s]错误条幅异常: %s",
                                  task_name, e, exc_info=True)
            if not cleared:
                self._restore_failed_task_retry(task_name, task, tx)
                tx["ok"] = False
                tx["reason"] = "清除任务错误条幅写盘失败，未重置重试状态"
                return tx
        tx["ok"] = True
        return tx

    def _restore_failed_task_retry(self, task_name: str, task, tx: dict) -> None:
        runtime = tx.get("runtime")
        old_runtime = tx.get("old_runtime")
        if runtime is not None and old_runtime is not None:
            status, failure, last_error = old_runtime
            lock = getattr(runtime, "_lock", None)
            try:
                if lock is not None:
                    with lock:
                        runtime.status = status
                        runtime.failure = failure
                        runtime.last_error = last_error
                else:
                    runtime.status = status
                    runtime.failure = failure
                    runtime.last_error = last_error
            except Exception as e:
                self.logger.error("回滚任务[%s]运行时状态失败: %s", task_name, e,
                                  exc_info=True)
        elif tx.get("old_status_attr") is not None:
            try:
                task.status = tx["old_status_attr"]
            except Exception:
                try:
                    task.current_status = int(tx["old_status_attr"])
                except Exception:
                    pass
        try:
            task.force_execute_now = bool(tx.get("old_force", False))
        except Exception:
            pass
        store = tx.get("store")
        if store is not None and tx.get("store_touched"):
            try:
                restore = getattr(store, "restore_task", None)
                if callable(restore):
                    restore(task_name, tx.get("store_entry"))
            except Exception as e:
                self.logger.error("回滚任务[%s]错误条幅失败: %s", task_name, e,
                                  exc_info=True)

    def _rollback_temp_retry_enable(self, task_name: str, tx: dict,
                                    ensured: bool) -> None:
        if not ensured or tx.get("temp_before"):
            return
        try:
            am = getattr(self, "activation_manager", None)
            if am is not None:
                am.temp_activated_tasks.pop(task_name, None)
        except Exception:
            pass
        if tx.get("enabled_before_known"):
            cfg = getattr(self, "config", None)
            if cfg is not None and callable(
                    getattr(cfg, "set_task_base_config", None)):
                try:
                    cfg.set_task_base_config(
                        task_name, "是否启用", bool(tx["enabled_before"]))
                except Exception:
                    pass

    def execute_task_now(self, task_name: str, enable_if_needed: bool = False,
                         *, source: str = SOURCE_MANUAL,
                         ignore_window: bool = False) -> dict:
        if getattr(self, "run_once", False):
            # 任务预设模式只按队列顺序执行：禁止立即执行/跨任务激活等单任务调度。
            self.logger.info(
                "[预设模式] 拒绝立即执行任务 %s（仅支持按任务预设队列执行一次）",
                task_name)
            return {
                "ok": False,
                "reason": "任务预设模式不支持立即执行单个任务；请使用“执行一次”按预设队列顺序执行",
                "window_state": "",
                "schedule": "",
            }
        return self._execute_task_now_impl(
            task_name, enable_if_needed=enable_if_needed,
            source=source, ignore_window=ignore_window)

    def _execute_task_now_impl(self, task_name: str, enable_if_needed: bool = False,
                               *, source: str = SOURCE_MANUAL,
                               ignore_window: bool = False) -> dict:
        """立即执行（与原版 request_task_execute_now 一致）

        Args:
            enable_if_needed(bool): 先启用任务（对齐 V1 原版
                `activate_another_task_implement` 传 enable_if_needed=True 的语义）：用于
                【要塞争夺战/天地战场】结束后自动激活叛忍来袭等临时任务——仅设置下次执行
                时间不足以让其执行，扫描循环会因 is_activated=False 而跳过。
            source(str): 触发来源，`SOURCE_MANUAL`（用户点「执行」）或
                `SOURCE_ACTIVATION`（跨任务激活）。手动来源默认先做**窗口预检**。
            ignore_window(bool): 手动来源是否显式忽略窗口（前端二次确认"强制执行"后传入）。

        Returns:
            dict: ``{"ok": bool, "reason": str|None, "window_state": str|None,
            "schedule": str|None}``。``ok=False`` 时**未改动任何状态**（不写下次执行时间、
            不置 force 标记、不临时启用），前端据此提示原因并可二次确认强制执行。

        手动「执行」默认受任务自身排期约束：用户误触窄窗口任务（天地战场 周三 21:00~21:30、
        要塞争夺战 周六 20:00~20:30、叛忍来袭 周三/周六窗口…）时，过去会带着
        `force_execute_now` 跳过窗口校验空跑到最长执行时长（30~45 分钟）、抢占正在运行的
        任务，并可能级联激活叛忍又来一轮，用户感受为"调度器卡死"。现在改为入口用
        `BaseTask.probe_execute_window(now)` 预检：已过期/未开始 → 直接拒绝；
        `ignore_window=True`（用户二次确认）仍可强制忽略。
        """
        task = self.task_queue.get_task(task_name)
        if not task:
            self.logger.error(f"任务 {task_name} 不存在")
            return {"ok": False, "reason": f"任务 {task_name} 不存在",
                    "window_state": None, "schedule": None}
        store = self.task_failure_store
        runtime = self._retry_runtime_state(task)
        runtime_failed = (runtime is not None
                          and runtime.status is TaskStatus.FAILED)
        store_failed = False
        try:
            store_failed = bool(store.is_failed(task_name))
        except Exception:
            store_failed = False
        retry_tx = None
        if runtime_failed or store_failed:
            if source != SOURCE_MANUAL:
                # 自动激活/预设执行不允许绕过"本次运行已关闭"
                return {"ok": False,
                        "reason": "任务本次运行内已关闭（需在任务配置里重新启用）",
                        "window_state": None, "schedule": None}
            retry_tx = self._begin_failed_task_retry(task_name, task, store)
            if not retry_tx.get("ok"):
                try:
                    self._sync_task_state(task)
                    self._push_snapshot()
                except Exception:
                    pass
                return {"ok": False,
                        "reason": retry_tx.get("reason", "重试重置失败"),
                        "window_state": None, "schedule": None}
            self.logger.info(
                "手动执行已清除任务[%s]本次运行内的失败状态，重新尝试执行", task_name)

        def _rollback(reason: str) -> dict:
            if retry_tx is not None:
                self._restore_failed_task_retry(task_name, task, retry_tx)
                try:
                    self._sync_task_state(task)
                    self._push_snapshot()
                except Exception:
                    pass
            return {"ok": False, "reason": reason,
                    "window_state": None, "schedule": None}

        if source == SOURCE_MANUAL and not ignore_window:
            rejected = self._reject_manual_execute_outside_window(task)
            if rejected is not None:
                if retry_tx is not None:
                    self._restore_failed_task_retry(task_name, task, retry_tx)
                    try:
                        self._sync_task_state(task)
                        self._push_snapshot()
                    except Exception:
                        pass
                return rejected
        ensured = False
        if enable_if_needed:
            # 原本未启用的任务会被临时启用，并在其执行结束后恢复原状态
            ensured = bool(self._ensure_task_runnable(task_name))
        if (not getattr(task, "is_activated", False)
                and not getattr(task, "is_temp", False)):
            if retry_tx is not None:
                self._rollback_temp_retry_enable(task_name, retry_tx, ensured)
            self.logger.warning(f"[{task_name}] 已禁用，忽略立即执行请求")
            return _rollback("任务已禁用，请先启用再执行")
        ok, _ = task.schedule_execute_now()
        if not ok:
            if retry_tx is not None:
                self._rollback_temp_retry_enable(task_name, retry_tx, ensured)
            self.logger.warning(f"[{task_name}] 排期失败，取消立即执行")
            return _rollback("任务排期失败，无法立即执行")
        task.force_execute_now = True
        self.logger.info(f"任务 {task_name} 已请求立即执行")
        self._sync_task_state(task)
        self._push_snapshot()
        return {"ok": True, "reason": None, "window_state": None, "schedule": None}

    def _reject_manual_execute_outside_window(self, task) -> Optional[dict]:
        """手动「执行」的窗口预检——实现见 ActivationManager"""
        return self.activation_manager.reject_manual_execute_outside_window(task)

    # ================================================================
    # 内部：静态扫描线程（替代原版 TimerThread，更简单可靠）
    # ================================================================

    def _start_scan_loop(self):
        """启动后台扫描循环线程——实现见 ScanLoop"""
        return self.scan_loop.start_scan_loop()

    def _scan_loop(self):
        """后台扫描循环——实现见 ScanLoop"""
        return self.scan_loop.run_loop()

    def _report_loop_death(self, loop_name: str) -> None:
        """后台循环因致命异常退出时置停机并上报——实现见 ScanLoop"""
        return self.scan_loop.report_loop_death(loop_name)

    # 阶段 3 清理：原 `_cancel_scan_loop()`（空实现、全库无调用点）已删除。
    # 扫描线程通过 `self.running = False` 退出（daemon 线程随进程结束）。

    # ================================================================
    # 核心扫描逻辑（严格遵循原版 Scheduler.scan）——实现见 ScanLoop（阶段 4.5）
    # ================================================================

    def scan(self):
        """改进的扫描方法，避免快速重入（与原版 scan 逻辑一致）"""
        return self.scan_loop.scan()

    def _init_once_pending(self):
        """临时预设：生成按序待执行任务列表（实现见 PresetRunner）"""
        return self.preset_runner.init_pending()

    def _scan_once(self):
        """临时预设模式：按任务预设队列逐条执行（含窗口校验/失败继续）——实现见 ScanLoop"""
        return self.scan_loop.scan_once()

    def _reset_once_progress(self):
        """临时预设运行结束后重置执行进度与下次执行时间（实现见 PresetRunner）"""
        return self.preset_runner.reset_progress()

    # ================================================================
    # 临时预设状态（阶段 4.2：由 PresetRunner 持有；同名 property 保证既有
    # 读写点逐字不变：start() / _scan_once / _on_task_activate_request /
    # _notify_preset_finished / _notify_account_idle / _execute_done_callback）
    # ================================================================

    @property
    def pending_once_tasks(self) -> List[str]:
        return self.preset_runner.pending_tasks

    @pending_once_tasks.setter
    def pending_once_tasks(self, value: List[str]) -> None:
        # 既有测试会直接写该属性（构造"预设待执行列表"场景），故提供 setter
        self.preset_runner.pending_tasks = list(value)

    @property
    def _preset_total(self) -> int:
        return self.preset_runner.preset_total

    @_preset_total.setter
    def _preset_total(self, value: int) -> None:
        self.preset_runner.preset_total = value

    @property
    def _completed_count(self) -> int:
        return self.preset_runner.completed_count

    @_completed_count.setter
    def _completed_count(self, value: int) -> None:
        self.preset_runner.completed_count = value

    # ================================================================
    # 桌面通知（仅 Windows）
    # ================================================================

    def _notifications_enabled(self) -> bool:
        """[助手设置] 任务通知 开关（默认开启）——实现见 IdleNotifier"""
        return self.idle_notifier.notifications_enabled()

    def _notify_user(self, title: str, message: str) -> None:
        """向用户发送桌面系统通知（仅 Windows）——底层实现在 IdleNotifier.send

        保留本方法作为**扩展点**：既有测试/调用方通过替换实例属性
        `sched._notify_user` 捕获通知，因此上层判定仍回调本方法。
        """
        return self.idle_notifier.send(title, message)

    def _notify_preset_finished(self) -> None:
        """临时预设模式：预设任务全部执行完毕后通知用户——实现见 IdleNotifier

        通知之后执行"运行结束动作"（自动关模拟器/退出程序，Todo B5）：
        **放在这里而不是 notifier 里**，这样用户关掉「任务通知」也照样会执行。
        """
        notified = self.idle_notifier.notify_preset_finished()
        if notified:
            # 只有“预设全结束”才是结束事件，允许全局结束后动作。
            self._finished_naturally = True
            # 事件只通知全局协调器；具体动作由 RunFinishedCoordinator 统一执行。
            self.notify_run_state("finished")

    def _notify_account_idle(self, now: datetime) -> None:
        """账号配置模式：执行告一段落时通知用户——实现见 IdleNotifier。

        只负责 1 小时空闲通知，**不触发结束动作**；真正何时收尾由
        ``_maybe_finish_account_run`` 按“当前自然日是否还有可执行任务”独立判断。
        """
        action = getattr(self, "_task_finish_action", None)
        if action is not None and action.active:
            # 任务级结束动作等待/准备中：这不是“自然告一段落”，不能触发全局结束
            return
        self.idle_notifier.notify_account_idle(now)

    def _maybe_finish_account_run(self, now: datetime) -> None:
        """账号配置模式：当前自然日无待执行任务时触发自然结束事件。

        与 1 小时“告一段落”通知解耦：即使下一个任务在 1 小时内（通知不发），
        只要今天已经没有剩余可执行任务，也要走结束后动作；反之即使已经
        告一段落（1 小时后才有任务），只要今天还有任务，就绝不结束。
        """
        if getattr(self, "run_once", False):
            return
        if not bool(getattr(self, "running", False)):
            return
        if getattr(self, "_finished_naturally", False):
            return
        action = getattr(self, "_task_finish_action", None)
        if action is not None and action.active:
            return
        if not self.idle_notifier.account_run_finished(now):
            return
        self._finished_naturally = True
        self.logger.info("当前自然日已无待执行任务，触发运行结束动作")
        # 事件只通知全局协调器；具体动作由 RunFinishedCoordinator 统一执行。
        self.notify_run_state("finished")

    def _reschedule_missed_window_task(self, task, now: datetime | None = None) -> None:
        """扫描护栏命令：任务到期但窗口已过期 → 警告顺延下一窗口（不记失败）。"""
        method = getattr(task, "reschedule_missed_window", None)
        if not callable(method):
            return
        try:
            next_dt = method(now)
        except Exception as e:
            self.logger.warning(
                "任务 %s 过期窗口顺延失败（保持等待）: %s",
                getattr(task, "task_name", ""), e)
            return
        if next_dt is None:
            return
        try:
            self._sync_task_state(task)
            self._push_snapshot()
        except Exception as e:
            self.logger.debug("过期窗口顺延后同步状态失败: %s", e)

    @property
    def _idle_notified(self) -> bool:
        """空闲通知去抖标记（阶段 4.3 起由 IdleNotifier 持有）"""
        return self.idle_notifier.idle_notified

    @_idle_notified.setter
    def _idle_notified(self, value: bool) -> None:
        self.idle_notifier.idle_notified = value

    # ================================================================
    # 回调：任务完成
    # ================================================================

    def _mark_active_again(self) -> None:
        """有新任务开始执行：撤销上一轮“自然结束”标记，避免中途手停误触发。"""
        self._finished_naturally = False
        # 恢复成功后任务已经重新开始：上一轮卡死留下的关闭意图不能继续保留。
        if getattr(self, "_recovery_close_task", ""):
            self.logger.info("[%s] 已重新开始执行，清除卡死关闭意图",
                             self._recovery_close_task)
        self._recovery_close_task = ""
        self._recovery_close_pending = False

    # ================================================================
    # Q2：任务级“结束后关闭模拟器和调度器”
    # ================================================================

    def _on_task_finish_request(self, source_task: str,
                                wait_for_task: str = "") -> None:
        """任务结束钩子：登记关闭动作（由源任务的 on_complete/on_timeout 调用）。"""
        if getattr(self, "run_once", False):
            self.logger.info(
                "[%s] 预设模式忽略任务级结束后关闭请求（仅整轮预设结束后执行配置级「结束后执行」）",
                source_task)
            return
        if not self.running:
            self.logger.debug("调度器已停止，忽略任务 %s 的结束关闭请求", source_task)
            return
        with self._lock:
            existing = self._task_finish_action
            if existing is not None and existing.active:
                self.logger.warning(
                    "[%s] 已登记结束后关闭动作（等待=%s），忽略重复请求（来源=%s）",
                    existing.source_task, existing.wait_for_task or "无", source_task)
                return
            action = TaskFinishAction(source_task=source_task,
                                      wait_for_task=str(wait_for_task or ""))
            self._task_finish_action = action
        if action.wait_for_task:
            self.logger.info(
                "[%s] 任务结束：等待 [%s] 执行结束，再关闭模拟器和调度器",
                source_task, action.wait_for_task)
        else:
            self.logger.info("[%s] 任务结束：将关闭模拟器和调度器", source_task)

    def _note_stuck_close_intent(self, task) -> None:
        """任务被卡死类停止时登记关闭意图（只对配置了关闭参数的任务生效）。

        不在卡死当下关闭：恢复流程可能重启游戏/模拟器；等恢复失败、调度器真正
        停止时再关闭，避免打断自救。
        """
        if getattr(self, "run_once", False):
            # 预设模式忽略任务级"结束后关闭模拟器/调度器"（仅整轮结束后的配置级结束动作）
            return
        try:
            reason = str(getattr(task, "stop_reason", "") or "")
            if reason not in STUCK_STOP_REASONS:
                return
            enabled = bool(self.config.get_task_exe_param(
                task.task_name, "执行结束后关闭模拟器和调度器", False))
            if not enabled:
                return
            self._recovery_close_task = str(task.task_name)
            self._recovery_close_pending = False
            self.logger.warning(
                "[%s] 卡死停止且配置了结束后关闭：先等待恢复结果；"
                "恢复失败将关闭模拟器", task.task_name)
        except Exception as e:
            self.logger.debug("记录卡死关闭意图失败（忽略）: %s", e)

    def _clear_recovery_close_intent(self, reason: str = "") -> None:
        if getattr(self, "_recovery_close_task", ""):
            self.logger.info("[%s] 清除卡死关闭意图：%s",
                             self._recovery_close_task, reason or "调度器停止")
        self._recovery_close_task = ""
        self._recovery_close_pending = False

    def _on_recovery_failed_stop_requested(self, reason: str) -> bool:
        """恢复失败请求停止：若有任务级关闭意图，标记停止后关闭模拟器。"""
        if not getattr(self, "_recovery_close_task", ""):
            return False
        if "自动恢复失败" not in str(reason or ""):
            return False
        self._recovery_close_pending = True
        return True

    def _consume_recovery_close_before_stop(self, reason: str) -> bool:
        """stop() 收尾前消费恢复失败关闭意图；返回 True 表示停止后应关模拟器。"""
        if not getattr(self, "_recovery_close_pending", False):
            return False
        task_name = getattr(self, "_recovery_close_task", "")
        self._recovery_close_pending = False
        self._recovery_close_task = ""
        if not task_name or "自动恢复失败" not in str(reason or ""):
            return False
        self.logger.warning(
            "[%s] 自动恢复失败，按任务配置在停止后关闭模拟器", task_name)
        return True

    def _notify_task_finished_for_finish(self, task_name: str) -> None:
        action = getattr(self, "_task_finish_action", None)
        if action is None:
            return
        if action.mark_target_finished(task_name):
            self.logger.info("[%s] 已结束，准备关闭模拟器和调度器",
                             action.wait_for_task)

    def _resolve_task_finish_action(self, activated: set[str] | None = None) -> None:
        """任务完成回调中推进动作：目标可执行则等待，否则立即关闭。"""
        action = getattr(self, "_task_finish_action", None)
        if action is None or action.state != "waiting_target":
            return
        target_name = action.wait_for_task
        if not target_name:
            action.state = "ready"
            return
        target = self.task_queue.get_task(target_name)
        if target is None:
            action.resolve_target_unavailable("目标任务不在队列中")
            self.logger.warning(
                "[%s] 等待的 [%s] 不存在，直接关闭模拟器和调度器",
                action.source_task, target_name)
            return
        status = task_status(target)
        if status in (TaskStatus.RUNNING, TaskStatus.READY):
            return
        if status is TaskStatus.FAILED:
            action.resolve_target_unavailable("目标任务本次运行已失败")
            self.logger.warning(
                "[%s] 等待的 [%s] 已失败，直接关闭模拟器和调度器",
                action.source_task, target_name)
            return
        if target_name in (activated or set()):
            return
        if status is TaskStatus.WAITING:
            nxt = getattr(target, "next_execute_time", None)
            now = datetime.now(ZoneInfo("Asia/Shanghai"))
            try:
                scheduled_future = (
                    target_name in getattr(self, "_delayed_activation_tasks", set())
                    and nxt is not None and nxt > now)
            except TypeError:
                scheduled_future = False
            if scheduled_future or bool(getattr(target, "force_execute_now", False)):
                return
        action.resolve_target_unavailable("目标任务未进入可执行队列")
        self.logger.warning(
            "[%s] 等待的 [%s] 未进入可执行队列（%s），直接关闭模拟器和调度器",
            action.source_task, target_name, action.reason)

    def _begin_task_finish_close(self) -> None:
        action = getattr(self, "_task_finish_action", None)
        if action is None or not action.ready:
            return
        action.mark_executing()
        self._close_emulator_after_task_finish = True
        self.logger.warning("[%s] 触发任务结束动作：停止调度器并关闭模拟器",
                            action.source_task)
        self.request_stop(TASK_FINISH_STOP_REASON)

    def _cancel_task_finish_action(self, reason: str = "") -> None:
        action = getattr(self, "_task_finish_action", None)
        if action is None or not action.active:
            return
        action.cancel(reason)
        self._task_finish_action = None
        self._close_emulator_after_task_finish = False
        self.logger.info("[%s] 结束后关闭动作已取消：%s",
                         action.source_task, reason or "调度器停止")

    def _close_emulator_after_task_finish_if_needed(self) -> None:
        if not getattr(self, "_close_emulator_after_task_finish", False):
            return
        self._close_emulator_after_task_finish = False
        action = getattr(self, "_task_finish_action", None)
        self._task_finish_action = None
        if action is not None:
            action.mark_done()
        self._emulator_close_attempted_for_stop = True
        ok = False
        try:
            config = getattr(self, "config", None)
            if config is None:
                self.logger.error("任务结束动作：配置不存在，无法关闭模拟器")
            else:
                from backend.services.emulator_control import EmulatorController
                emulator = EmulatorController.from_config(config)
                if not emulator.supported:
                    self.logger.warning("任务结束动作：模拟器不支持实例关闭：%s",
                                        emulator.describe())
                else:
                    ok, message = emulator.stop()
                    if ok:
                        self.logger.info("任务结束动作：已关闭模拟器（%s）", message)
                    else:
                        self.logger.error("任务结束动作：关闭模拟器失败（%s）", message)
        except Exception as e:
            self.logger.error("任务结束动作：关闭模拟器异常: %s", e, exc_info=True)
        self._emulator_close_succeeded_for_stop = bool(ok)

    def prepare_close_emulator_on_stop(self, source: str = "运行结束") -> None:
        """M-08：由结束动作协调器在请求停止前登记，停止收尾持有租约时关闭。"""
        self._close_emulator_on_stop_pending = True
        self._pending_close_emulator_source = str(source or "运行结束")
        self._emulator_close_attempted_for_stop = False
        self._emulator_close_succeeded_for_stop = False

    def cancel_prepared_close_emulator_on_stop(self) -> None:
        """协调器未真正进入停止流程时撤销预登记的关闭动作。"""
        self._close_emulator_on_stop_pending = False
        self._pending_close_emulator_source = ""

    def _close_emulator_before_stop_done(self) -> None:
        """StopSequence 在 _finish/_mark_stop_done 之前调用（租约仍归本配置）。"""
        attempted = False
        if getattr(self, "_close_emulator_after_task_finish", False):
            attempted = True
            self._close_emulator_after_task_finish_if_needed()
        if getattr(self, "_close_emulator_on_stop_pending", False):
            self._close_emulator_on_stop_pending = False
            self._pending_close_emulator_source = ""
            attempted = True
            if getattr(self, "_emulator_close_attempted_for_stop", False):
                return
            self._emulator_close_attempted_for_stop = True
            ok = False
            try:
                config = getattr(self, "config", None)
                if config is None:
                    self.logger.error("结束动作：配置不存在，无法关闭模拟器")
                else:
                    from backend.services.emulator_control import EmulatorController
                    emulator = EmulatorController.from_config(config)
                    if not emulator.supported:
                        self.logger.warning("结束动作：模拟器不支持实例关闭：%s",
                                            emulator.describe())
                    else:
                        ok, message = emulator.stop()
                        if ok:
                            self.logger.info("结束动作：已关闭模拟器（%s）", message)
                        else:
                            self.logger.error("结束动作：关闭模拟器失败（%s）", message)
            except Exception as e:
                self.logger.error("结束动作：关闭模拟器异常: %s", e, exc_info=True)
            self._emulator_close_succeeded_for_stop = bool(ok)
        if attempted:
            self._emulator_close_attempted_for_stop = True

    def _notify_task_notice(self, payload: dict) -> None:
        """转交任务发出的 UI 横幅通知（发送失败只告警，不影响任务执行）。"""
        callback = getattr(self, "on_task_notice", None)
        if not callable(callback):
            return
        try:
            data = dict(payload or {})
            data.setdefault("task_name", "")
            data.setdefault("key", "task_notice")
            path = getattr(getattr(self, "config", None), "config_path", None)
            data["config_id"] = str(getattr(path, "stem", "") or "")
            callback(data)
        except Exception as e:
            self.logger.warning("发送任务横幅通知失败（忽略）: %s", e)

    def _execute_done_callback(self, task):
        """任务完成回调（完成 / 停止 / 失败统一出口）。

        v0.18：任务失败按 `task.last_failure["scope"]` 分流——
        - `task` / `render`：本次运行内关闭该任务 + 任务条幅（条幅同步写入配置的
          「任务错误记录」，不写 `是否启用`）；
        - `framework`：记系统条幅 + 通知，并请求停止调度器；
        - 下一次成功完成：清除该任务的历史条幅并写回配置。
        """
        # 任务已执行过（无论结果），清除"立即执行"标记
        task.force_execute_now = False
        # 任务结束（完成/停止/超时），交还超时监视器
        self.executor.finish_task(task)
        # M-22：运行中重新启用的任务，等 worker ack 后再清理旧条幅（不提前改 RUNNING）
        try:
            am = getattr(self, "activation_manager", None)
            consume = getattr(am, "consume_pending_enable_clear", None)
            if callable(consume) and consume(task.task_name):
                self.task_failure_store.clear(task.task_name)
        except Exception as e:
            self.logger.warning("worker ack 后清理延迟条幅失败: %s", e)

        if not self.running:
            self.logger.debug(f"调度器已停止，忽略任务 {task.task_name} 的完成信号")
            return

        # 卡死停止且配置了结束关闭：登记意图，等恢复最终结果再决定是否关闭。
        self._note_stuck_close_intent(task)

        # v0.18：先按失败分级处置（关闭任务 / 请求停调度器），再走原有收尾流程
        self._handle_task_failure(task)

        # 任务下一次成功完成：清除该任务的历史错误条幅（持久化写回 Config）。
        # 只认显式成功结果；窗口截止/被停止等中性结果不清除。
        try:
            if (str(getattr(task, "last_execute_outcome", "") or "") == "完成"
                    and not getattr(task, "last_failure", None)):
                if self.task_failure_store.clear(task.task_name):
                    self.logger.info(
                        "[%s] 已成功完成，清除该任务的历史错误条幅",
                        task.task_name)
        except Exception as e:
            self.logger.warning("成功完成后清除历史错误条幅失败（忽略）: %s", e)

        # 预设队列：把当前运行条目落为 done/failed（失败按任务名本轮关闭）
        if getattr(self, "run_once", False):
            try:
                self.preset_runner.on_task_finished(task)
            except Exception as e:
                self.logger.warning("更新预设队列完成状态失败: %s", e)

        # 记一次“已执行完任务”，供账号配置模式的告一段落通知判定使用
        self._completed_count += 1

        # 更新队列状态：失败任务保持 FAILED（scan 必须继续跳过），其余回等待。
        if getattr(task, "status", None) is TaskStatus.FAILED:
            self._sync_task_state(task)
        else:
            self._update_task_status(task.task_name, 2)

        # 临时任务执行完自动关闭（临时预设不持久化启用状态，避免污染预设文件）
        if getattr(task, "is_temp", False):
            if self.config.config_type != "临时":
                self.config.set_task_base_config(task.task_name, "是否启用", False)

        self.logger.info(
            f"[{task.task_name}]-[{getattr(task, 'base_priority', '-')}] "
            f"移出执行队列，进入等待队列")

        if self.on_task_state_change:
            self.on_task_state_change({
                "name": task.task_name,
                "status": int(getattr(task, "status", TaskStatus.WAITING)),
                "status_name": getattr(getattr(task, "status", None), "name", "").lower(),
                "action": "complete",
                "error": getattr(task, "last_execute_error", None),
            })

        # 标记最后运行时间
        task.last_run_time = datetime.now(ZoneInfo("Asia/Shanghai"))
        # 跨任务临时启用的任务：结束后恢复其激活前状态（原本未激活 → 恢复未激活）
        self._restore_temp_activation(task)
        # 任务级结束后关闭：先记录目标完成，再处理待激活任务
        getattr(self, "_delayed_activation_tasks", set()).discard(task.task_name)
        self._notify_task_finished_for_finish(task.task_name)
        # 处理其他任务登记的待激活任务（当前任务已结束，激活并立即执行）
        activated = self._process_pending_activations() or set()
        self._resolve_task_finish_action(activated)
        action = getattr(self, "_task_finish_action", None)
        if action is not None and action.ready:
            self._begin_task_finish_close()
            self._push_snapshot()
            return
        # 空闲通知判定放在激活回调之后：被激活任务此刻已进入就绪/执行队列，
        # 避免"就绪队列刚空就发通知、下一刻又被替补任务填上"的误报
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        self._notify_account_idle(now)
        self._maybe_finish_account_run(now)
        # 推送完整状态快照（任务回到等待态）
        self._push_snapshot()

    # ================================================================
    # v0.18：错误分级处置（任务级 → 关任务；框架级 → 停调度器）
    # ================================================================

    def _handle_task_failure(self, task) -> None:
        """按 `task.last_failure` 的级别分流处置（无失败则什么都不做）。"""
        failure = getattr(task, "last_failure", None)
        if not failure:
            return
        if getattr(self, "run_once", False):
            # 预设模式（D4）：任何任务/框架级失败都只关闭当前任务、记任务条幅，
            # 继续执行下一个队列条目；不因单任务异常停止整轮预设。
            if failure.get("scope", "") == "framework":
                self.logger.error(
                    "[%s] 预设模式将框架级错误按任务失败处理并继续下一项: %s",
                    task.task_name, failure.get("reason", ""))
            self._close_failed_task(task, failure)
            return
        scope = failure.get("scope", "")
        if scope == "framework":
            self._record_framework_failure(task, failure)
        elif scope in ("task", "render"):
            self._close_failed_task(task, failure)

    def _close_failed_task(self, task, failure: dict) -> None:
        """任务级失败：本次运行内关闭该任务（内存标记，不写 `是否启用`）。"""
        if hasattr(task, "mark_failed"):
            task.mark_failed(failure, failure.get("reason", ""))
        entry = self.task_failure_store.record_task(
            task.task_name, failure.get("kind", ""), failure.get("label", ""),
            failure.get("reason", ""), failure.get("detail", ""))
        self.logger.error(
            "✖ 任务已关闭（本次运行）：%s | 类别=%s | 累计=%d 次 | 原因=%s",
            task.task_name, entry["label"], entry["count"], entry["reason"])
        self._system_sample(f"task-fail:{task.task_name}")
        self._sync_task_state(task)
        # 预设模式：不从保存队列删除失败任务、不写 是否启用；本轮同名后续条目
        # 由 PresetRunner 在轮到它们时跳过，下次运行完整重试。

    def _record_framework_failure(self, task, failure: dict) -> None:
        """框架级失败：系统条幅 + 桌面通知 + 请求停止调度器（不自动重启）。"""
        if hasattr(task, "mark_failed"):
            task.mark_failed(failure, failure.get("reason", ""))
        self._sync_task_state(task)
        entry = self.task_failure_store.record_system(
            failure.get("kind", ""), failure.get("label", ""),
            failure.get("reason", ""), failure.get("detail", ""))
        self.logger.error(
            "✖ 框架级错误，调度器即将停止：%s | 原因=%s",
            entry["label"], entry["reason"])
        self._system_sample("framework-fail")
        try:
            self._notify_user(
                "Xuan 已停止调度器",
                f"{entry['label']}：{str(failure.get('reason', ''))[:180]}")
        except Exception as e:
            self.logger.warning("框架级错误通知发送失败: %s", e)
        self.request_stop(f"框架级错误：{entry['label']}")
        self._push_snapshot()

    # ----------------------------------------------------------------
    # 停止完成事件（正式 API）
    # ----------------------------------------------------------------

    def _cleanup_after_runtime_death(self, error: str = "") -> str:
        """M-09：扫描循环/后台线程致命退出后的统一幂等清理入口。"""
        seq = None
        try:
            seq = self.stop_sequence
        except Exception:
            seq = None
        cleanup = getattr(seq, "cleanup_after_error", None)
        if callable(cleanup):
            try:
                result = cleanup(error or "运行循环异常退出")
                return "" if result is None else str(result)
            except Exception as e:
                self.logger.error("异常退出统一清理失败: %s", e, exc_info=True)
                try:
                    self._mark_stop_done(f"异常清理失败: {e}")
                except Exception:
                    pass
                return str(e)
        try:
            self._release_device()
        except Exception as e:
            self.logger.error("异常退出释放设备失败: %s", e, exc_info=True)
        try:
            self._mark_stop_done(error if not callable(cleanup) else "")
        except Exception:
            pass
        return ""

    def _reset_stop_done(self) -> None:
        """开始新一轮停止周期：清空完成事件与错误。"""
        with self._lock:
            self._stop_done_error = ""
            event = getattr(self, "_stop_done_event", None)
            if event is not None:
                event.clear()

    def _mark_stop_done(self, error: str = "") -> None:
        """停止真正收尾完成：记录错误并唤醒所有 wait_stop_done() 等待者。"""
        with self._lock:
            self._stop_done_error = str(error or "")
            event = getattr(self, "_stop_done_event", None)
            if event is not None:
                event.set()

    def wait_stop_done(self) -> bool:
        """等待停止流程真正收尾（设备释放/残留清理完成），返回是否正常停止。

        与 ``running`` 的区别：``running`` 在进入 ``STOPPING`` 时就已经是 False，
        不能代表 stop() 的清理工作完成。本方法只应在调用 ``request_stop()`` 之后
        使用；不设 wall-clock 超时，由停止流程的完成/失败事件唤醒。

        Returns:
            True=正常完成；False=停止过程中出现异常（错误见日志/stop_error）。
        """
        event = getattr(self, "_stop_done_event", None)
        if event is None:
            # object.__new__ 测试桩/旧实例兼容：没有事件时退回 running 语义
            return not bool(getattr(self, "running", False))
        event.wait()
        return not bool(getattr(self, "_stop_done_error", ""))

    def request_stop(self, reason: str) -> None:
        """请求停止调度器（非阻塞）。

        `stop()` 会 join 任务线程，在任务/救援线程里直接调会等自己；因此这里只置标记，
        由扫描线程在下一轮 `scan()` 开头消费并真正 `stop()`。
        同时清零 ``stop_done`` 事件，供 ``wait_stop_done()`` 等待真正收尾。
        """
        if reason != TASK_FINISH_STOP_REASON:
            self._cancel_task_finish_action(reason or "调度器停止")
            if self._on_recovery_failed_stop_requested(reason):
                pass
            else:
                self._clear_recovery_close_intent(reason or "调度器停止")
        with self._lock:
            self._framework_stop_reason = str(reason or "框架级错误")
        self._reset_stop_done()
        self.logger.warning("已请求停止调度器：%s", reason)

    def _take_framework_stop_request(self) -> str:
        """取走框架级停止请求（返回空串表示没有请求）。"""
        with self._lock:
            reason = getattr(self, "_framework_stop_reason", "")
            self._framework_stop_reason = ""
        return reason


    def dismiss_task_failure(self, key: str) -> dict:
        """用户点条幅「关闭」：移除单条并推送快照。"""
        removed = self.task_failure_store.dismiss(key)
        self._push_snapshot()
        return {"ok": removed, "alerts": self.task_failure_store.snapshot()}

    def task_failures(self) -> list[dict]:
        """当前错误条目（供 API 兜底读取；前端以快照为准）。"""
        return self.task_failure_store.snapshot()


    def _note_ocr_running(self, running: bool) -> None:
        """把"本配置是否在跑"登记到 OCR 资源生命周期（用于零活跃判定）。"""
        try:
            from backend.runtime import ocr_runtime
            config_id = self.config.config_path.stem
            ocr_runtime.note_scheduler(config_id, bool(running))
            if running:
                ocr_runtime.acquire(f"sched:{config_id}")
            else:
                ocr_runtime.release(f"sched:{config_id}")
        except Exception as e:
            self.logger.debug("登记 OCR 资源占用失败（忽略）: %s", e)

    def _prewarm_ocr_worker(self) -> None:
        """后台预热 OCR 子进程（不阻塞启动；失败由客户端 S2 计数处理）。"""
        try:
            from backend.runtime import ocr_worker_client as ocr_client
            client = ocr_client.get_ocr_client()
            threading.Thread(target=client.ensure_started,
                             name="ocr-worker-prewarm", daemon=True).start()
        except Exception as e:
            self.logger.debug("预热 OCR 子进程失败（忽略）: %s", e)

    def _maybe_release_ocr(self, reason: str) -> None:
        """尝试释放 OCR 资源（宽限期内会跳过，由周期采样再次尝试）。"""
        try:
            from backend.runtime import ocr_runtime
            result = ocr_runtime.maybe_release(reason)
            if not result.get("released"):
                self.logger.debug("OCR 资源暂不释放（%s，原因=%s）",
                                  reason, result.get("why", "-"))
        except Exception as e:
            self.logger.debug("释放 OCR 资源失败（忽略）: %s", e)

    def _mark_active_config(self) -> None:
        """把本配置标记为"活跃配置"（System.log 只写它一份）。

        同一行采样写进 N 个用户目录曾是纯重复写盘（6 配置 = 6 倍）；没有活跃配置时
        SystemMonitor 会退回"写全部已注册配置"，所以这里失败也不影响既有行为。
        """
        try:
            from backend.services.system_monitor import get_system_monitor
            get_system_monitor().set_active(self.config.config_path.stem)
        except Exception as e:
            self.logger.debug("标记活跃配置失败（忽略）: %s", e)

    def _system_sample(self, tag: str) -> None:
        """落一条系统资源快照（监控失败绝不影响调度/任务）。"""
        try:
            from backend.services.system_monitor import get_system_monitor
            get_system_monitor().sample(tag)
        except Exception as e:
            self.logger.debug("系统资源快照失败（%s）: %s", tag, e)

    def _on_task_activate_request(self, task_name: str,
                                  next_execute_time=None):
        """其他任务请求激活指定任务——实现见 ActivationManager"""
        return self.activation_manager.on_task_activate_request(
            task_name, next_execute_time)

    def _schedule_task_activation(self, task_name: str, next_execute_time) -> None:
        """指定被激活任务的下次执行时间——实现见 ActivationManager"""
        if getattr(self, "run_once", False):
            self.logger.info(
                "[预设模式] 忽略延迟激活请求: %s（预设不写入/不依赖下次执行时间）",
                task_name)
            return
        self._delayed_activation_tasks.add(str(task_name))
        return self.activation_manager.schedule_task_activation(
            task_name, next_execute_time)

    def _process_pending_activations(self):
        """任务结束回调中处理待激活列表——实现见 ActivationManager"""
        return self.activation_manager.process_pending_activations()

    def _skip_expired_activation(self, task, now: datetime) -> bool:
        """跨任务"立即激活"前的窗口守卫——实现见 ActivationManager"""
        return self.activation_manager.skip_expired_activation(task, now)

    # ================================================================
    # 超时监视器：告警信号处理（实现见 services/scheduler/freeze_handler.py）
    # ================================================================

    def _on_watchdog_freeze(self, event):
        """超时监视器告警回调（转独立线程处理）——实现见 FreezeIncidentHandler"""
        return self.freeze_handler.on_watchdog_freeze(event)

    def _process_freeze_event(self, event):
        """处理卡死事件（脱困 → 重启游戏 → 启停模拟器 → 通知）——见 RecoveryController"""
        return self.freeze_handler.process_freeze_event(event)

    # ================================================================
    # v0.18：恢复流程门闩（恢复期间不启动新任务）
    # ================================================================

    def begin_recovery(self) -> bool:
        """尝试进入"恢复中"状态；已有恢复流程在执行时返回 False。"""
        with self._lock:
            if self._recovery_in_progress:
                return False
            self._recovery_in_progress = True
            return True

    def end_recovery(self) -> None:
        with self._lock:
            self._recovery_in_progress = False

    @property
    def recovery_in_progress(self) -> bool:
        with self._lock:
            return self._recovery_in_progress
