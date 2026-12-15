# -*- coding: utf-8 -*-
"""后端生命周期接线：预约启动加载/启动/后台任务计划对账/关闭。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class ScheduleRuntimeWiringTest(unittest.TestCase):
    def test_start_runtime_wires_store_and_scheduler_and_reconciles(self):
        import time

        from backend import main as backend_main

        fake_sched = mock.Mock()
        fake_sched.load_from_store.return_value = 2
        fake_sched.reconcile_tasks.return_value = {
            "created": ["Xuan-ScheduleStart-x"], "deleted": [], "errors": []}
        store = mock.Mock(name="store")
        ts = mock.Mock(name="task_scheduler")
        with mock.patch.dict(backend_main._API_MODULES, {"device": object()}), \
                mock.patch("backend.services.schedule_store.ConfigScheduleStore",
                           return_value=store), \
                mock.patch("backend.services.task_scheduler.get_task_scheduler_service",
                           return_value=ts), \
                mock.patch("backend.services.start_schedule.start_schedule",
                           fake_sched):
            backend_main._start_schedule_runtime()
            for _ in range(100):
                if fake_sched.reconcile_tasks.called:
                    break
                time.sleep(0.01)
        fake_sched.configure_backing.assert_called_once_with(
            store=store, task_scheduler=ts)
        fake_sched.load_from_store.assert_called_once()
        fake_sched.start.assert_called_once()
        fake_sched.reconcile_tasks.assert_called_once()

    def test_start_runtime_skips_when_device_api_missing(self):
        from backend import main as backend_main

        fake_sched = mock.Mock()
        with mock.patch.dict(backend_main._API_MODULES, {"device": None}), \
                mock.patch("backend.services.start_schedule.start_schedule",
                           fake_sched):
            backend_main._start_schedule_runtime()
        fake_sched.configure_backing.assert_not_called()
        fake_sched.load_from_store.assert_not_called()

    def test_start_runtime_failure_is_contained(self):
        from backend import main as backend_main

        fake_sched = mock.Mock()
        fake_sched.load_from_store.side_effect = RuntimeError("config broken")
        with mock.patch.dict(backend_main._API_MODULES, {"device": object()}), \
                mock.patch("backend.services.schedule_store.ConfigScheduleStore",
                           return_value=mock.Mock()), \
                mock.patch("backend.services.task_scheduler.get_task_scheduler_service",
                           return_value=mock.Mock()), \
                mock.patch("backend.services.start_schedule.start_schedule",
                           fake_sched):
            backend_main._start_schedule_runtime()   # 不抛异常，不阻塞后端启动
        fake_sched.start.assert_not_called()

    def test_stop_runtime_stops_scheduler_and_contains_errors(self):
        from backend import main as backend_main

        fake_sched = mock.Mock()
        with mock.patch("backend.services.start_schedule.start_schedule",
                        fake_sched):
            backend_main._stop_schedule_runtime()
        fake_sched.stop.assert_called_once()

        bad = mock.Mock()
        bad.stop.side_effect = RuntimeError("boom")
        with mock.patch("backend.services.start_schedule.start_schedule", bad):
            backend_main._stop_schedule_runtime()   # 不抛异常


if __name__ == "__main__":
    unittest.main(verbosity=2)
