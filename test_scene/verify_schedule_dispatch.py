"""预约按条提交。仅用内存配置、模拟时钟和假任务计划，不启动工作线程。"""
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.services.schedule_store import ConfigScheduleStore  # noqa: E402
from backend.services.start_schedule import StartSchedule  # noqa: E402
from backend.services.task_scheduler import (  # noqa: E402
    FakeTaskSchedulerBackend, TaskSchedulerService,
)


class MemoryConfig:
    def __init__(self):
        self.data = {}
        self.writable = True

    def get_config(self, key, default):
        return self.data.get(key, default)

    def mutate(self, update):
        if not self.writable:
            return False
        update(self.data)
        return True


class ScheduleCommitTest(unittest.TestCase):
    def setUp(self):
        self.configs = {cid: MemoryConfig() for cid in ("A", "B")}
        self.store = ConfigScheduleStore(SimpleNamespace(
            get_config=self.configs.get,
            list_configs=lambda: [{"id": cid} for cid in self.configs]))
        self.backend = FakeTaskSchedulerBackend()
        self.tasks = TaskSchedulerService(self.backend)
        self.now = datetime(2026, 12, 25, 8)
        self.first = self.now + timedelta(minutes=1)
        self.second = self.first + timedelta(minutes=1)
        self.fired = []
        self.sched = self.restart()

    def restart(self):
        sched = StartSchedule(
            fire=lambda entry: self.fired.append(entry["config_id"]),
            now_fn=lambda: self.now, store=self.store, task_scheduler=self.tasks)
        sched.ensure_worker = Mock()
        sched.load_from_store()
        return sched

    def test_once_write_failure_does_not_repeat_after_restart(self):
        entry = self.sched.add("A", self.first)
        self.now = self.second
        self.configs["A"].writable = False
        with self.assertLogs("StartSchedule", level="ERROR"):
            due = self.sched.check_due()
        preserved = entry["task_name"] in self.backend.tasks
        self.configs["A"].writable = True
        restarted = self.restart()
        restarted.check_due()
        self.assertEqual(self.fired, ["A"])
        self.assertEqual(due, [])
        self.assertTrue(preserved)
        self.assertNotIn(entry["task_name"], self.backend.tasks)
        self.assertEqual(self.restart().list(), [])

    def test_failed_daily_retries_without_blocking_other_account(self):
        a = self.sched.add("A", self.first, mode="daily")
        b = self.sched.add("B", self.second)
        self.now = self.second + timedelta(days=3)
        self.configs["A"].writable = False
        with self.assertLogs("StartSchedule", level="ERROR"):
            due = self.sched.check_due()
        self.assertEqual(self.fired, ["B"])
        self.assertEqual(due, [b])
        self.assertEqual(self.sched.list(), [a])
        self.configs["A"].writable = True
        self.assertEqual(self.sched.check_due(), [a])
        self.assertEqual(self.fired, ["B", "A"])
        self.assertEqual(self.sched.check_due(), [])
        self.assertEqual(self.restart().list()[0]["at"], self.first + timedelta(days=4))
        self.assertIn(a["task_name"], self.backend.tasks)

    def test_cancel_during_previous_launch_skips_later_daily(self):
        a = self.sched.add("A", self.first)
        b = self.sched.add("B", self.second, mode="daily")
        self.now = self.second
        cancelled = []

        def launch(entry):
            self.fired.append(entry["config_id"])
            if entry["id"] == a["id"]:
                cancelled.append(self.sched.cancel(b["id"]))

        self.sched.configure(launch)
        due = self.sched.check_due()
        self.assertEqual(cancelled, [True])
        self.assertEqual(self.fired, ["A"])
        self.assertEqual(due, [a])
        self.assertEqual(self.restart().list(), [])
        self.assertEqual(self.backend.tasks, {})

    def test_stop_during_first_launch_leaves_second_for_restart(self):
        a = self.sched.add("A", self.first)
        b = self.sched.add("B", self.second)
        self.now = self.second

        def launch(entry):
            self.fired.append(entry["config_id"])
            self.sched.stop()

        self.sched.configure(launch)
        self.assertEqual(self.sched.check_due(), [a])
        self.assertEqual(self.fired, ["A"])
        self.assertIn(b["task_name"], self.backend.tasks)
        self.assertEqual(self.restart().check_due(), [b])
        self.assertEqual(self.fired, ["A", "B"])

    def test_second_check_does_not_start_b_while_a_is_running(self):
        self.sched.add("A", self.first)
        self.sched.add("B", self.second)
        self.now = self.second

        def launch(entry):
            self.fired.append(entry["config_id"])
            if entry["config_id"] == "A":
                self.sched.check_due()
                self.fired.append("A done")

        self.sched.configure(launch)
        self.sched.check_due()
        self.assertEqual(self.fired, ["A", "A done", "B"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
