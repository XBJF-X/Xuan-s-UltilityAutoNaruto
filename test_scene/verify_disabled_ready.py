"""账号任务关闭与派发的回归测试。只用内存配置与记录调用的执行器。"""
import logging
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.core.scheduler.planner import TaskPlanner  # noqa: E402
from backend.core.task_state import TaskStatus  # noqa: E402
from backend.services.scheduler.activation_manager import ActivationManager  # noqa: E402
from backend.services.scheduler.scan_loop import ScanLoop  # noqa: E402
from backend.services.scheduler.task_queue import TaskQueue  # noqa: E402
from backend.services.scheduler.task_state_store import TaskStateStore  # noqa: E402

NOW = datetime(2026, 12, 25, 8)


class Task:
    def __init__(self, name, priority):
        self.task_name = name
        self.base_priority = priority
        self.status = TaskStatus.WAITING
        self.next_execute_time = NOW
        self.is_activated = True
        self.force_execute_now = self.ignore_time_window = False

    def __lt__(self, other):
        return self.base_priority < other.base_priority


class DisableReadyTest(unittest.TestCase):
    def setUp(self):
        self.a, self.b = Task("A", 1), Task("B", 2)
        queue = TaskQueue()
        queue.enqueue(self.a)
        queue.enqueue(self.b)

        def save(name, key, value):
            self.assertEqual(key, "是否启用")
            queue.get_task(name).is_activated = value
            return True

        self.svc = svc = SimpleNamespace(
            config=SimpleNamespace(
                config_type="持久", set_task_base_config=save,
                get_task_base_config=lambda name, *_: queue.get_task(name).is_activated),
            task_queue=queue, planner=TaskPlanner(), executor=Mock(), run_once=False,
            logger=logging.getLogger("verify.disabled_ready"),
            task_failure_store=SimpleNamespace(is_failed=lambda name: False, clear=Mock()),
            on_task_state_change=Mock(), _push_snapshot=Mock(), _notify_account_idle=Mock())
        store = TaskStateStore(svc)
        svc._sync_task_state = store.sync_task_state
        svc._update_task_status = store.update_task_status
        self.manager = svc.activation_manager = ActivationManager(svc)
        self.scan = ScanLoop(svc)

    def test_disable_ready_before_previous_task_finishes(self):
        self.scan.execute(self.scan.plan(NOW))
        self.assertIs(self.b.status, TaskStatus.READY)
        self.b.force_execute_now = self.b.ignore_time_window = True
        self.assertTrue(self.manager.toggle("B", False))
        self.assertIs(self.b.status, TaskStatus.WAITING)
        self.assertFalse(self.b.force_execute_now or self.b.ignore_time_window)
        self.a.next_execute_time = NOW + timedelta(days=1)
        self.svc._update_task_status("A", TaskStatus.WAITING)
        self.scan.execute(self.scan.plan(NOW))
        self.svc.executor.start_task.assert_called_once_with(self.a)

    def test_disabled_ready_does_not_block_other_candidates(self):
        self.a.status = TaskStatus.READY
        self.a.is_activated = False
        self.scan.execute(self.scan.plan(NOW))
        self.svc.executor.start_task.assert_called_once_with(self.b)

    def test_stale_mark_ready_and_start(self):
        commands = self.scan.plan(NOW)
        self.assertIn(("mark_ready", self.a), commands)
        self.assertIn(("start", self.a), commands)
        self.manager.toggle("A", False)
        self.scan.execute(commands)
        self.assertIs(self.a.status, TaskStatus.WAITING)
        self.svc.executor.start_task.assert_not_called()

    def test_disable_between_mark_ready_and_start(self):
        commands = self.scan.plan(NOW)
        self.scan.execute([c for c in commands if c[0] == "mark_ready"])
        self.assertIs(self.a.status, TaskStatus.READY)
        self.manager.toggle("A", False)
        self.scan.execute([c for c in commands if c[0] == "start"])
        self.svc.executor.start_task.assert_not_called()

    def test_stale_preempt_does_not_interrupt_worker(self):
        self.a.status, self.b.status = TaskStatus.READY, TaskStatus.RUNNING
        commands = self.scan.plan(NOW)
        self.assertIn(("preempt", self.b, self.a), commands)
        self.manager.toggle("A", False)
        self.scan.execute(commands)
        self.svc.executor.stop_task.assert_not_called()

    def test_disabled_candidate_does_not_leave_deferred_preempt(self):
        self.a.status, self.b.status = TaskStatus.READY, TaskStatus.RUNNING
        self.b.battle_in_progress = True
        commands = self.scan.plan(NOW)
        self.assertIn(("defer_preempt", self.b, self.a), commands)
        self.manager.toggle("A", False)
        self.scan.execute(commands)
        self.svc.executor.stop_task.assert_not_called()
        self.assertFalse(getattr(self.b, "_preempt_deferred_to", ""))

    def test_match_started_after_plan_defers_until_next_check(self):
        self.a.status, self.b.status = TaskStatus.READY, TaskStatus.RUNNING
        commands = self.scan.plan(NOW)
        self.assertIn(("preempt", self.b, self.a), commands)
        self.b.battle_in_progress = True
        self.scan.execute(commands)
        self.svc.executor.stop_task.assert_not_called()
        self.assertEqual(self.b._preempt_deferred_to, "A")
        self.b.battle_in_progress = False
        self.scan.execute(self.scan.plan(NOW))
        self.svc.executor.stop_task.assert_called_once_with(self.b)
        self.assertFalse(self.b._preempt_deferred_to)

    def test_running_waits_for_worker_ack(self):
        self.a.status = TaskStatus.RUNNING
        self.manager.toggle("A", False)
        self.svc.executor.stop_task.assert_called_once_with(self.a)
        self.assertIs(self.a.status, TaskStatus.RUNNING)
        self.scan.execute(self.scan.plan(NOW))
        self.svc.executor.start_task.assert_not_called()

    def test_save_failure_preserves_state_and_sends_no_success_event(self):
        self.a.status = TaskStatus.READY
        self.a.force_execute_now = True
        self.manager.temp_activated_tasks["A"] = False
        self.svc.config.set_task_base_config = Mock(return_value=False)
        self.assertFalse(self.manager.toggle("A", False))
        self.assertTrue(self.a.is_activated and self.a.force_execute_now)
        self.assertIs(self.a.status, TaskStatus.READY)
        self.assertIn("A", self.manager.temp_activated_tasks)
        self.svc.on_task_state_change.assert_not_called()
        self.svc._push_snapshot.assert_not_called()
        self.svc.executor.stop_task.assert_not_called()

    def test_temporary_activation_still_runs_and_restores(self):
        self.a.is_activated = False
        self.assertTrue(self.manager.ensure_runnable("A"))
        self.scan.execute(self.scan.plan(NOW))
        self.svc.executor.start_task.assert_called_once_with(self.a)
        self.manager.restore_one(self.a)
        self.assertFalse(self.a.is_activated)

    def test_preset_does_not_use_account_dispatch_guard(self):
        self.svc.run_once = self.svc.running = True
        self.a.is_activated = False
        self.svc.preset_runner = runner = Mock()
        runner.next_waiting_entry.return_value = {"name": "A", "index": 0}
        runner.is_name_failed.return_value = False
        runner.entries = [{"name": "A"}]
        self.scan.scan()
        self.svc.executor.start_task.assert_called_once_with(self.a)


if __name__ == "__main__":
    unittest.main(verbosity=2)
