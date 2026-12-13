# -*- coding: utf-8 -*-
"""回归：进入任务时窗口已截止，不得触发“结束后关闭模拟器/调度器”。

现场（2026-12-12 12:20:19）：要塞争夺战刚进入执行就抛
`TimeOutDeadLineError: [DeadLine]任务执行超时:2026-12-12 20:30:00`，
耗时 0.1s，却触发了任务级“结束后关闭”，停止调度器并关闭模拟器。
任务实际没有执行任何步骤，不应产生关闭动作。
"""
from __future__ import annotations

import sys
import threading
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _factories import bare_new  # noqa: E402
from backend.core.legacy.Exceptions import TimeOutDeadLineError  # noqa: E402
from backend.core.legacy.Task.BaseTask import BaseTask  # noqa: E402


class _Logger:
    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


class EntryDeadlineFinishGuardTest(unittest.TestCase):
    def _task(self, on_entry: bool):
        task = bare_new(BaseTask)
        task.logger = _Logger()
        task.task_name = "要塞争夺战"
        task._deadline_on_entry = on_entry
        task.finish_requests = []
        task.request_task_finish_func = (
            lambda source, wait_for="": task.finish_requests.append(
                (source, wait_for)))
        return task

    def test_entry_deadline_does_not_request_finish(self):
        task = self._task(True)
        BaseTask._request_task_finish.__get__(task)(wait_for_task="叛忍来袭")
        self.assertEqual(task.finish_requests, [])

    def test_normal_completion_still_requests_finish(self):
        task = self._task(False)
        BaseTask._request_task_finish.__get__(task)(wait_for_task="叛忍来袭")
        self.assertEqual(task.finish_requests,
                         [("要塞争夺战", "叛忍来袭")])

    def test_execute_marks_first_round_deadline_as_entry(self):
        """真正跑一遍 _execute 的异常包装：第 1 轮窗口校验抛 DDL → flag=True。"""
        task = bare_new(BaseTask)
        task.logger = _Logger()
        task.task_name = "要塞争夺战"
        task.callback = lambda _task: None
        task.config = types.SimpleNamespace(
            get_task_base_config=lambda *a, **k: 0, config_type="普通")
        task.operationer = types.SimpleNamespace(
            next_scene=None,
            clicker=types.SimpleNamespace(stop=lambda: None),
            stop_event=threading.Event(),
        )
        task._clear_jump_stall = lambda: None
        task._should_stop = lambda: False
        task._should_skip_window_check = lambda: False
        task._check_timeout = lambda _now: False

        def _deadline(_now):
            raise TimeOutDeadLineError("[DeadLine]任务执行超时:2026-12-12 20:30:00")

        task._check_execute_window = _deadline
        task._reset_execute_log_state = lambda: None
        task._describe_execute_start = lambda: "start"
        task._log_execute_context = lambda: None
        task.clear_failure = lambda: None
        task._cleanup_on_timeout = lambda: None
        task.schedule_next_on_timeout_deadline = lambda: None
        task.on_deadline = lambda _now: None
        task.mark_execute_error = lambda *a, **k: None
        task._record_failure = lambda _e: None
        task._log_execute_error = lambda *a, **k: None
        task._auto_screenshot = lambda _reason: True
        task._describe_execute_summary = lambda *a, **k: "summary"
        task._execute()
        self.assertTrue(task._deadline_on_entry)


if __name__ == "__main__":
    unittest.main(verbosity=2)
