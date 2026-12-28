"""TaskExecutor - 执行层

负责"运行一个任务"的完整生命周期：接管/交还超时监视器、启停任务线程。
调度器扫描循环决定"执行哪个任务"后，交由 TaskExecutor 真正启动/停止任务；
任务完成信号仍由 BaseTask 的 callback 回到调度器（保持向后兼容）。
"""
import inspect
import itertools
import threading


class RunToken:
    """单次任务运行的取消令牌（2026-12 架构审阅 A4）。

    旧实现只有一个共享 ``Operationer.stop_event``：抢占任务 A 时 set，
    下一 tick 启动任务 B 时 ``BaseTask.run()`` 又 clear 掉，A 的停止请求被抹掉。
    每次运行独立 token 后，A 的取消不会被 B 的重置影响。
    """

    _ids = itertools.count(1)

    def __init__(self, task_name: str = ""):
        self.task_name = task_name
        self.run_id = next(self._ids)
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def __repr__(self) -> str:
        return f"RunToken({self.task_name!r}, id={self.run_id}, cancelled={self.cancelled})"


def _request_stop(task, reason: str) -> None:
    """请求任务停止；兼容只接受无参 ``stop()`` 的旧式对象（离线替身 / 第三方实现）。

    用签名判断而不是 ``try/except TypeError``：后者会掩盖任务 ``stop()`` 内部的
    真实 TypeError（那属于 bug，必须暴露）。
    """
    try:
        params = inspect.signature(task.stop).parameters
    except (TypeError, ValueError):
        params = {}
    accepts_reason = any(
        p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                   inspect.Parameter.POSITIONAL_OR_KEYWORD)
        for p in params.values()
    ) or any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params.values())
    if accepts_reason:
        task.stop(reason)
    else:
        task.stop()


class TaskExecutor:
    """封装单任务的启动/停止与超时监视器接管。"""

    def __init__(self, watchdog=None, logger=None):
        self.watchdog = watchdog
        self.logger = logger

    def set_watchdog(self, watchdog):
        self.watchdog = watchdog

    def start_task(self, task):
        """启动任务：将超时监视器交给任务后开始执行线程。

        为本次运行创建独立 RunToken，放在任务对象上（不改 40 个任务子类的
        ``run(self)`` 签名）；``BaseTask._should_stop()`` 会优先检查它。
        """
        token = RunToken(getattr(task, "task_name", "") or "")
        task._run_token = token
        # 自动抢占等待当前对局结束的一次性标记（完成后下一轮重新判断）
        task._preempt_deferred_to = ""
        if self.watchdog is not None:
            try:
                self.watchdog.attach_task(task)
            except Exception as e:
                if self.logger:
                    self.logger.warning(f"watchdog attach 失败: {e}")
        try:
            task.run()
        except Exception:
            # 启动阶段异常也要把 token 标记掉，避免旧 token 残留影响下一次
            token.cancel()
            raise

    def stop_task(self, task, reason: str = ""):
        """停止任务（抢占 / 调度器停止 / 卡死处理时调用）。

        ``reason`` 取 ``Exceptions.STOP_REASON_*``：任务侧 ``Stop`` 分支据此决定收尾
        动作（卡死类停止 → ``on_stuck`` 冷却重试，避免"下次执行时间仍是过去时刻"
        导致被调度器立刻重跑）。
        """
        if self.watchdog is not None:
            try:
                self.watchdog.detach_task(task)
            except Exception as e:
                if self.logger:
                    self.logger.warning(f"watchdog detach 失败: {e}")
        token = getattr(task, "_run_token", None)
        if token is not None:
            try:
                token.cancel()
            except Exception as e:
                if self.logger:
                    self.logger.warning(f"取消任务 token 失败: {e}")
        _request_stop(task, reason)

    def finish_task(self, task):
        """任务结束（完成/停止/超时），交还超时监视器。"""
        if self.watchdog is not None:
            try:
                self.watchdog.detach_task(task)
            except Exception as e:
                if self.logger:
                    self.logger.warning(f"watchdog detach 失败: {e}")
        # 任务结束：清掉本次 token；旧对象可能没有该属性
        try:
            task._run_token = None
        except Exception:
            pass
