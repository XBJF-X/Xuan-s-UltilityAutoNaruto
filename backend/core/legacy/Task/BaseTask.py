import datetime
import functools
import json
import logging
import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from enum import IntEnum
from logging import Logger
from pathlib import Path
from typing import Callable, List, Tuple
from zoneinfo import ZoneInfo

from backend.utils import get_real_path
from backend.core.legacy.Exceptions import (
    SceneUnrenderableError,
    StepFailedError,
    TimeOutDeadLineError,
    TimeOutMaxDurationError,
    Stop,
    TaskCompleted,
    TaskError,
    TaskExecutionError,
    TooEarlyToRun,
    TransitionFailedError,
    STUCK_STOP_REASONS,
)
from backend.core.task_failure import build_failure_model
from backend.core.task_state import TaskRuntimeState, TaskStatus
from backend.core.legacy.Operationer import Operationer
from backend.core.legacy.Task.default_transitions import DefaultTransitionHandlers
from backend.core.legacy.Task.schedule import Daily, Schedule, ScheduleContext
# 再导出：40+ 个任务模块仍写 `from ...Task.BaseTask import TransitionOn`（下沉到
# transition_registry 以免 default_transitions 与本模块循环导入），故此处保留该名字。
from backend.core.legacy.Task.transition_registry import TransitionOn  # noqa: F401
from backend.core.scheduler.runtime import RuntimeContext


# --------------------------------------------------------------------------- #
#                 执行日志 / 错误截图的公共常量与格式化助手（模块级）              #
# --------------------------------------------------------------------------- #
# 错误自动截图的原因标记：写入截图文件名，便于区分错误类型（也是反馈打包的筛选依据）。
# 取值沿用历史约定，避免既有截图命名规则失效。
SCREENSHOT_REASON_STEP_FAILED = "StepFailedError"
SCREENSHOT_REASON_DEADLINE = "TimeOutDeadLineError"
SCREENSHOT_REASON_MAX_DURATION = "TimeOutMaxDurationError"
SCREENSHOT_REASON_UNKNOWN = "UnknownError"
SCREENSHOT_REASON_UNREGISTERED_SCENE = "UnregisteredSceneForceReturn"
# 待跳转目标连续多次未推进（跳转函数不改变画面 / 目标在当前画面不可达）
SCREENSHOT_REASON_JUMP_STALLED = "JumpStalled"


def _format_duration(seconds: float) -> str:
    """秒数 → 日志用可读时长（12.3s / 10m00s / 1h05m）。"""
    if seconds < 60:
        return f"{seconds:.1f}s"
    if seconds < 3600:
        return f"{int(seconds // 60)}m{int(seconds % 60):02d}s"
    return f"{int(seconds // 3600)}h{int(seconds % 3600 // 60):02d}m"


def _format_datetime(dt: datetime.datetime) -> str:
    """时间 → 日志统一格式（与配置中"下次执行时间"的可读形式一致）。"""
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _format_exception(e: BaseException) -> str:
    """异常 →"类型: 消息"（无消息时只留类型），便于日志检索定位。"""
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


class TaskType(IntEnum):
    """任务类型枚举（「临时」类别已取消，改为每个任务独立的「是否临时」布尔属性）"""
    DAILY = 0
    WEEKLY = 1
    MONTHLY = 2
    PERIODIC = 3
    ACTIVITY = 4


def handle_transition_exceptions(func):
    """transition 装饰器：输出本轮 transition 的返回位置（DEBUG），便于定位步骤。

    返回位置由 ``BaseTask._record_transition_source`` 在调用场景处理函数时静态取得；
    不再使用 ``sys.settrace`` 全程跟踪——旧实现会为整个任务执行线程开启 tracing，
    开销大，且记录的是"最后一条 return 事件"，位置并不精确。
    """

    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        self.transition_return = ""
        result = func(self, *args, **kwargs)
        if self.transition_return:
            # 注意：**不在生成处限流**——文件 handler 必须保留全部 DEBUG（含重复）；
            # 面板侧的降噪在 WS 出口做（见 backend/api/ws.py::_should_mirror）
            self.logger.debug(f"transition 返回位置: {self.transition_return}")
        return result

    return wrapper


def handle_task_exceptions(func):
    """任务执行装饰器：统一"开始 → 分级处理 → 结束汇总"的执行日志与收尾动作。

    每次执行固定输出：一行开始摘要（INFO）→ 按需的分支日志 → 一行结束汇总（INFO）。

    v0.18 起**取消冷却重试**，异常按"谁的责任"分两级（实现见 `core/task_failure.py`）：

    - **任务级**（`StepFailedError` 及子类 / `TimeOutMaxDurationError` /
      处理函数里的未知异常 `TaskExecutionError` / `SceneUnrenderableError` 兜底）：
      错误截图 + 清理 + 写 `last_failure`，**不重排期**；由调度器关闭该任务
      （本次运行内存标记）+ 总览条幅。
    - **框架级**（`TransitionFailedError` / 处理函数之外逃出的未捕获异常）：
      错误截图 + 清理 + 写 `last_failure`；由调度器停止调度器 + 系统条幅 + 通知。
    - **流程控制**（`TaskCompleted` / `TooEarlyToRun` / `TimeOutDeadLineError` / `Stop`）：
      不是错误，按原逻辑排期/清理。

    场景处理函数的返回值约定（见 `BaseTask.declare_next_scene`）：

    - 返回 ``True`` 或抛 ``TaskCompleted`` → **任务完成**；
    - 返回**场景名字符串** → 声明落点（``operationer.next_scene``），本轮**不算完成**，
      下一轮由 `_pending_jump_path` 做"到达即清空 / 未到达按图纠偏 / 连续跳不动则放弃"；
    - 返回 ``False`` / ``None`` → 继续循环（旧行为，逐字不变）。
    """

    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        started_at = time.perf_counter()
        self._reset_execute_log_state()
        self.logger.info(self._describe_execute_start())
        self._log_execute_context()
        # 新一轮执行：只清上一轮失败事实，不能把 status 从 RUNNING 重置回 WAITING，
        # 否则扫描循环会误判“没有正在执行的任务”并对同一任务反复拉起线程。
        self.clear_failure()
        # 失败事实由 _runtime_state 持有；last_* 仅只读投影。
        before_next_execute_ts = self.config.get_task_base_config(
            self.task_name, "下次执行时间")
        reason, detail = "结束", ""
        try:
            func(self, *args, **kwargs)
        except TaskCompleted as e:
            reason = "完成"
            # 完成消息可能带业务说明（如"组织争霸任务暂未实现"），需保留到汇总日志
            if str(e) and str(e) != "任务执行完成":
                detail = str(e)
            self._cleanup_on_complete()
            after_next_execute_ts = self.config.get_task_base_config(
                self.task_name, "下次执行时间")
            if after_next_execute_ts == before_next_execute_ts:
                self.schedule_next_on_complete()
            if getattr(self, "is_temp", False):
                # 临时任务不持久化启用状态，避免污染预设文件
                if self.config.config_type != "临时":
                    self.config.set_task_base_config(self.task_name, "是否启用", False)
        except TooEarlyToRun as e:
            reason = "未到执行时间"
            detail = str(e) or "任务当前时间不在任何可执行窗口内"
            self._cleanup_on_too_early()
            self.schedule_next_on_too_early()
        except StepFailedError as e:
            # 任务级：元素/配置缺失、OCR 失败等 —— 关闭任务（由调度器执行）
            reason = "任务失败"
            self.mark_execute_error(str(e))
            self._record_failure(e)
            self._log_execute_error(
                "任务执行失败", e,
                self._auto_screenshot(SCREENSHOT_REASON_STEP_FAILED))
            self._cleanup_on_error()
        except TimeOutMaxDurationError as e:
            # 任务级：执行超时 —— 关闭任务（下次大概率还是超时）
            reason = "执行超时"
            self.mark_execute_error(str(e))
            self._record_failure(e)
            max_duration = _format_duration(self.task_max_duration.total_seconds())
            self._log_clicker_snapshot("执行超时")
            self._log_execute_error(
                f"执行超时（超过最长执行时长 {max_duration}）", e,
                self._auto_screenshot(SCREENSHOT_REASON_MAX_DURATION))
            self._cleanup_on_error()
        except TaskExecutionError as e:
            # 任务级：处理函数里抛出的 KeyError/TypeError 等（任务代码问题）
            reason = "任务代码异常"
            self.mark_execute_error(str(e))
            self._record_failure(e)
            self._log_execute_error(
                "任务代码异常", e,
                self._auto_screenshot(SCREENSHOT_REASON_UNKNOWN),
                with_traceback=True)
            self._cleanup_on_error()
        except SceneUnrenderableError as e:
            # 兜底（正常由 _execute 捕获并重启游戏后继续）：真漏到这里按任务级关闭
            reason = "界面渲染异常"
            self.mark_execute_error(str(e))
            self._record_failure(e)
            self._log_execute_error(
                "界面渲染异常", e,
                self._auto_screenshot(SCREENSHOT_REASON_UNKNOWN))
            self._cleanup_on_error()
        except TransitionFailedError as e:
            # 框架级：跳转失败（场景图/路由假设被破坏）
            reason = "框架错误"
            self.mark_execute_error(str(e))
            self._record_failure(e)
            self._log_execute_error(
                "框架错误（跳转失败）", e,
                self._auto_screenshot(SCREENSHOT_REASON_UNKNOWN))
            self._cleanup_on_error()
        except Stop:
            reason = "被停止"
            self._log_clicker_snapshot(
                f"停止任务({getattr(self, 'stop_reason', '') or 'stop'})")
            if getattr(self, "stop_reason", "") in STUCK_STOP_REASONS:
                # 过渡保护（P3 由 recovery 门闩取代）：卡死停止后避让 60s，
                # 避免救援线程还在操作设备时任务被扫描立刻重跑。
                reason = "卡死停止"
                self.logger.warning("收到卡死类停止请求，60s 后再允许重跑（恢复流程接管）")
                self._cleanup_on_stop()
                self.schedule_next_with_delay(timedelta(seconds=60))
            else:
                self.logger.warning(
                    "收到停止请求，正在清理（被抢占/被停止的任务按原下次执行时间继续）")
                self._cleanup_on_stop()
        except TimeOutDeadLineError as e:
            reason = "窗口超时"
            self.mark_execute_error(str(e))
            self._log_execute_error(
                "窗口超时（已到达可执行窗口截止时间）", e,
                self._auto_screenshot(SCREENSHOT_REASON_DEADLINE))
            if getattr(self, "_deadline_on_entry", False):
                self.logger.info(
                    "任务进入时已过可执行窗口截止时间，本次未执行任何步骤，"
                    "不触发结束后关闭模拟器/调度器")
            self._cleanup_on_timeout()
            self.schedule_next_on_timeout_deadline()
        except Exception as e:
            # 框架级：处理函数之外逃出的未捕获异常
            reason = "未捕获异常"
            self.mark_execute_error(str(e))
            self._record_failure(e)
            self._log_execute_error(
                "未捕获异常", e,
                self._auto_screenshot(SCREENSHOT_REASON_UNKNOWN),
                with_traceback=True)
            self._cleanup_on_error()
        finally:
            try:
                self.bool_click = False
                # 本轮结果显式暴露给调度器（成功完成才清除该任务的历史错误条幅）：
                # 不能用 last_failure is None 推断，窗口截止/停止同样不是失败。
                self.last_execute_outcome = str(reason or "")
                self.logger.debug("任务结束回调执行")
                self.callback(self)
            except Exception as e:
                self.logger.error(f"✖ 调度回调失败: {_format_exception(e)}",
                                  exc_info=True)
            self.logger.info(
                self._describe_execute_summary(reason, started_at, detail))

    return wrapper


class BaseTask(DefaultTransitionHandlers):
    """任务基类：继承 ``DefaultTransitionHandlers``，从而带上内置公共弹窗/独立场景处理函数。

    ``transition_func``（场景名 → 处理函数）由 ``DefaultTransitionHandlers`` 的
    ``@TransitionOn`` 描述符在类创建时填充；实例侧 ``__init__`` 仍按 MRO 合并，
    子类同名场景覆盖默认实现。
    """

    transition_return: str = ""
    """最近一次 transition 内场景处理函数的源码位置（file:line），用于调试与错误定位"""
    source_scene: str | None = None
    """任务的初始场景，需要先寻路到此处才能正式开始执行任务"""

    base_priority: int
    """基础优先级，数值越小优先级越高"""
    click_priority: int
    """执行连点时的优先级，数值越小优先级越高"""

    schedule: Schedule = Daily()
    """任务的声明式时间排期（可执行窗口 + 周期）。

    新任务只需改这一行，例如 ``schedule = Weekly(Weekday.MON)``；
    框架据它计算窗口与"下次执行时间"，无需再写窗口/周期方法。
    窗口依赖任务参数时用 ``Custom``（bind 后经 ScheduleContext 实时读配置）。
    """

    ignore_time_window: bool = False
    """是否忽略可执行窗口校验（预设顺序执行等场景由调度器置 True；任务自身一般不用）"""

    task_max_duration: timedelta = timedelta(minutes=10)
    """任务最长执行时间（无DDL的情况下生效）"""

    tz_info = ZoneInfo("Asia/Shanghai")

    UNREGISTER_SCENE_MAX_TIME = 15
    """识别不到注册场景（且不在转移图上）时，等待多久才强制回 source_scene。"""

    graph_known_scene_immediate_return = True
    """「场景图已知、但本任务没写处理函数」的画面是否**立刻**按图回源（默认开启）。

    这类画面是「公共中转页」（如点 X 之后落到的「组织」、「主场景」等），不是真不认识的
    画面。旧实现与"真未知画面"共用 ``UNREGISTER_SCENE_MAX_TIME``，于是每轮都要白等 15s
    再走一次多跳回源（2026-09-16 叛忍来袭日志：每轮 ~26s，连续循环 3 轮 ≈ 105s）。

    置 False 可回到旧语义（等满 ``UNREGISTER_SCENE_MAX_TIME`` 再回源）；
    任务若担心"加载画面被误判成已知场景"，可提高 ``graph_known_scene_confirm_frames``。
    """

    graph_known_scene_confirm_frames = 2
    """图内已知但未注册的画面需**连续确认**多少帧才触发立刻回源（默认 2）。

    单帧误判（加载/过场被识别成某个已知场景）不会立刻触发回源；填 1 = 首帧即回源。
    """

    unknown_scene_retreat_seconds = 1.0
    """未注册场景分支的循环退避秒数（默认 1s，0 = 不等待＝旧行为）。

    旧实现走"未注册场景"处理函数时不做任何等待，而默认处理函数立即返回 False →
    每轮都是"截图 + 识别 + 心跳"的高速空转（2026-09-16 日志一秒内 20+ 轮）。
    """

    JUMP_STALL_LIMIT = 3
    """同一「场景→目标」连续跳转的次数上限（超过即判定跳转未生效）。

    next_scene 只在「识别到的场景 == next_scene」时才被清除，一旦目标在实际画面上
    永远不可达（跳转函数是空操作，或当前画面下根本没有可走通的路径），任务每轮都在
    「跳一次 → 回到原画面 → 再跳一次」里空转，其场景处理函数会被永久抢占。
    超过该上限后框架放弃该目标（清空 next_scene + WARNING + 错误截图），把控制权
    交回当前场景的处理函数。逐跳推进的正常寻路（场景名会变化）不受影响。
    """

    def __init__(self, ctx: "RuntimeContext"):
        """构造注入收敛为单个 RuntimeContext（中间派重构）。

        任务派生类无需重写 __init__：调度器组装 RuntimeContext 后传入，
        内部仍以 self.xxx 访问各依赖，保持与旧版任务代码兼容。
        """
        task_name = ctx.task_name
        config = ctx.config
        transition_manager = ctx.transition_manager
        operationer = ctx.operationer
        activate_another_task_func = ctx.activate_another_task_func
        callback = ctx.callback
        parent_logger = ctx.parent_logger
        request_task_finish_func = getattr(ctx, "request_task_finish_func", None)
        notify_task_notice_func = getattr(ctx, "notify_task_notice_func", None)

        # 任务信息
        self.create_time = datetime.datetime.now(self.tz_info)
        self.last_run_time = datetime.datetime.now(self.tz_info)
        # v0.19/E5：任务状态唯一源（TaskStatus 枚举 + 失败详情）。
        self._runtime_state = TaskRuntimeState()
        self.config = config
        self._execution_thread = None
        #: 本次运行的独立取消令牌（TaskExecutor 注入；旧直接 run() 路径为 None）
        self._run_token = None
        self.task_name = task_name
        self.logger: Logger = parent_logger.getChild(self.task_name)
        self.base_priority = config.get_task_base_config(
            self.task_name, "基础优先级")
        self.click_priority = config.get_task_base_config(
            self.task_name, "连点优先级")

        self.task_type = TaskType(
            config.get_task_base_config(self.task_name, "类型"))
        # 是否临时任务：启动时被禁用不自动执行，执行完后自动关闭，只允许立即执行或被其他任务激活
        self.is_temp = bool(
            config.get_task_base_config(self.task_name, "是否临时", False))

        self.bool_click = False
        # 本次运行是否"进入任务时窗口就已经截止"：
        # 用于区分「还没真正执行就被窗口拦住」与「执行中途到达 DDL」。
        # 前者不能触发任务级的“结束后关闭模拟器/调度器”，因为任务并未生效。
        self._deadline_on_entry = False
        self._window_check_round = 0
        # 立即执行标记：被请求"立即执行"后置 True，扫描选择时就绪队列中优先执行
        self.force_execute_now = False
        self.last_unregistered_scene_time = None
        # 「跳转未推进」计数（{key: (场景, 目标), count: 连续次数}），达上限即放弃该目标
        self._jump_stall = None
        # 失败事实统一存 TaskRuntimeState；last_execute_error/last_failure
        # 仅保留为只读投影（批次 E 删除）。
        # 停止原因（Exceptions.STOP_REASON_*）：卡死类停止由 recovery 流程接管，
        # Stop 分支只做清理（不再按原因重排期）
        self.stop_reason = ""
        # 本轮执行结果（完成/任务失败/窗口超时/被停止…），供调度器成功后清历史条幅
        self.last_execute_outcome = ""

        # 日志/渲染恢复的跨轮状态（批次 C2：从 __dict__ 动态属性提升为显式字段）
        self._logged_once_keys: set = set()
        self._last_logged_scene = None
        self._render_restarted = False
        self._graph_known_streak: dict | None = None

        # 超时监视器（由调度器在任务开始执行前注入，任务结束后收回）
        self.watchdog = None

        # 提前绑定声明式排期（注入 ScheduleContext，供需要读任务参数的自定义排期使用）
        self._bound_schedule: Schedule = self._bind_schedule()

        self.schedule_next_on_initialization()
        self.transition_func = {}
        for cls in reversed(self.__class__.mro()):
            if hasattr(cls, "transition_func"):
                self.transition_func.update(cls.transition_func)
        # for scene, func in self.transition_func.items():
        #     self.logger.debug(f"注册场景处理函数: {scene} -> {func.__qualname__}")

        self.transition_manager = transition_manager
        self.operationer:Operationer = operationer
        self.activate_another_task_func = activate_another_task_func
        self.request_task_finish_func = request_task_finish_func
        self.notify_task_notice_func = notify_task_notice_func
        self.callback = callback

    # ---- v0.19：任务状态（唯一源） ----

    def _ensure_runtime_state(self) -> TaskRuntimeState:
        """兼容 object.__new__ 构造的测试桩：首次访问时懒建状态对象。"""
        state = self.__dict__.get("_runtime_state")
        if state is None:
            state = TaskRuntimeState()
            self.__dict__["_runtime_state"] = state
        return state

    @property
    def status(self) -> TaskStatus:
        """任务生命周期状态（枚举，唯一写入口经 status）。"""
        return self._ensure_runtime_state().status

    @status.setter
    def status(self, value) -> None:
        state = self._ensure_runtime_state()
        status = TaskStatus.from_value(value)
        state.status = status
        if status is not TaskStatus.FAILED:
            state.failure = None
            state.last_error = ""

    @property
    def failed(self) -> bool:
        return self._ensure_runtime_state().status is TaskStatus.FAILED

    @property
    def battle_in_progress(self) -> bool:
        """是否正处于一场已开始但尚未出现整场结算的决斗中。

        由对局类任务的场景处理函数维护；调度器据此暂缓自动抢占，
        避免战斗进行中切走责任任务导致无人连点。
        """
        return bool(getattr(self, "_battle_in_progress", False))

    def mark_failed(self, failure=None, error: str = "") -> None:
        """记录任务失败（调度器关闭该任务的事实源）。"""
        self._ensure_runtime_state().mark_failed(failure, error)

    @property
    def last_execute_error(self):
        """兼容只读投影：来自 TaskRuntimeState.last_error。"""
        return self._ensure_runtime_state().last_error or None

    def mark_execute_error(self, error: str) -> None:
        """记录一次执行错误文本（不改变 FAILED 状态）。"""
        self._ensure_runtime_state().last_error = str(error or "")

    @property
    def last_failure(self) -> dict | None:
        """兼容只读投影：来自 TaskRuntimeState.failure。"""
        failure = self._ensure_runtime_state().failure
        if failure is None:
            return None
        return failure.as_dict() if hasattr(failure, "as_dict") else dict(failure)

    def reset_runtime_status(self, status: TaskStatus = TaskStatus.WAITING) -> None:
        self._ensure_runtime_state().reset(status)

    def reset_failed_for_retry(self) -> bool:
        """H-08：手动重试专用原子重置（FAILED → WAITING，清失败事实）。"""
        return self._ensure_runtime_state().retry_reset()

    def clear_failure(self) -> None:
        """清空失败事实（不动 status）。"""
        self._ensure_runtime_state().clear_failure()

    def __lt__(self, other):
        """
        任务比较规则：
        1. current_priority小的优先级更高
        2. 如果current_priority也相同，create_time小的优先级更高

        注意：由于堆是最小堆，我们需要让优先级高的任务"更小"
        """

        # 1. 比较当前优先级
        if self.current_priority != other.current_priority:
            # current_priority小的优先级更高，在最小堆中应该排在前面（值更小）
            return self.current_priority < other.current_priority

        # 2. 比较创建时间
        # create_time小的优先级更高，在最小堆中应该排在前面（值更小）
        return self.create_time < other.create_time

    def __repr__(self):
        info_text = (f"任务名称: {self.task_name},"
                     f"任务基础优先级:{self.base_priority},"
                     f"任务连点优先级:{self.click_priority},"
                     f"任务当前优先级:{self.current_priority},"
                     f"是否启用:{self.is_activated},"
                     f"任务状态:{self.status.name},"
                     f"下次执行时间:{self.next_execute_time}")
        return info_text

    def attach_watchdog(self, watchdog):
        """由调度器在任务开始执行前注入超时监视器"""
        self.watchdog = watchdog

    def detach_watchdog(self):
        """任务结束/被停止后由调度器收回超时监视器"""
        self.watchdog = None

    # ------------------------------------------------------------------ #
    #                        声明式排期（Schedule）                        #
    # ------------------------------------------------------------------ #
    def _build_schedule_context(self) -> ScheduleContext:
        """构造排期上下文：让自定义 Schedule 能读取任务参数与当前时间。"""
        return ScheduleContext(
            tz=self.tz_info,
            param=lambda task, name, default: self.config.get_task_exe_param(
                task, name, default),
            now=lambda: datetime.datetime.now(self.tz_info),
            last_run_time=lambda: getattr(self, "last_run_time", None),
        )

    @property
    def _schedule(self) -> Schedule:
        """本任务绑定后的排期（懒解析：未走 ``__init__`` 的对象也能安全使用）。"""
        bound = self.__dict__.get("_bound_schedule")
        if bound is None:
            bound = self._bind_schedule()
            self.__dict__["_bound_schedule"] = bound
        return bound

    def _bind_schedule(self) -> Schedule:
        """绑定本任务的排期：注入 ScheduleContext，使 Custom 排期能读取任务参数。"""
        return type(self).schedule.bind(self._build_schedule_context())

    @property
    def schedule_description(self) -> str:
        """当前排期的人类可读描述（日志 / 前端展示）。"""
        return self._schedule.describe()

    @property
    def is_activated(self):
        return self.config.get_task_base_config(self.task_name, "是否启用")

    @property
    def current_priority(self):
        """返回当前有效优先级（连点状态下连点优先级优先于基础优先级）"""
        return self.click_priority if self.bool_click else self.base_priority

    @property
    def next_execute_time(self):
        china_tz = self.tz_info
        next_exec_ts = self.config.get_task_base_config(
            self.task_name, "下次执行时间")
        if next_exec_ts == 0:
            # 若初始值为0，设置为当前中国时区时间
            return datetime.datetime.now(china_tz)
        else:
            # 从时间戳转换为datetime对象
            return datetime.datetime.fromtimestamp(next_exec_ts, tz=china_tz)

    # ------------------------------------------------------------------ #
    #                 执行日志（开始 / 结束 / 错误，统一出口）               #
    # ------------------------------------------------------------------ #
    def _reset_execute_log_state(self) -> None:
        """每次执行开始时清空"只记一次"的日志键与场景日志去重状态。"""
        logged = getattr(self, "_logged_once_keys", None)
        if logged is None:
            self._logged_once_keys = set()
        else:
            logged.clear()
        self._last_logged_scene = None
        self._clear_graph_known_streak()

    def _log_once(self, key: str, message: str,
                  level: int = logging.INFO) -> None:
        """同一任务执行周期内相同提示只输出一次（避免窗口类提示每轮刷屏）。"""
        logged = getattr(self, "_logged_once_keys", None)
        if logged is None:
            logged = self._logged_once_keys = set()
        if key in logged:
            return
        logged.add(key)
        self.logger.log(level, message)

    def _execute_trigger_reason(self) -> str:
        """执行触发方式："立即执行/被激活（跳过窗口校验）"、"预设顺序执行（跳过窗口校验）"或"正常排期"。"""
        if self._should_skip_window_check():
            return f"{self._skip_window_reason()}（跳过窗口校验）"
        return "正常排期"

    def _describe_execute_start(self) -> str:
        """执行开始摘要：触发方式 + 排期规则 + 最长执行时长（每次执行仅一行）。"""
        parts = [
            "▶ 开始执行",
            f"触发={self._execute_trigger_reason()}",
            f"排期={self.schedule_description}",
        ]
        if self.task_max_duration:
            parts.append("最长执行="
                         f"{_format_duration(self.task_max_duration.total_seconds())}")
        return " | ".join(parts)

    def _log_execute_context(self) -> None:
        """每次执行开始前打印任务执行参数/执行进度（DEBUG，便于排查分支与进度）。

        只打印任务参数与进度，不打印账号密码/PAT 等配置；配置缺失/旧式测试桩
        没有 ``get_task_config`` 时静默跳过，绝不因诊断日志影响任务执行。
        """
        getter = getattr(self.config, "get_task_config", None)
        if not callable(getter):
            return
        try:
            task_cfg = getter(self.task_name) or {}
            if not isinstance(task_cfg, dict):
                return
            raw_params = task_cfg.get("执行参数") or {}
            params = {}
            if isinstance(raw_params, dict):
                for key, spec in raw_params.items():
                    params[key] = (spec.get("当前值")
                                   if isinstance(spec, dict) else spec)
            raw_progress = task_cfg.get("执行进度") or {}
            progress = dict(raw_progress) if isinstance(raw_progress, dict) else {}
            self.logger.debug(
                "[执行上下文] 任务=%s | 执行参数=%s | 执行进度=%s",
                self.task_name,
                json.dumps(params, ensure_ascii=False, default=str),
                json.dumps(progress, ensure_ascii=False, default=str),
            )
        except Exception as e:
            # 诊断日志是"尽力而为"：读取失败不能影响任务执行
            self.logger.debug("读取任务执行上下文失败（忽略）: %s", e)

    def _describe_next_execute(self) -> str:
        """下次执行时间文本（仅用于日志；读取失败降级为"未知"，不影响调度）。"""
        try:
            return _format_datetime(self.next_execute_time)
        except Exception as e:
            return f"未知（{_format_exception(e)}）"

    def _describe_execute_summary(self, reason: str, started_at: float,
                                  detail: str = "") -> str:
        """执行结束摘要：结果 + 详情 + 耗时 + 下次执行时间（每次执行仅一行）。"""
        parts = ["■ 执行结束", f"结果={reason}"]
        if detail:
            parts.append(f"详情={detail}")
        parts.append(f"耗时={_format_duration(time.perf_counter() - started_at)}")
        parts.append(f"下次执行={self._describe_next_execute()}")
        return " | ".join(parts)

    def _record_failure(self, exc: BaseException) -> None:
        """把异常按"任务级/框架级"记到 ``last_failure``（调度器据此决定处置）。

        正常流程类异常（完成/未到时间/窗口结束/停止）不会被记录（build_failure 返回 None）。
        """
        failure = build_failure_model(exc, self.transition_return)
        if failure:
            self.mark_failed(failure, str(exc))

    def _log_execute_error(self, title: str, exc: BaseException,
                           screenshot_saved: bool = False, extra: str = "",
                           with_traceback: bool = False) -> None:
        """错误日志统一出口：``✖ 标题: 类型: 消息 | 位置=… | 错误截图=已保存 | 附加信息``。

        - 位置取自 ``transition_return``（本轮场景处理函数的源码位置），便于直接定位
          出错步骤；
        - with_traceback=True 用于未捕获异常 / 任务代码异常（TaskExecutionError 的
          __cause__ 是原始异常，traceback 里能看到真正出错的行）。
        """
        parts = [f"✖ {title}: {_format_exception(exc)}"]
        if self.transition_return:
            parts.append(f"位置={self.transition_return}")
        if screenshot_saved:
            parts.append("错误截图=已保存")
        if extra:
            parts.append(extra)
        self.logger.error(" | ".join(parts), exc_info=with_traceback)

    def _log_clicker_snapshot(self, stage: str) -> None:
        """在超时/停止等任务边界留下连点现场（旧测试替身无快照方法则跳过）。"""
        clicker = getattr(getattr(self, "operationer", None), "clicker", None)
        snapshot = getattr(clicker, "telemetry_snapshot", None)
        if not callable(snapshot):
            return
        scene = getattr(getattr(self.operationer, "current_scene", None), "name", "")
        try:
            data = snapshot(scene=str(scene or ""))
            self.logger.warning(
                "连点现场[%s] | %s", stage,
                json.dumps(data, ensure_ascii=False, sort_keys=True))
        except Exception as e:
            self.logger.debug("输出连点现场失败（忽略）: %s", e)

    def _on_match_finished(self) -> None:
        """整场 `决斗场-结算` 处理完后的任务钩子（默认无动作）。"""
        return None

    def _record_transition_source(self, func: Callable) -> str:
        """记录场景处理函数在源码中的位置（替代旧的 sys.settrace 方案，零运行时开销）。"""
        code = getattr(func, "__code__", None)
        if code is None:
            self.transition_return = getattr(func, "__qualname__", str(func))
            return self.transition_return
        path = Path(code.co_filename)
        try:
            path = path.relative_to(get_real_path())
        except ValueError:
            pass
        self.transition_return = f"{path}:{code.co_firstlineno}"
        return self.transition_return

    def run(self):
        """
        启动新线程执行execute避免阻塞进程
        """
        # 重置共享停止标志（旧路径兼容）。新路径的取消由 self._run_token 独立判断，
        # 因此"新任务 clear 掉共享 event"不会抹掉被抢占任务的停止请求。
        self.operationer.stop_event.clear()  # 重置停止标志
        # 保存线程对象以便后续停止
        self.last_run_time = datetime.datetime.now(self.tz_info)
        self.operationer.task_name=self.task_name
        self._execution_thread = threading.Thread(target=self._execute,
                                                  daemon=True)
        self._execution_thread.start()

    def stop(self, reason: str = ""):
        """发出停止请求（非阻塞）。

        ``reason`` 取 ``Exceptions.STOP_REASON_*``：卡死类停止（STUCK / FROZEN）只做
        原因标注，Stop 分支统一清理、不重排期；后续"继续还是升级"由调度器的
        recovery 流程接管（见 docs/v18开发计划.md §4）。
        """
        self.stop_reason = reason or ""
        self.logger.info(f"正在请求停止任务: {self.task_name}")
        token = getattr(self, "_run_token", None)
        if token is not None:
            token.cancel()
        self.operationer.stop_event.set()

    def _should_stop(self):
        """检查是否收到停止请求（per-run token 优先，兼容旧共享 event）。"""
        token = getattr(self, "_run_token", None)
        if token is not None and token.is_cancelled():
            return True
        return self.operationer.stop_event.is_set()

    # ------------------------------------------------------------------ #
    #          冷启动原语（重启游戏/模拟器期间冻结监视器，避免误判）          #
    # ------------------------------------------------------------------ #
    @contextmanager
    def expect_restart(self, reason: str = "restart", *,
                       hold_until_recognized: bool = True):
        """声明"接下来要重启游戏/模拟器"：期间冻结监视器。

        典型用法（游戏版本更新弹窗 → 点"重启游戏"）::

            with self.expect_restart("版本更新"):
                self.click_and_wait("重启游戏")

        为什么需要：重启期间画面会长时间不变、场景也可能识别不出来；不冻结就会被
        当成卡死再触发一轮恢复（甚至重启模拟器）。

        ``hold_until_recognized=True``（默认）：退出上下文**不立即解冻**，
        由看门狗在连续 2 帧**可操作场景**后解冻，或 ``T_SUSPEND_MAX=300s`` 兜底；
        版本更新/渲染异常重启必须保持冻结到真正回到可操作画面。
        ``False`` 保留旧的“退出即恢复”语义（仅兼容特殊场景/测试）。
        """
        self.suspend_watchdog(reason)
        try:
            yield
        finally:
            if not hold_until_recognized:
                self.resume_watchdog(reason)

    def suspend_watchdog(self, reason: str = "restart") -> None:
        """冻结监视器（无监视器/旧式实现时静默跳过，不影响任务）。"""
        suspend = getattr(self.watchdog, "suspend", None)
        if not callable(suspend):
            return
        try:
            suspend(reason)
        except Exception as e:
            self._log_once("watchdog-suspend-failed",
                           f"冻结超时监视器失败: {_format_exception(e)}",
                           logging.WARNING)

    def resume_watchdog(self, reason: str = "") -> None:
        """解冻监视器。"""
        resume = getattr(self.watchdog, "resume", None)
        if not callable(resume):
            return
        try:
            resume(reason)
        except Exception as e:
            self._log_once("watchdog-resume-failed",
                           f"解冻超时监视器失败: {_format_exception(e)}",
                           logging.WARNING)

    def wait_recognizable(self, timeout: float = 180.0) -> bool:
        """等待画面回到"可识别场景"（重启游戏后使用）；无监视器时返回 False。"""
        wait = getattr(self.watchdog, "wait_recognizable", None)
        if not callable(wait):
            return False
        try:
            return bool(wait(timeout))
        except Exception as e:
            self.logger.warning(f"等待可识别画面失败: {_format_exception(e)}")
            return False

    def _ensure_tz_aware(self, dt: datetime.datetime) -> datetime.datetime:
        """将datetime标准化为任务时区的有时区对象。"""
        if dt.tzinfo is None:
            return dt.replace(tzinfo=self.tz_info)
        return dt.astimezone(self.tz_info)

    def _check_window_invalid(self, dt: datetime.datetime, base: datetime.datetime|None=None) -> bool:
        """dt 是否**不在** base 所属周期的任一可执行窗口内（并集语义）。

        注：旧实现逐个窗口检查端点并"任一越界即判非法"，等价于要求 dt 落在所有窗口的
        交集里；对多窗口任务（如叛忍来袭）会误判，这里改为"命中任一窗口即合法"，
        与 ``_execute`` 的运行期判定保持一致。
        """
        dt = self._ensure_tz_aware(dt)
        base_dt = self._ensure_tz_aware(base) if base else self.last_run_time
        for start_dt, end_dt in self._get_execute_window(base_dt):
            if start_dt is not None:
                start_dt = self._ensure_tz_aware(start_dt)
            if end_dt is not None:
                end_dt = self._ensure_tz_aware(end_dt)
            if (start_dt is None or dt >= start_dt) and (end_dt is None or dt < end_dt):
                return False
        return True

    def _check_timeout(self, current_time: datetime.datetime) -> bool:
        """检查是否超过任务最大执行时间"""
        if self.task_max_duration:
            if current_time - self.last_run_time > self.task_max_duration:
                return True
        return False

    def _should_skip_window_check(self) -> bool:
        """是否跳过可执行窗口校验。

        显式意图优先：``force_execute_now``（用户点「执行」或被其它任务激活）与
        ``ignore_time_window``（临时预设顺序执行）都不受排期窗口限制，
        否则"立即执行"会被窗口压回起点、预设顺序执行会被窗口拦下。
        """
        return (bool(getattr(self, "force_execute_now", False))
                or bool(self.ignore_time_window))

    def _skip_window_reason(self) -> str:
        """跳过窗口校验的原因（写入日志）。"""
        if getattr(self, "force_execute_now", False):
            return "立即执行/被激活"
        return "预设顺序执行"

    def _check_execute_window(self, current_time: datetime.datetime) -> None:
        """校验 current_time 是否落在任一可执行窗口内。

        全部窗口都不满足时抛错（优先 DeadLine，其次 StartLine），与旧行为一致；
        至少一个窗口满足时只对其余不合规窗口记 warning。
        """
        windows = self._get_execute_window()
        valid_window_found = False
        too_early_windows: List[datetime.datetime] = []
        expired_windows: List[datetime.datetime] = []
        for start_dt, end_dt in windows:
            if start_dt:
                start_dt = self._ensure_tz_aware(start_dt)
            if end_dt:
                end_dt = self._ensure_tz_aware(end_dt)
            start_ok = (start_dt is None) or (current_time >= start_dt)
            end_ok = (end_dt is None) or (current_time < end_dt)
            if start_ok and end_ok:
                valid_window_found = True
            else:
                if start_dt and current_time < start_dt:
                    too_early_windows.append(start_dt)
                if end_dt and current_time >= end_dt:
                    expired_windows.append(end_dt)

        if valid_window_found:
            # 至少有一个窗口可执行 → 只警告其他不符合的窗口，不抛错。
            # 每次执行只提示一次：窗口校验在每轮循环都会跑，重复输出会刷屏
            for dt in too_early_windows:
                message = f"[StartLine]未到任务可执行时间:{_format_datetime(dt)}"
                self._log_once(f"window:{message}", message, logging.WARNING)
            for dt in expired_windows:
                message = f"[DeadLine]可执行窗口已过:{_format_datetime(dt)}"
                self._log_once(f"window:{message}", message, logging.WARNING)
            return
        # 所有窗口都不符合 → 抛出错误，尽量保留原有异常类型和信息
        if too_early_windows and not expired_windows:
            next_start = min(too_early_windows)
            raise TooEarlyToRun(
                f"[StartLine]未到任务可执行时间:{next_start.strftime('%Y-%m-%d %H:%M:%S')}")
        if expired_windows:
            last_deadline = max(expired_windows)
            raise TimeOutDeadLineError(
                f"[DeadLine]任务执行超时:{last_deadline.strftime('%Y-%m-%d %H:%M:%S')}")
        raise TooEarlyToRun("任务当前时间不在任何可执行窗口内")

    def probe_execute_window(
            self, now: datetime.datetime | None = None) -> tuple[bool, str]:
        """探测"现在是否处于可执行窗口内"，供跨任务"立即激活"前做守卫。

        返回 ``(是否可执行, 状态说明)``，状态取
        ``"窗口内" / "窗口已过期" / "窗口未开始" / "不限时间"``。

        与 `_check_execute_window` 的区别：窗口基准取 ``now``（缺省=此刻）而非
        ``last_run_time`` —— "激活时窗口是否可执行"必须看**当前周期**，用陈旧的
        ``last_run_time``（例如上一次执行在上周）会把窗口算成上一周期的，从而误判。

        注意"过期"判定**不能**只看"所有窗口的终点都早于 now"：像【叛忍来袭】这类
        多窗口排期（周三/周六触发窗口 + 下周三兜底），兜底窗口永远在未来，因此
        这里以"当前时刻是否落在任一窗口内"为准——不在窗口内（已过期或还没开始）
        就说明此刻激活只会空转（见 `SchedulerService._skip_expired_activation`）。
        """
        moment = (self._ensure_tz_aware(now) if now is not None
                  else datetime.datetime.now(self.tz_info))
        windows = list(self._get_execute_window(moment))
        if not windows or all(start is None and end is None
                              for start, end in windows):
            return True, "不限时间"
        if any((start is None or moment >= self._ensure_tz_aware(start))
               and (end is None or moment < self._ensure_tz_aware(end))
               for start, end in windows):
            return True, "窗口内"
        if all(end is None for _start, end in windows):
            return True, "不限时间"
        # 已有窗口结束（错过本周期这次机会）→ 过期；否则是还没到
        if any(end is not None and moment >= self._ensure_tz_aware(end)
               for _start, end in windows):
            return False, "窗口已过期"
        return False, "窗口未开始"

    @handle_task_exceptions
    def _execute(self):
        self.operationer.next_scene = self.source_scene
        # 每次执行重新开始：清空上一轮遗留的「跳转未推进」计数与渲染重启标记
        self._clear_jump_stall()
        self._render_restarted = False
        # 窗口校验轮次：第 1 轮就撞 DDL = 任务进入时已过期，不算真正执行过
        self._deadline_on_entry = False
        self._window_check_round = 0
        # 是否跳过窗口校验、排期规则已由"开始日志"统一输出，循环内不再重复
        while True:
            # 检查停止信号
            if self._should_stop():
                raise Stop("任务被停止")

            current_time = datetime.datetime.now(self.tz_info)
            if not self._should_skip_window_check():
                self._window_check_round += 1
                try:
                    self._check_execute_window(current_time)
                except TimeOutDeadLineError:
                    # 第 1 轮窗口校验就过期：任务在“进入阶段”就已被挡住，
                    # 本轮没有执行任何业务步骤；标记后由异常处理决定是否关闭。
                    if self._window_check_round == 1:
                        self._deadline_on_entry = True
                    raise
            if self._check_timeout(current_time):
                raise TimeOutMaxDurationError(
                    f"[MaxDuration]任务执行超时:{_format_datetime(current_time)}")
            # 清空上一轮的处理函数位置：出错时 _log_execute_error 只展示本轮位置
            self.transition_return = ""

            # 执行步骤转换：**只有返回 True（或抛 TaskCompleted）才算任务完成**；
            # 处理函数返回场景名字符串 = 声明落点（由 transition() 归一化，见 declare_next_scene）
            try:
                if self.transition() is True:
                    raise TaskCompleted("任务执行完成")
            except SceneUnrenderableError as e:
                # 忍界指引列表文字未渲染：本次运行第一次 → 重启游戏后继续；
                # 第二次 → 交给失败分级（任务级关闭 + 总览条幅）
                if not self._recover_render_anomaly(e):
                    raise

    def _recover_render_anomaly(self, exc: Exception) -> bool:
        """渲染异常的重启恢复：每次运行只允许重启游戏一次。

        Returns:
            True = 已重启并等待画面恢复，调用方继续循环；
            False = 本次运行已经重启过（或重启失败），应向上抛出、由失败分级关闭任务。
        """
        if getattr(self, "_render_restarted", False):
            self.logger.error(
                "✖ 本界面再次渲染异常（本次运行已重启过游戏），不再重试，按任务失败关闭")
            return False
        self._render_restarted = True
        self.logger.warning(
            f"检测到界面渲染异常，重启游戏后继续: {_format_exception(exc)}")
        try:
            with self.expect_restart("渲染异常"):
                self.operationer.app_restart()
        except Exception as e:
            self.logger.error(f"渲染异常后重启游戏失败: {_format_exception(e)}")
            return False
        self.wait_recognizable(180.0)
        return True

    @handle_transition_exceptions
    def transition(self):
        # 获取当前屏幕截图并识别场景
        screenshot = self.operationer.screen_cap()
        # hint=当前所在场景：启用「按转移图裁剪候选集」（只匹配入/出边邻居 + 弹窗，
        # 未命中会自动全量兜底，保证不漏判）；current_scene 由上一轮识别或
        # TransitionManager 跳转维护，取不到时退回 None（= 全量扫描）
        hint = getattr(self.operationer.current_scene, "name", None)
        scene = self.operationer.recognizer.scene(screenshot, bool_debug=False, hint=hint)

        # 确保待调用的场景名为str
        # 路由 = **本帧识别结果**（"看到什么画面就走哪个流程"）。
        # 注：2026-09-16 曾引入"识别结果多帧确认去抖"（scene_confirm_frames），2026-09-17 移除：
        # 去抖会让"路由场景"与 operationer.current_scene（本帧识别）不一致，而处理函数里的
        # click_and_wait / detect_element 只按 current_scene 解析元素 → 拿 A 场景的路由去
        # B 场景找元素，报 `StepFailedError: 元素 [X] 未定义`（消耗体力/情报站实机各中数次）。
        if isinstance(scene, str):
            scene_name = scene
        else:
            self.operationer.current_scene = scene
            scene_name = scene.name
        # 场景日志：切换场景时 INFO（用户关心流程走向），持续停留同一场景降为 DEBUG
        # （旧实现每轮循环都打 INFO，长时间任务会刷屏）
        if scene_name != getattr(self, "_last_logged_scene", None):
            self._last_logged_scene = scene_name
            self.logger.info(f"识别到场景: {scene_name}")
        else:
            # 同上：文件全量保留，面板侧由 WS 出口过滤/限流
            self.logger.debug(f"识别到场景: {scene_name}")
        # 向超时监视器上报当前场景（心跳）：v0.18 只用于"无法识别"计时，
        # 不再有场景停留/等待声明判定；上报失败只留 WARNING，不能影响任务执行。
        if self.watchdog is not None:
            try:
                self.watchdog.heartbeat(scene_name)
            except Exception as e:
                self._log_once(
                    "watchdog-heartbeat-failed",
                    "超时监视器心跳上报失败（无法识别判定可能滞后）: "
                    f"{_format_exception(e)}",
                    logging.WARNING)
        # 如果设置了next_scene，优先跳转；_pending_jump_path 内含「跳转未推进保护」——
        # 同一 (场景, 目标) 连续多次仍跳不动时会放弃该目标并把控制权交回场景处理函数
        if self._pending_jump_path(scene_name):
            return self.transition_manager.transition(self.operationer)

        if scene_name in self.transition_func:
            if self.last_unregistered_scene_time:
                self.last_unregistered_scene_time = None
            self._clear_graph_known_streak()
            func = self.transition_func[scene_name]
            # self.logger.debug(f"场景{scene_name}绑定的函数：{func.__qualname__}")
            # 记录处理函数源码位置（出错日志/调试日志据此定位步骤），异常也要记录
            try:
                result = func(self)
            except TaskError:
                raise
            except Exception as e:
                # 任务代码异常（KeyError/TypeError…）→ 任务级，避免误判成框架级
                raise TaskExecutionError(e) from e
            finally:
                self._record_transition_source(func)
            return self._normalize_handler_result(result)
        else:
            # 场景图里存在、只是本任务没写处理函数的「公共中转页」（如点 X 后落到的
            # 「组织」「主场景」）：立刻按图回源，不再白等 UNREGISTER_SCENE_MAX_TIME。
            if self._try_graph_known_return(scene_name):
                return self.transition_manager.transition(self.operationer)

            if not self.last_unregistered_scene_time:
                self.last_unregistered_scene_time = time.perf_counter()
            if not self.source_scene:
                # 没有 source_scene，无法寻路，回退到未注册场景
                scene_name = "未注册场景"
            elif time.perf_counter() - self.last_unregistered_scene_time > self.UNREGISTER_SCENE_MAX_TIME:
                # 长时间未识别到注册场景 → 强制回源。这里同样走 _pending_jump_path 的
                # 「跳转未推进保护」：连续多次跳不动时它会清空 next_scene 并留 WARNING
                # （错误截图一并保存），本分支再重置计时，把控制权交给下面的
                # "未注册场景"处理函数——旧实现会在此每轮重复强行回源，同样可能空转。
                self.operationer.next_scene = self.source_scene
                path = self._pending_jump_path(scene_name)
                if path:
                    self.logger.warning(
                        f"长时间未识别到注册场景，强制跳转回 source_scene: {self.source_scene}")
                    self._auto_screenshot(SCREENSHOT_REASON_UNREGISTERED_SCENE)
                    # 执行第一段路径跳转
                    self.logger.info(
                        f"自动跳转回场景状态中: 从 {scene_name} 到 {path[1]} "
                        f"(路径: {' -> '.join(path)})")
                    return self.transition_manager.transition(self.operationer)
                # 回源失败（转移图无路径 / 跳转连续未生效）：重置计时并清掉刚挂上的目标，
                # 避免把"待回源"长期挂起（它会抢占后续场景的处理函数）或每帧重复回源
                self.last_unregistered_scene_time = time.perf_counter()
                self.operationer.next_scene = None
                scene_name = "未注册场景"
            else:
                # 未到强制回源时限，回退到原来的处理方式
                scene_name = "未注册场景"

        # 未注册场景分支：先退避再交给处理函数，避免"处理函数立即返回"造成高速空转
        if scene_name == "未注册场景":
            self._retreat_on_unregistered_scene()

        # 正常执行注册函数
        func = self.transition_func[scene_name]
        # 执行派生类的场景处理函数（异常也要记录位置，便于定位出错步骤）
        try:
            result = func(self)
        except TaskError:
            raise
        except Exception as e:
            raise TaskExecutionError(e) from e
        finally:
            self._record_transition_source(func)
        return self._normalize_handler_result(result)

    # ------------------------------------------------------------------ #
    #            处理函数返回值约定：True/异常 = 完成；字符串 = 落点         #
    # ------------------------------------------------------------------ #
    def _normalize_handler_result(self, result):
        """归一化场景处理函数的返回值（**唯一契约出口**）。

        - ``True`` → 原样返回，由 ``_execute`` 判为**任务完成**（唯一"返回值完成"方式，
          另一种是抛 ``TaskCompleted``）；
        - ``str``（场景名，非空白）→ 视为「**声明落点**」：转成
          ``operationer.next_scene``，并返回 ``False``（**本轮不作完成判定**）——
          下一轮由 `_pending_jump_path` 负责"到达即清空 / 未到达则按图纠偏 /
          连续跳不动则放弃并截图"；
        - ``False`` / ``None`` → 原样返回（继续循环）；
        - **其它真值**（历史写法如 ``return 1``）→ 按新约定**不视为完成**，记一条
          WARNING 提示作者改用 ``return True``（不再静默完成，避免"字符串/真值"语义混淆）。

        这样任务作者不用再写 ``self.operationer.next_scene = "X"; return False`` 两行，
        直接 ``return "X"`` 即可；抛 ``TaskCompleted`` 的完成路径不受影响。
        """
        if isinstance(result, str):
            self.declare_next_scene(result)
            return False
        if result is True or result is False or result is None:
            return result
        if result:
            self._log_once(
                f"handler-result-not-true:{type(result).__name__}",
                f"处理函数返回了非 True 的真值（{result!r}）：按当前约定**不视为任务完成**，"
                f"需要结束请改为 return True 或抛 TaskCompleted",
                logging.WARNING)
            return False
        return result

    def declare_next_scene(self, scene: str, desc: str = "") -> bool:
        """声明"本步结束后应当到达的场景"（落点），返回是否声明成功。

        也可由任务直接调用（等价于 ``return "场景名"``）：``self.declare_next_scene("X")``。

        语义与保障（全部基于既有的 ``operationer.next_scene`` + `_pending_jump_path`）：

        - **到达**：下一轮识别到该场景 → 自动清除声明并执行该场景的处理函数；
        - **未到达但有路**：按转移图寻路纠偏（逐跳执行，受 `JUMP_STALL_LIMIT` 保护）；
        - **连续跳不动**：放弃目标 + ``JumpStalled`` 错误截图 + 交回当前画面的处理函数；
        - **当前画面无路可达**：保留声明交给后续帧（画面变化后仍有机会跳过去）。

        安全校验（避免把 declare 写成"送死"）：

        - 非字符串 / 空字符串 → WARNING 并忽略（不改动已有声明）；
        - 场景名不在 ``scene_graph.scenes`` 里 → WARNING 并忽略：跳转校验会抛
          ``ValueError`` 走"未捕获异常 → 冷却重试"，比不声明更糟；老式替身
          （operationer 无 ``scene_graph``）跳过该校验。

        ``desc`` 仅用于日志补充说明（如 ``desc="点X后回到组织"``）。
        """
        if not isinstance(scene, str) or not scene.strip():
            self._log_once(
                "declare-next-scene-invalid",
                f"声明落点被忽略：取值非法（{scene!r}，应为非空场景名）",
                logging.WARNING)
            return False
        scene = scene.strip()
        graph = getattr(self.operationer, "scene_graph", None)
        scenes = getattr(graph, "scenes", None)
        if scenes and scene not in scenes:
            self._log_once(
                f"declare-next-scene-unknown:{scene}",
                f"声明落点被忽略：[{scene}] 不在场景库中（拼写错误或场景已改名）",
                logging.WARNING)
            return False
        # 不在声明时重置「跳转未推进」计数：同一 (画面, 目标) 连续跳不动时，计数会累加并
        # 在超过 JUMP_STALL_LIMIT 后触发放弃 + 截图——这是有意的保护，不能被 declare 洗掉。
        self.operationer.next_scene = scene
        suffix = f"（{desc}）" if desc else ""
        self._log_once(
            f"declare-next-scene:{scene}",
            f"声明落点: {scene}{suffix}")
        return True

    def _is_graph_known_scene(self, scene_name: str) -> bool:
        """场景名是否存在于场景图（含未被本任务注册处理函数的公共中转页）。"""
        graph = getattr(self.operationer, "scene_graph", None)
        scenes = getattr(graph, "scenes", None)
        if not scenes:
            return False
        return scene_name in scenes

    def _try_graph_known_return(self, scene_name: str) -> bool:
        """「图内已知但本任务未注册」→ 立刻按图回源；返回 True 表示调用方应执行跳转。

        与 15s 强制回源的区别只在**时机**：这类画面（公共中转页）不需要观望窗口，
        立刻寻路能让每轮从 ~26s 降到秒级；跳转本身仍受 `_pending_jump_path` 的
        「跳转未推进保护」约束（连续跳不动就放弃并交回场景处理函数）。

        单帧误判由 ``graph_known_scene_confirm_frames``（默认连续 2 帧）挡住；
        任务已挂其它目标（``next_scene``）时不抢；场景图不可用（旧式替身）时退化为旧行为。
        """
        if not getattr(self, "graph_known_scene_immediate_return", True):
            return False
        source = self.source_scene
        if not source or scene_name == source:
            self._clear_graph_known_streak()
            return False
        if self.operationer.next_scene and self.operationer.next_scene != source:
            # 任务之间/任务自身已声明了别的跳转目标，不抢
            self._clear_graph_known_streak()
            return False
        if not self._is_graph_known_scene(scene_name):
            self._clear_graph_known_streak()
            return False

        need = max(1, int(getattr(self, "graph_known_scene_confirm_frames", 1) or 1))
        streak = getattr(self, "_graph_known_streak", None) or {}
        count = streak.get("count", 0) + 1 if streak.get("scene") == scene_name else 1
        self._graph_known_streak = {"scene": scene_name, "count": count}
        if count < need:
            self.logger.debug(
                f"[{scene_name}] 场景图已知但本任务未注册，等待连续确认"
                f"（{count}/{need} 帧）后再回源 {source}")
            return False

        self.operationer.next_scene = source
        path = self._pending_jump_path(scene_name)
        if not path:
            # 转移图无路 / 跳转连续未生效：保持旧行为（清目标 + 走"未注册场景"兜底计时）
            self.operationer.next_scene = None
            return False
        self._log_once(
            f"graph-known-return:{scene_name}",
            f"[{scene_name}] 场景图已知但本任务未注册该场景，"
            f"立即按图回源 {source}（路径: {' -> '.join(path)}）")
        self.last_unregistered_scene_time = None
        return True

    def _clear_graph_known_streak(self) -> None:
        """清空「图内已知但未注册」的连续确认计数。"""
        self._graph_known_streak = None

    def _retreat_on_unregistered_scene(self) -> None:
        """未注册场景的循环退避：避免处理函数立即返回导致的高速空转（见类属性说明）。"""
        seconds = float(getattr(self, "unknown_scene_retreat_seconds", 0.0) or 0.0)
        if seconds > 0:
            time.sleep(seconds)

    def _clear_jump_stall(self):
        """清空「跳转未推进」计数（到达目标 / 放弃目标 / 每次执行开始时调用）。"""
        self._jump_stall = None

    def _note_jump_attempt(self, scene_name: str, target: str) -> int:
        """记录一次「场景→目标」跳转尝试，返回该组合的连续尝试次数。

        组合发生变化（场景名变了 / 目标变了）说明跳转确实在推进，计数重新从 1 开始。
        """
        key = (scene_name, target)
        stall = self.__dict__.get("_jump_stall")
        if stall and stall.get("key") == key:
            stall["count"] += 1
        else:
            stall = {"key": key, "count": 1}
            self._jump_stall = stall
        return stall["count"]

    def _pending_jump_path(self, scene_name: str) -> list[str] | None:
        """取本轮 pending（``operationer.next_scene``）跳转的路径；None 表示本轮不跳转。

        含「跳转未推进保护」，三类不跳转的情形：

        1. 已到达（``next_scene == 当前识别场景``）→ 清空 next_scene（原行为）；
        2. 转移图里没有可行路径 → 维持原行为，交由当前场景的处理函数兜底；
        3. **同一 (场景, 目标) 连续尝试超过 ``JUMP_STALL_LIMIT`` 次** → 判定跳转未生效
           （跳转函数不改变画面，或该目标在当前画面下根本到不了），清空 next_scene、
           记 WARNING + 错误截图，把控制权交回当前场景的处理函数。

        第 3 条是「任务被到不了的目标劫持」的兜底：``next_scene`` 过去只在
        「识别到的场景 == next_scene」时才清除，一旦目标在实际画面上永远不可达
        （例：【更多玩法】对局加载期画面被误判后挂上"回源"目标，而副本内的
        ``绝迹战场-副本内 -> 更多玩法-结算`` 跳转函数只是 sleep 等待），
        任务每轮都在「跳一次 → 回到原画面 → 再跳一次」里空转，
        连"副本内"里启动连点的处理函数都永远不会被执行。
        """
        target = self.operationer.next_scene
        if not target:
            return None
        if target == scene_name:
            self.operationer.next_scene = None
            self._clear_jump_stall()
            return None
        path = self.transition_manager.bfs_shortest_path(scene_name, target)
        if not (path and len(path) >= 2):
            return None
        count = self._note_jump_attempt(scene_name, target)
        if count > self.JUMP_STALL_LIMIT:
            self.logger.warning(
                f"跳转 {scene_name}->{target} 连续 {count} 次未生效，放弃该目标，"
                f"交由 [{scene_name}] 的处理函数继续"
                f"（目标在当前画面可能不可达，或跳转函数本身不改变画面）")
            self._auto_screenshot(SCREENSHOT_REASON_JUMP_STALLED)
            self.operationer.next_scene = None
            self._clear_jump_stall()
            # 顺带重启「长时间未识别到注册场景」的计时：放弃目标后给任务一段自主恢复
            # 的窗口，避免同一轮/下一轮又立刻强行回源（场景已注册时，registered 分支
            # 会立刻把该计时清空，不受影响）
            self.last_unregistered_scene_time = time.perf_counter()
            return None
        return path

    def _cleanup(self, reason: str = ""):
        """任务收尾的统一清理：停止连点 + 复位执行进度。

        阶段 3 合并：`_cleanup_on_stop/_error/_timeout/_complete/_too_early` 五个钩子的
        方法体原本**逐字相同**；现在它们都是本方法的转发别名（保留同名以兼容既有调用点
        与子类重写）。`reason` 仅用于调试留痕，不改变清理动作。
        """
        self.logger.debug(f"任务清理（{reason or '未指明'}）")
        self.operationer.clicker.stop()
        self.reset_task_exe_prog()

    def _cleanup_on_stop(self):
        """停止请求时的清理"""
        self._cleanup("stop")

    def _cleanup_on_error(self):
        """步骤失败 / 未捕获异常时的清理（便于冷却后重试）"""
        self._cleanup("error")

    def _auto_screenshot(self, reason: str) -> bool:
        """错误/超时/异常场景自动截图一次，保存到 log/<日期>/<config_id>/screenshot/<任务名>/，
        便于用户打包反馈后开发者排查。错误截图**始终保存**，用户不可关闭；任何异常不阻断任务流程。

        ``reason``（取 ``SCREENSHOT_REASON_*`` 常量）必须透传给配置的截图回调，
        并把原因写进截图文件名（区分错误类型）。
        返回是否已保存（供错误日志标注"错误截图=已保存"）。
        """
        try:
            op = self.operationer
            if op is None:
                return False
            save_func = getattr(op, "screen_save_func", None)
            if callable(save_func):
                save_func(self.task_name, reason)
                self.logger.info(f"已自动保存错误截图（原因: {reason}）")
                return True
            # 兜底：直接截图保存（未配置截图回调的场景，如离线单测）
            frame = op.screen_cap()
            if frame is None:
                return False
            import os
            import cv2
            from datetime import datetime
            from backend.runtime.log_paths import task_screenshot_dir
            config_id = str(self.config.config_path.stem)
            save_dir = str(task_screenshot_dir(config_id, self.task_name or "unknown"))
            os.makedirs(save_dir, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
            filepath = os.path.join(save_dir, f"{ts}_{reason}.png")
            ok, buf = cv2.imencode(".png", frame)
            if not ok:
                return False
            buf.tofile(filepath)
            self.logger.info(f"已自动保存错误截图: {filepath}")
            return True
        except Exception as e:
            self.logger.warning(f"错误截图保存失败: {_format_exception(e)}")
            return False

    def _cleanup_on_timeout(self):
        """超时时的清理"""
        self._cleanup("timeout")

    def _cleanup_on_complete(self):
        """任务正常完成时的清理"""
        self._cleanup("complete")

    def _cleanup_on_too_early(self):
        """过早执行时的清理"""
        self._cleanup("too_early")

    def _activate_another_task(self, task_name: str,
                               next_execute_time: datetime.datetime | None = None,
                               delay: timedelta | None = None):
        """
        激活另一任务

        Args:
            task_name(str): 需要激活的任务名称
            next_execute_time(datetime|None): 指定被激活任务的下次执行时间；
                与 delay 同为 None 时表示"立即执行"（当前任务结束后立刻执行）
            delay(timedelta|None): 相对当前时间延后多久执行（与 next_execute_time 二选一）
        """
        if self._is_preset_mode():
            self.logger.info(
                f"[预设模式] 忽略跨任务激活请求: {task_name}（预设只按任务预设队列顺序执行）")
            return
        if next_execute_time is not None and delay is not None:
            self.logger.warning("同时指定了 next_execute_time 与 delay，忽略 delay")
            delay = None
        if next_execute_time is None and delay is not None:
            next_execute_time = datetime.datetime.now(self.tz_info) + delay
        if next_execute_time is None:
            self.logger.info(f"{task_name}被激活，将立即执行")
        else:
            self.logger.info(
                f"{task_name}被激活，将于 "
                f"{next_execute_time.strftime('%Y-%m-%d %H:%M:%S')} 执行")
        # next_execute_time 为 None 时保持原有"立即执行"语义（调度器登记待激活）
        self.activate_another_task_func(task_name,
                                        next_execute_time=next_execute_time)

    def _request_task_finish(self, wait_for_task: str = "") -> None:
        """请求“本任务结束后关闭模拟器和调度器”。

        Args:
            wait_for_task: 非空时等该任务执行结束再关闭（例如“叛忍来袭”）。
                为空表示当前任务结束回调后立即关闭。

        只由任务级参数显式触发；调度器负责停止与关闭模拟器的实际执行。
        """
        if self._is_preset_mode():
            self.logger.info(
                "[预设模式] 忽略任务级结束后关闭请求（仅整轮预设结束后由配置级「结束后执行」接管）")
            return
        if getattr(self, "_deadline_on_entry", False):
            # 进入任务时窗口已经截止：任务没有真正执行，不应把"结束后关闭"
            # 当成用户可见的完成事件（2026-12-12 要塞争夺战现场）。
            self.logger.info(
                "任务进入时窗口已截止，忽略结束后关闭模拟器/调度器请求")
            return
        func = getattr(self, "request_task_finish_func", None)
        if not callable(func):
            self.logger.warning(
                "任务请求结束后关闭，但调度器未注入 request_task_finish_func，忽略")
            return
        func(self.task_name, str(wait_for_task or ""))

    def _is_preset_mode(self) -> bool:
        """当前任务是否运行在临时任务预设模式（配置类型=临时）。"""
        try:
            return getattr(self.config, "config_type", "持久") == "临时"
        except Exception:
            return False

    def _save_next_execute_time(
        self, next_execute_time: datetime.datetime | None
    ) -> tuple[bool, datetime.datetime | None]:
        if next_execute_time is None:
            return False, None
        if self._is_preset_mode():
            # 任务预设模式：执行顺序只由队列决定，不依赖/不写入下次执行时间；
            # 构造、完成、超时、延迟、立即执行等所有排期写入在这里统一拦截。
            self.logger.debug(
                f"[预设模式] 不写入下次执行时间（忽略排期结果: "
                f"{next_execute_time.strftime('%Y-%m-%d %H:%M:%S')}）")
            return False, None
        self.logger.debug(
            f"下次执行时间为：{next_execute_time.strftime('%Y-%m-%d %H:%M:%S')}")
        self.config.set_task_base_config(self.task_name, "下次执行时间",
                                         int(next_execute_time.timestamp()))
        return True, next_execute_time

    def schedule_next_on_initialization(
            self) -> tuple[bool, datetime.datetime | None]:
        current_time = datetime.datetime.now(self.tz_info)
        next_execute_time = self._handle_initialization(current_time)
        return self._save_next_execute_time(next_execute_time)

    def schedule_next_on_complete(
            self) -> tuple[bool, datetime.datetime | None]:
        current_time = datetime.datetime.now(self.tz_info)
        next_execute_time = self.on_complete(current_time)
        return self._save_next_execute_time(next_execute_time)

    def schedule_next_on_timeout_deadline(
            self) -> tuple[bool, datetime.datetime | None]:
        current_time = datetime.datetime.now(self.tz_info)
        next_execute_time = self.on_deadline(current_time)
        return self._save_next_execute_time(next_execute_time)
    
    def schedule_next_on_timeout_max_duration(
            self) -> tuple[bool, datetime.datetime | None]:
        current_time = datetime.datetime.now(self.tz_info)
        next_execute_time = self.on_timeout(current_time)
        return self._save_next_execute_time(next_execute_time)

    def schedule_next_on_too_early(
            self) -> tuple[bool, datetime.datetime | None]:
        current_time = datetime.datetime.now(self.tz_info)
        next_execute_time = self.on_too_early(current_time)
        return self._save_next_execute_time(next_execute_time)

    def schedule_next_with_delay(
            self, delta: timedelta) -> tuple[bool, datetime.datetime | None]:
        """延后 delta 再执行（业务重试 / 冷却）。

        这是任务的**显式排期意图**，不受可执行窗口限制：即便算出的时刻不在窗口内，
        也会写入"下次执行时间"并由调度器到点触发（窗口校验与排期是两件事）。
        """
        current_time = datetime.datetime.now(self.tz_info)
        next_execute_time = self.on_delay(current_time, delta)
        return self._save_next_execute_time(next_execute_time)

    def schedule_execute_now(self) -> tuple[bool, datetime.datetime | None]:
        current_time = datetime.datetime.now(self.tz_info)
        next_execute_time = self.on_execute_now(current_time)
        return self._save_next_execute_time(next_execute_time)

    ############################################################################################
    #                                和任务执行时间处理相关的函数                                 #
    ############################################################################################
    def _get_execute_window(
        self,
        dt: datetime.datetime | None = None
    ) -> List[Tuple[datetime.datetime | None, datetime.datetime | None]]:
        """返回可执行窗口列表（半开区间 ``[start, end)``，多窗口为并集）。

        默认由 ``self._schedule``（任务类上的声明式排期）计算；
        基准为 ``last_run_time``（不传 dt 时），避免执行中跨过窗口期导致异常。
        需要动态窗口（依赖任务参数 / 多窗口）时请用 ``Custom`` 排期表达。
        """
        base = self._ensure_tz_aware(dt) if dt is not None else self.last_run_time
        return [(w.start, w.end) for w in self._schedule.windows(base)]

    def get_next_cycle_day(self, dt: datetime.datetime) -> datetime.datetime:
        """返回 dt 所在周期的下一个周期参考时刻（由 schedule 决定：日=+1 天、周=+1 周…）"""
        return self._schedule.next_cycle(self._ensure_tz_aware(dt))

    def get_cycle_execute_time(self,
                               dt: datetime.datetime,
                               completed=False) -> datetime.datetime:
        """返回 dt 所属执行周期的任务执行时间（周期内第一个窗口的起点）"""
        base = self.get_next_cycle_day(self._ensure_tz_aware(dt)) if completed else None
        window = self._get_execute_window(base)
        start = window[0][0]
        if start is None:
            # 无界窗口（AnyTime 等）：回退到 schedule 的默认时间
            return self._schedule.default_time(self._ensure_tz_aware(dt),
                                               after_cycle=completed)
        return start

    def _probe_window_safe(
            self, moment: datetime.datetime) -> Tuple[bool, str]:
        """探测当前是否在可执行窗口内；探测异常按旧行为放行。"""
        probe = getattr(self, "probe_execute_window", None)
        if not callable(probe):
            return True, ""
        try:
            return probe(moment)
        except Exception as e:
            self.logger.debug(f"可执行窗口探测失败（按旧行为继续）: {e}")
            return True, ""

    def next_window_start(
            self, now: datetime.datetime | None = None
    ) -> datetime.datetime | None:
        """返回 now 之后（或当前尚未结束窗口）最早的可执行窗口起点。

        用于“过期排期且当前不在有效窗口内”的顺延：必须跨到后续周期找未来窗口，
        不能只用当前周期起点（WeeklySlot 会再次得到本周已过去的周三 21:00）。
        """
        moment = (self._ensure_tz_aware(now) if now is not None
                  else datetime.datetime.now(self.tz_info))
        base = moment
        for _ in range(8):
            try:
                windows = list(self._get_execute_window(base))
            except Exception as e:
                self.logger.debug(f"计算下一可执行窗口失败: {e}")
                return None
            candidates: List[datetime.datetime] = []
            for start_dt, end_dt in windows:
                if start_dt is not None:
                    start_dt = self._ensure_tz_aware(start_dt)
                if end_dt is not None:
                    end_dt = self._ensure_tz_aware(end_dt)
                if start_dt is None and end_dt is None:
                    return moment
                if end_dt is not None and moment >= end_dt:
                    continue
                if start_dt is None or start_dt <= moment:
                    return moment
                candidates.append(start_dt)
            if candidates:
                return min(candidates)
            try:
                next_base = self.get_next_cycle_day(base)
            except Exception as e:
                self.logger.debug(f"计算下一周期失败: {e}")
                return None
            if next_base is None:
                return None
            next_base = self._ensure_tz_aware(next_base)
            if next_base <= base:
                return None
            base = next_base
        return None

    def reschedule_missed_window(
            self, now: datetime.datetime | None = None
    ) -> datetime.datetime | None:
        """运行中扫描护栏：到期任务当前不在可执行窗口时，警告并顺延下一窗口。

        不抛任务错误、不写失败记录/错误截图；返回顺延后的时间（当前已可执行时
        返回 None，由调用方按正常路径继续）。
        """
        moment = (self._ensure_tz_aware(now) if now is not None
                  else datetime.datetime.now(self.tz_info))
        runnable, state = self._probe_window_safe(moment)
        if runnable:
            return None
        next_window = self.next_window_start(moment)
        if next_window is None:
            self.logger.warning(
                "任务到期时当前不在可执行窗口（%s），无法计算下一窗口，按下一周期重排",
                state or "窗口外")
            next_window = self.get_cycle_execute_time(moment, completed=True)
        else:
            self.logger.warning(
                "任务到期时当前不在可执行窗口（%s），本次不执行，"
                "已顺延到下一可执行窗口 %s",
                state or "窗口外", next_window.strftime("%Y-%m-%d %H:%M:%S"))
        self._save_next_execute_time(next_window)
        return next_window

    def _handle_initialization(
            self, current_time: datetime.datetime) -> datetime.datetime:
        """处理任务初始化时的时间设置。

        v0.19：若配置的下次执行时间已过期且当前不在任何有效可执行窗口内
        （如错过周三 21:00~21:30 的 WeeklySlot），直接警告并顺延到下一可执行
        窗口，不把过期任务当正常排期启动后再报窗口超时/失败条幅。
        """
        # 读取配置中的时间
        next_exec_ts = self.config.get_task_base_config(self.task_name, "下次执行时间")

        if not next_exec_ts:
            # 配置中未设置下次执行时间，返回默认时间
            return self.get_cycle_execute_time(current_time)
        try:
            next_exec_dt = datetime.datetime.fromtimestamp(next_exec_ts, tz=self.tz_info)
        except Exception as e:
            self.logger.warning(f"解析下次执行时间戳失败: {next_exec_ts}, 错误: {e}")
            return self.get_cycle_execute_time(current_time)
        current_dt = self._ensure_tz_aware(current_time)
        if next_exec_dt <= current_dt:
            runnable, state = self._probe_window_safe(current_dt)
            if not runnable:
                next_window = self.next_window_start(current_dt)
                if next_window is not None:
                    self.logger.warning(
                        "配置中的下次执行时间 %s 已过期且当前不在可执行窗口（%s），"
                        "已顺延到下一可执行窗口 %s",
                        next_exec_dt.strftime("%Y-%m-%d %H:%M:%S"),
                        state or "窗口外",
                        next_window.strftime("%Y-%m-%d %H:%M:%S"))
                    return next_window
                self.logger.warning(
                    "配置中的下次执行时间 %s 已过期且当前不在可执行窗口（%s），"
                    "无法计算下一窗口，按下一周期重排",
                    next_exec_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    state or "窗口外")
                return self.get_cycle_execute_time(current_dt, completed=True)
        if self._check_window_invalid(next_exec_dt) and self._check_window_invalid(next_exec_dt,self.get_next_cycle_day(self.last_run_time)):
            self.logger.warning(f"配置中的下次执行时间 {next_exec_dt} 超前或已过期")
        else:
            return next_exec_dt
        return self.get_cycle_execute_time(current_time)

    # ------------------------------------------------------------------ #
    #                    时间钩子（新任务请覆盖 on_* 系列）                  #
    # ------------------------------------------------------------------ #
    def on_complete(self, current_time: datetime.datetime) -> datetime.datetime:
        """任务正常执行完成 → 返回下一次执行时间（默认：下一周期的窗口起点）。"""
        return self.get_cycle_execute_time(current_time, completed=True)

    def on_deadline(self, current_time: datetime.datetime) -> datetime.datetime:
        """到达窗口 DDL 被强制结束 → 返回下一次执行时间（默认与 on_complete 相同）。"""
        return self.on_complete(current_time)

    def on_timeout(self, current_time: datetime.datetime) -> datetime.datetime:
        """执行超过 task_max_duration → 返回下一次执行时间（默认：重新按配置排期）。"""
        return self._handle_initialization(current_time)

    def on_too_early(self, current_time: datetime.datetime) -> datetime.datetime:
        """被调度到时尚未进入窗口 → 返回下一次执行时间（默认：重新按配置排期）。"""
        return self._handle_initialization(current_time)

    def on_execute_now(self, current_time: datetime.datetime) -> datetime.datetime:
        """「立即执行」的排期（默认：当前时间，立即到期）。"""
        return current_time

    def on_delay(self, current_time: datetime.datetime,
                 delta: timedelta) -> datetime.datetime:
        """延后 delta 再执行（业务重试/冷却，**不受可执行窗口限制**）。"""
        return current_time + delta

    def reset_task_exe_prog(self) -> bool:
        """重置任务执行进度参数，需要的任务自行重载"""
        return True

    # 公共弹窗 / 独立场景的默认处理函数不在本类体内：见
    # `Task/default_transitions.py::DefaultTransitionHandlers`（同样用 `@TransitionOn("场景名")`
    # + `def _(self)` 注册），本类继承它后即可按 MRO 合并到 `transition_func`。
