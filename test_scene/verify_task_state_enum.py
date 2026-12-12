# -*- coding: utf-8 -*-
"""任务状态枚举回归（v0.19 状态一致性重构）。

钉住：
1. TaskRuntimeState/TaskStatus 是唯一事实源，current_status 只是整数兼容协议；
2. PriorityQueue 写状态后任务 status 与快照 status_name 同步；
3. FAILED 任务被 scan 跳过（不依赖 TaskFailureStore 条幅）；
4. 用户重新启用可把 FAILED 重置为 WAITING。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.task_state import TaskRuntimeState, TaskStatus  # noqa: E402
from backend.services.scheduler.scan_loop import ScanLoop  # noqa: E402


class _Task:
    def __init__(self, name, status=TaskStatus.WAITING):
        self.task_name = name
        self._state = TaskRuntimeState(status=status)
        self.base_priority = 0
        self.current_priority = 0
        self.is_activated = True

    @property
    def status(self):
        return self._state.status

    @status.setter
    def status(self, value):
        self._state.status = TaskStatus.from_value(value)

    @property
    def current_status(self):
        return int(self._state.status)

    @current_status.setter
    def current_status(self, value):
        self._state.status = TaskStatus.from_value(value)

    def mark_failed(self, failure=None, error=""):
        self._state.mark_failed(failure, error)

    def reset_runtime_status(self, status=TaskStatus.WAITING):
        self._state.reset(status)


class _Queue:
    def __init__(self, tasks):
        self.tasks = {t.task_name: t for t in tasks}

    def get_task(self, name):
        return self.tasks.get(name)


class RunningStatusPreservedTest(unittest.TestCase):
    def test_clear_failure_keeps_running_status(self):
        from backend.core.task_state import TaskRuntimeState, TaskStatus
        state = TaskRuntimeState(status=TaskStatus.RUNNING)
        state.failure = {"scope": "task"}
        state.last_error = "上一轮失败"
        state.clear_failure()
        self.assertIs(state.status, TaskStatus.RUNNING,
                      "执行开始时清失败事实不能把 RUNNING 重置为 WAITING")
        self.assertIsNone(state.failure)
        self.assertEqual(state.last_error, "")

    def test_task_wrapper_does_not_reset_status_on_start(self):
        import inspect
        from backend.core.legacy.Task import BaseTask
        src = inspect.getsource(BaseTask.handle_task_exceptions)
        self.assertIn("self.clear_failure()", src)
        self.assertNotIn("self.reset_runtime_status()", src,
                         "执行开始不得重置 status，否则扫描会重复拉起同一任务")


class IntegerStatusProtocolGuardTest(unittest.TestCase):
    def test_base_task_has_no_current_status_protocol(self):
        root = Path(__file__).resolve().parent.parent
        src = (root / "backend" / "core" / "legacy" / "Task"
               / "BaseTask.py").read_text(encoding="utf-8")
        self.assertNotIn("def current_status", src,
                         "BaseTask 不应再暴露整数 current_status 协议")
        from backend.core.task_state import TaskStatus, task_status
        class _T:
            status = TaskStatus.READY
        self.assertIs(task_status(_T()), TaskStatus.READY)


class TaskStateTest(unittest.TestCase):
    def test_runtime_state_failure(self):
        state = TaskRuntimeState()
        self.assertIs(state.status, TaskStatus.WAITING)
        state.mark_failed({"scope": "task"}, "元素缺失")
        self.assertIs(state.status, TaskStatus.FAILED)
        self.assertTrue(state.snapshot_fields()["failed"])
        self.assertEqual(state.snapshot_fields()["status_name"], "failed")
        state.reset()
        self.assertIs(state.status, TaskStatus.WAITING)
        self.assertFalse(state.snapshot_fields()["failed"])

    def test_queue_uses_task_status_enum(self):
        from backend.services.scheduler_service import PriorityQueue

        task = _Task("A")
        queue = PriorityQueue()
        queue.enqueue(task)
        self.assertTrue(queue.update_task_status("A", 0))
        self.assertIs(task.status, TaskStatus.RUNNING)
        self.assertEqual(queue.get_tasks_by_status(0), [task])
        self.assertTrue(queue.update_task_status("A", TaskStatus.READY))
        self.assertIs(task.status, TaskStatus.READY)
        self.assertEqual(int(task.status), 1)

    def test_scan_skips_failed_task_without_alert_store(self):
        class _Svc:
            task_queue = _Queue([_Task("A", TaskStatus.FAILED)])
            task_failure_store = None

        self.assertTrue(ScanLoop._is_failed(_Svc(), "A"))
        class _Svc2:
            task_queue = _Queue([_Task("B", TaskStatus.WAITING)])
            task_failure_store = None

        self.assertFalse(ScanLoop._is_failed(_Svc2(), "B"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
