# -*- coding: utf-8 -*-
"""批 2A 回归：调度器 per-run 取消令牌 / 队列锁 / 扫描锁（2026-12 审阅 A4）。"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.scheduler.executor import RunToken, TaskExecutor  # noqa: E402
from backend.services.scheduler.scan_loop import ScanLoop  # noqa: E402
from backend.services.scheduler_service import PriorityQueue  # noqa: E402


class _FakeTask:
    def __init__(self, name="T"):
        self.task_name = name
        self.current_status = 2
        self.stopped = ""

    def __lt__(self, other):
        return self.task_name < other.task_name

    def run(self):
        self.seen_token = self._run_token

    def stop(self, reason=""):
        self.stopped = reason


class RunTokenTest(unittest.TestCase):
    def test_start_creates_token_and_stop_cancels_it(self):
        task = _FakeTask()
        executor = TaskExecutor()
        executor.start_task(task)
        self.assertIsInstance(task.seen_token, RunToken)
        self.assertFalse(task.seen_token.cancelled)
        executor.stop_task(task, "preempt")
        self.assertTrue(task.seen_token.cancelled)
        self.assertEqual(task.stopped, "preempt")
        executor.finish_task(task)
        self.assertIsNone(task._run_token)


class QueueLockTest(unittest.TestCase):
    def test_concurrent_status_updates_do_not_raise(self):
        queue = PriorityQueue()
        for i in range(40):
            queue.enqueue(_FakeTask(f"T{i}"))
        errors = []

        def worker():
            try:
                for _ in range(50):
                    for i in range(40):
                        queue.update_task_status(f"T{i}", (i + 1) % 3)
            except Exception as e:  # pragma: no cover - 失败时把异常带回主线程
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(len(queue.get_tasks_by_status(0)) + len(queue.get_tasks_by_status(1))
                         + len(queue.get_tasks_by_status(2)), 40)


class ScanLockTest(unittest.TestCase):
    def test_second_scan_returns_immediately(self):
        class _Svc:
            running = True
            run_once = True
            recovery_in_progress = False
            logger = None

            def __init__(self):
                import logging
                self.logger = logging.getLogger("test.scan")
                self.calls = 0

        svc = _Svc()
        loop = ScanLoop(svc)
        entered = threading.Event()
        release = threading.Event()

        def slow_scan_once():
            svc.calls += 1
            entered.set()
            release.wait(2)

        loop.scan_once = slow_scan_once
        first = threading.Thread(target=loop.scan)
        first.start()
        self.assertTrue(entered.wait(1))
        started = time.time()
        loop.scan()                     # 第二线程/重入：必须立即返回
        self.assertLess(time.time() - started, 0.2)
        release.set()
        first.join(2)
        self.assertEqual(svc.calls, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
