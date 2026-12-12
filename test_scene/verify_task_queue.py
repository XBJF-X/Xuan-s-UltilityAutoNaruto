# -*- coding: utf-8 -*-
"""v0.20 回归：任务池 TaskQueue（有序队列，替代 heapq 最小堆）。"""
from __future__ import annotations

import sys
import threading
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.task_state import TaskStatus  # noqa: E402
from backend.services.scheduler.task_queue import TaskQueue  # noqa: E402


class _Task:
    def __init__(self, name, priority=0, created=None, status=TaskStatus.WAITING):
        self.task_name = name
        self.current_priority = priority
        self.base_priority = priority
        self.create_time = created or datetime(2026, 1, 1)
        self.status = status

    def __lt__(self, other):
        if self.current_priority != other.current_priority:
            return self.current_priority < other.current_priority
        return self.create_time < other.create_time


class TaskQueueTest(unittest.TestCase):
    def test_enqueue_is_sorted_by_existing_priority_rule(self):
        queue = TaskQueue()
        queue.enqueue(_Task("B", 5, datetime(2026, 1, 1)))
        queue.enqueue(_Task("A", 1, datetime(2026, 1, 2)))
        queue.enqueue(_Task("C", 5, datetime(2025, 12, 31)))
        self.assertEqual([t.task_name for t in queue.ordered_tasks()],
                         ["A", "C", "B"],
                         "先按 current_priority，再按 create_time")

    def test_duplicate_name_replaces_old_object(self):
        queue = TaskQueue()
        old = _Task("A", 1)
        new = _Task("A", 9)
        queue.enqueue(old)
        queue.enqueue(new)
        self.assertEqual(len(queue), 1)
        self.assertIs(queue.get_task("A"), new)
        self.assertEqual([t for t in queue.ordered_tasks()], [new])

    def test_status_update_does_not_reorder(self):
        queue = TaskQueue()
        a = _Task("A", 1)
        b = _Task("B", 2)
        queue.enqueue(a)
        queue.enqueue(b)
        self.assertTrue(queue.update_task_status("A", 0))
        self.assertIs(a.status, TaskStatus.RUNNING)
        self.assertEqual([t.task_name for t in queue.ordered_tasks()], ["A", "B"])
        self.assertEqual(queue.get_tasks_by_status(0), [a])
        self.assertEqual(queue.get_tasks_by_status(2), [b])
        self.assertFalse(queue.update_task_status("missing", 0))

    def test_clear_and_len(self):
        queue = TaskQueue()
        queue.enqueue(_Task("A"))
        self.assertFalse(queue.is_empty())
        self.assertEqual(len(queue), 1)
        queue.clear()
        self.assertTrue(queue.is_empty())
        self.assertEqual(len(queue), 0)
        self.assertIsNone(queue.get_task("A"))

    def test_concurrent_status_updates_are_safe(self):
        queue = TaskQueue()
        for i in range(40):
            queue.enqueue(_Task(f"T{i}", i))
        errors = []

        def worker():
            try:
                for _ in range(50):
                    for i in range(40):
                        queue.update_task_status(f"T{i}", (i + 1) % 3)
            except Exception as e:  # pragma: no cover
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(
            len(queue.get_tasks_by_status(0))
            + len(queue.get_tasks_by_status(1))
            + len(queue.get_tasks_by_status(2)), 40)

    def test_production_has_no_heap_implementation(self):
        src = (ROOT / "backend" / "services" / "scheduler_service.py").read_text(
            encoding="utf-8")
        self.assertNotIn("heapq", src)
        self.assertNotIn("PriorityQueue", src)
        self.assertNotIn("self.task_queue.heap", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
