"""SchedulerState - 调度器内存状态快照

由调度器在状态变更时更新，API 层 get_status / get_tasks_status 直接读取快照（O(1)），
WS 层据此推送 scheduler_snapshot 给前端（前端零轮询）。
"""
import threading
import time


class SchedulerState:
    """调度器运行状态与任务列表的内存快照（线程安全）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._running = False
        self._mode = "persistent"  # persistent（持久配置）/ once（临时预设）
        self._task_count = 0
        self._tasks: dict[str, dict] = {}
        #: 启动/停止阶段（"" / "start" / "stop" + phase/message/error/since）
        self._lifecycle: dict = {"kind": "", "last_kind": "", "phase": "",
                                 "message": "", "error": "", "since": 0.0}

    # ---- 写 ----

    def set_running(self, running: bool, task_count: int = 0,
                    mode: str = "persistent"):
        with self._lock:
            self._running = running
            if running:
                self._task_count = task_count
                self._mode = mode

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

    def get_status(self) -> dict:
        with self._lock:
            return {
                "running": self._running,
                "task_count": self._task_count,
                "mode": self._mode,
                **self._lifecycle_fields(),
            }

    def get_tasks(self) -> list[dict]:
        with self._lock:
            return list(self._tasks.values())

    def get_snapshot(self) -> dict:
        """合并 status + tasks 的完整快照，供 WS scheduler_snapshot 一次推送。"""
        with self._lock:
            return {
                "running": self._running,
                "mode": self._mode,
                "task_count": self._task_count,
                "tasks": list(self._tasks.values()),
                **self._lifecycle_fields(),
            }

    # ---- 生命周期（异步启停的进度真源）----

    def set_lifecycle(self, kind: str = "", phase: str = "", message: str = "",
                      error: str = "") -> None:
        """更新启动/停止阶段。

        ``kind`` ∈ ``""`` / ``"start"`` / ``"stop"``；``phase`` 形如 ``stop:release``。
        前端据此显示"启动中/停止中"和阶段文案，无需额外轮询接口。

        ``kind=""`` 表示"收尾"：``starting/stopping`` 立刻变 False，但**保留**
        最后的 kind（``last_kind``）与 phase/error，这样失败原因不会随收尾一起丢。
        """
        with self._lock:
            last_kind = str(kind) if kind else str(self._lifecycle.get("last_kind") or "")
            self._lifecycle = {
                "kind": str(kind or ""),
                "last_kind": last_kind,
                "phase": str(phase or ""),
                "message": str(message or ""),
                "error": str(error or ""),
                "since": time.time(),
            }

    def _lifecycle_fields(self) -> dict:
        """把内部生命周期展开成 8 个扁平字段（调用方已持锁）。"""
        info = getattr(self, "_lifecycle", None) or {}
        kind = str(info.get("kind") or "")
        last_kind = str(info.get("last_kind") or kind)
        phase = str(info.get("phase") or "")
        message = str(info.get("message") or "")
        error = str(info.get("error") or "")
        return {
            "starting": kind == "start",
            "start_phase": phase if last_kind == "start" else "",
            "start_message": message if last_kind == "start" else "",
            "start_error": error if last_kind == "start" else "",
            "stopping": kind == "stop",
            "stop_phase": phase if last_kind == "stop" else "",
            "stop_message": message if last_kind == "stop" else "",
            "stop_error": error if last_kind == "stop" else "",
        }
