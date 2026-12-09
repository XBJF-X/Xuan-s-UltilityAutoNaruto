# -*- coding: utf-8 -*-
"""SchedulerState - 调度器内存状态快照（唯一状态源）

v0.19 状态一致性重构：把原来分散的 ``running`` + ``_lifecycle.kind/last_kind``
收敛为显式状态机 ``SchedulerStatus``。所有启停/异常路径都必须经过本类的
``begin_start / start_succeeded / fail_start / begin_stop / stop_finished /
fail_stop / fail_runtime``，``running`` 只是派生属性，不再允许外部单独写。

兼容层：``set_running()`` / ``set_lifecycle()`` 保留给旧调用与既有测试，
内部同样走状态机，避免再次出现"只改 running 不改生命周期"的双源问题。
"""
from __future__ import annotations

import enum
import threading
import time


class SchedulerStatus(enum.Enum):
    """调度器生命周期状态（单写者状态机的唯一状态值）。"""

    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    ERROR = "error"

    @property
    def is_running(self) -> bool:
        """running 只表示"已通过启动门禁、真正在跑"；启动中由 starting 表示。

        旧实现故意让 start_async 受理阶段 running=False，避免后台线程进入
        start_with_outcome 时自己撞到 already_running；这里保持该语义。
        """
        return self is SchedulerStatus.RUNNING


class SchedulerState:
    """调度器运行状态与任务列表的内存快照（线程安全、单一状态源）。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._status = SchedulerStatus.IDLE
        self._mode = "persistent"  # persistent（持久配置）/ once（临时预设）
        self._task_count = 0
        self._tasks: dict[str, dict] = {}
        self._phase = ""
        self._message = ""
        self._error = ""
        self._start_error = ""
        self._stop_error = ""
        self._last_kind = ""       # start / stop / runtime（保留给兼容字段）
        self._since = 0.0

    # ---- 状态机（唯一写入口） ----

    def _set(self, status: SchedulerStatus, *, phase: str = "", message: str = "",
             error: str = "", last_kind: str = "") -> None:
        self._status = status
        self._phase = str(phase or "")
        self._message = str(message or "")
        self._error = str(error or "")
        if last_kind:
            self._last_kind = str(last_kind)
        self._since = time.time()

    def begin_start(self, phase: str = "start:prepare", message: str = "") -> None:
        """进入/更新启动中。重复调用只推进 phase，不重置已产生的错误。"""
        with self._lock:
            if self._status is SchedulerStatus.STARTING:
                self._phase = str(phase or self._phase)
                self._message = str(message or self._message)
                self._since = time.time()
                return
            if self._status not in (SchedulerStatus.IDLE, SchedulerStatus.ERROR):
                return
            self._start_error = ""
            self._stop_error = ""
            self._set(SchedulerStatus.STARTING, phase=phase, message=message,
                      last_kind="start")

    def start_succeeded(self, task_count: int = 0, mode: str = "persistent") -> None:
        """启动门禁通过：进入 RUNNING（running 从此为 True）。"""
        with self._lock:
            self._task_count = int(task_count or 0)
            self._mode = str(mode or "persistent")
            self._start_error = ""
            self._stop_error = ""
            self._set(SchedulerStatus.RUNNING, phase="start:done",
                      message="", last_kind="start")

    def fail_start(self, error: str, phase: str = "start:failed") -> None:
        """启动失败：进入 ERROR，start_error 保留给前端。"""
        with self._lock:
            self._start_error = str(error or "启动失败")
            self._stop_error = ""
            self._set(SchedulerStatus.ERROR, phase=phase,
                      message=f"启动失败: {self._start_error}",
                      error=self._start_error, last_kind="start")

    def cancel_start(self) -> None:
        """启动被用户取消：回到 IDLE，不写 start_error。"""
        with self._lock:
            self._start_error = ""
            self._stop_error = ""
            self._set(SchedulerStatus.IDLE, phase="start:cancelled",
                      last_kind="start")

    def begin_stop(self, phase: str = "stop:begin", message: str = "") -> None:
        """进入/更新停止中。"""
        with self._lock:
            if self._status is SchedulerStatus.STOPPING:
                self._phase = str(phase or self._phase)
                self._message = str(message or self._message)
                self._since = time.time()
                return
            self._stop_error = ""
            self._set(SchedulerStatus.STOPPING, phase=phase, message=message,
                      last_kind="stop")

    def stop_finished(self) -> None:
        """停止完成：回到 IDLE。"""
        with self._lock:
            self._start_error = ""
            self._stop_error = ""
            self._set(SchedulerStatus.IDLE, phase="stop:done",
                      last_kind="stop")

    def fail_stop(self, error: str, phase: str = "stop:failed") -> None:
        """停止失败/超时：进入 ERROR，stop_error 保留给前端。"""
        with self._lock:
            self._stop_error = str(error or "停止失败")
            self._start_error = ""
            self._set(SchedulerStatus.ERROR, phase=phase,
                      message=f"停止失败: {self._stop_error}",
                      error=self._stop_error, last_kind="stop")

    def fail_runtime(self, error: str, phase: str = "runtime:error") -> None:
        """运行期致命异常（如扫描循环死亡）：进入 ERROR，释放 running 语义。"""
        with self._lock:
            self._start_error = ""
            self._stop_error = ""
            self._set(SchedulerStatus.ERROR, phase=phase,
                      message=str(error or "运行异常"), error=str(error or "运行异常"),
                      last_kind="runtime")

    # ---- 兼容旧 API（内部仍走状态机） ----

    def set_running(self, running: bool, task_count: int = 0,
                    mode: str = "persistent"):
        if running:
            self.start_succeeded(task_count=task_count, mode=mode)
        else:
            # 旧调用只关心"未运行"；有错误时由 fail_* 负责，不能静默清掉错误。
            with self._lock:
                if self._status is SchedulerStatus.ERROR:
                    return
                self._set(SchedulerStatus.IDLE, phase="stop:done",
                          last_kind=self._last_kind or "stop")

    def set_lifecycle(self, kind: str = "", phase: str = "", message: str = "",
                      error: str = "") -> None:
        """兼容旧的生命周期字段 API（kind: ""/start/stop）。"""
        with self._lock:
            if kind == "start":
                if self._status is SchedulerStatus.STARTING:
                    self._phase = str(phase or self._phase)
                    self._message = str(message or "")
                    self._start_error = str(error or self._start_error or "")
                    self._since = time.time()
                    return
                self._start_error = str(error or "")
                self._stop_error = ""
                self._set(SchedulerStatus.STARTING, phase=phase, message=message,
                          error=error, last_kind="start")
                return
            if kind == "stop":
                if self._status is SchedulerStatus.STOPPING:
                    self._phase = str(phase or self._phase)
                    self._message = str(message or "")
                    self._stop_error = str(error or self._stop_error or "")
                    self._since = time.time()
                    return
                self._stop_error = str(error or "")
                self._set(SchedulerStatus.STOPPING, phase=phase, message=message,
                          error=error, last_kind="stop")
                return
            # kind == ""：收尾
            last_kind = self._last_kind or "start"
            if error:
                if last_kind == "stop":
                    self.fail_stop(error, phase=phase or "stop:failed")
                elif last_kind == "runtime":
                    self.fail_runtime(error, phase=phase or "runtime:error")
                else:
                    self.fail_start(error, phase=phase or "start:failed")
                return
            if last_kind == "stop":
                if self._status is SchedulerStatus.ERROR:
                    # 停止超时/异常已进入 ERROR：后续迟到的正常收尾不能把错误吞掉。
                    self._phase = str(phase or self._phase)
                    self._message = str(message or self._message)
                    return
                self.stop_finished()
                self._phase = str(phase or "stop:done")
                self._message = str(message or "")
                return
            if last_kind == "start":
                if self._status is SchedulerStatus.STARTING:
                    self.start_succeeded(self._task_count, self._mode)
                    self._phase = str(phase or "start:done")
                    self._message = str(message or "")
                elif self._status is SchedulerStatus.IDLE:
                    # 取消启动后的收尾：保持 IDLE
                    self._phase = str(phase or "start:cancelled")
                    self._message = str(message or "")
                return
            self._set(SchedulerStatus.IDLE, phase=phase, message=message,
                      last_kind=last_kind)

    # ---- 任务快照 ----

    def upsert_task(self, name: str, **fields):
        """新增或更新单个任务的状态字段。"""
        with self._lock:
            entry = self._tasks.setdefault(name, {"name": name})
            entry.update(fields)

    def remove_task(self, name: str):
        with self._lock:
            self._tasks.pop(name, None)

    def reset_tasks(self):
        with self._lock:
            self._tasks.clear()

    # ---- 读 ----

    @property
    def status(self) -> SchedulerStatus:
        """当前状态（只读；外部不要直接改 _status）。"""
        with self._lock:
            return self._status

    def get_status(self) -> dict:
        with self._lock:
            return self._status_dict()

    def get_tasks(self) -> list[dict]:
        with self._lock:
            return list(self._tasks.values())

    def get_snapshot(self) -> dict:
        """合并 status + tasks 的完整快照，供 WS scheduler_snapshot 一次推送。"""
        with self._lock:
            data = self._status_dict()
            data["tasks"] = list(self._tasks.values())
            return data

    def _status_dict(self) -> dict:
        status = self._status
        last_kind = self._last_kind
        return {
            "status": status.value,
            "running": status.is_running,
            "task_count": self._task_count,
            "mode": self._mode,
            "starting": status is SchedulerStatus.STARTING,
            "stopping": status is SchedulerStatus.STOPPING,
            "phase": self._phase,
            "message": self._message,
            "error": self._error,
            "last_kind": last_kind,
            "since": self._since,
            "start_phase": self._phase if last_kind == "start" else "",
            "start_message": self._message if last_kind == "start" else "",
            "start_error": self._start_error if last_kind == "start" else "",
            "stop_phase": self._phase if last_kind == "stop" else "",
            "stop_message": self._message if last_kind == "stop" else "",
            "stop_error": self._stop_error if last_kind == "stop" else "",
        }
