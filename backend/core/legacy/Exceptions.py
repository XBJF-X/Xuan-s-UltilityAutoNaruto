"""任务执行相关的异常类型。

分级约定（v0.18 起，见 docs/v18开发计划.md §3）：

- **任务级**：任务自己的逻辑/数据/配置问题 → 调度器只关闭该任务（本次运行）；
  包含 `StepFailedError` 及其子类、`TimeOutMaxDurationError`、`TaskExecutionError`。
- **框架级**：跳转/调度/设备等框架自身失败 → 停止调度器 + 系统条幅 + 通知；
  包含 `TransitionFailedError` 与处理函数之外逃出的未捕获异常。
- **流程控制**：`TaskCompleted` / `TooEarlyToRun` / `TimeOutDeadLineError` / `Stop` 不算错误。
"""


class TaskError(Exception):
    """任务执行异常的基类"""
    pass


class StepFailedError(TaskError):
    """步骤执行失败异常（如检测失败、点击无响应等）—— 任务级。"""
    pass


class ElementNotDefinedError(StepFailedError):
    """场景库里找不到元素 / 当前场景未就绪（数据缺失）—— 任务级。

    典型来源：`Operationer.get_element` 抛的「元素 [X] 未定义」、默认弹窗处理里
    「未找到二级密码输入框」。这类问题重试不会自愈，必须让用户看到并修资源库/配置。
    """
    pass


class ConfigInvalidError(StepFailedError):
    """用户配置不可用（如二级密码长度不对）—— 任务级，需用户改配置。"""
    pass


class TimeOutDeadLineError(TaskError):
    """步骤执行超时"""
    pass


class TimeOutMaxDurationError(TaskError):
    """步骤执行超时"""
    pass


class TaskCompleted(TaskError):
    """任务正常完成"""
    pass


class TooEarlyToRun(TaskError):
    """执行时间早于任务可执行窗口"""
    pass


class Stop(TaskError):
    """任务被要求停止"""
    pass


class TaskExecutionError(TaskError):
    """任务代码异常：场景处理函数内抛出的"非业务异常"包装（KeyError/TypeError…）。

    `BaseTask.transition()` 调用处理函数时捕获非 `TaskError` 异常并转成本类，
    这样"任务代码写错了"只关该任务，不会被误判成框架级错误去停整个调度器。
    原始异常保存在 `original` 且作为 `__cause__` 链上去（日志里能看到 traceback）。
    """

    def __init__(self, original: BaseException | None = None):
        self.original = original
        if original is None:
            text = ""
        else:
            text = f"{type(original).__name__}: {original}"
        super().__init__(text)


class TransitionFailedError(TaskError):
    """跳转失败（框架级）：场景不在图里 / 无路径 / 跳转函数未生效。

    只要出现就说明场景图或路由假设被破坏；继续跑大概率是空转，因此按框架级
    停止调度器并提示用户（见 v0.18 开发计划 Q14）。
    """
    pass


class SceneUnrenderableError(TaskError):
    """界面该有文字却没有（渲染异常）—— 特殊处理：重启游戏后任务继续。

    v0.18 由 `TransitionManager` 在导航执行到底后做一次 OCR 检测时抛出；
    `BaseTask._execute` 会捕获它并重启游戏（不进失败矩阵）。
    """
    pass


# --------------------------------------------------------------------------- #
#                            停止原因（Stop 分支的语义标注）                     #
# --------------------------------------------------------------------------- #
# 由 BaseTask.stop(reason=...) / TaskExecutor.stop_task(task, reason=...) 传递：
# v0.18 起取消"冷却重试"，卡死类停止的后续（继续 / 升级）由 recovery 流程负责，
# BaseTask 的 Stop 分支统一只做清理；常量保留用于日志与恢复流程判定。
STOP_REASON_UNKNOWN = ""
STOP_REASON_STUCK = "stuck"      # 超时监视器判定「无法识别/场景停滞」
STOP_REASON_FROZEN = "frozen"    # 超时监视器判定「游戏/模拟器卡死」
# 卡死类停止原因的集合（供 recovery/日志判定，BaseTask 不再据此排期）
STUCK_STOP_REASONS = (STOP_REASON_STUCK, STOP_REASON_FROZEN)
