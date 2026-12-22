# -*- coding: utf-8 -*-
"""P4 回归：Manager 唯一同步停机原语、ERROR/正常停止资源与就绪重置、
模拟器关闭先于 stop_done 释放租约、一键启动链互斥协调。"""
from __future__ import annotations

import ast
import logging
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _factories import bare_new  # noqa: E402

from backend.core.scheduler.state import SchedulerStatus, SchedulerState  # noqa: E402
from backend.services.scheduler.stop_sequence import StopSequence  # noqa: E402
from backend.services.scheduler_manager import SchedulerManager  # noqa: E402
from backend.services.scheduler_service import StartOutcome  # noqa: E402


class _ReleaseManager:
    def __init__(self):
        self.releases = 0

    def release(self):
        self.releases += 1


class _StopThing:
    def __init__(self):
        self.stops = 0

    def stop(self):
        self.stops += 1


class _Readiness:
    def __init__(self):
        self.resets = 0

    def reset(self):
        self.resets += 1


class _Queue:
    def __init__(self):
        self.tasks = []

    def get_tasks_by_status(self, status):
        return list(self.tasks)


class _Executor:
    def __init__(self):
        self.watchdog = object()
        self.stopped = []

    def stop_task(self, task):
        self.stopped.append(task)

    def set_watchdog(self, watchdog):
        self.watchdog = watchdog


class _Store:
    def __init__(self):
        self.reset_calls = 0

    def reset_tasks(self):
        self.reset_calls += 1


class _CleanupService:
    """StopSequence 所需的最小服务形状（真实生命周期/资源语义）。"""

    def __init__(self, status=SchedulerStatus.ERROR):
        self.logger = logging.getLogger("verify.lifecycle.p4")
        self.state = SchedulerState()
        self.state.start_succeeded(1)
        if status is SchedulerStatus.ERROR:
            self.state.fail_runtime("boom")
        self._lock = threading.RLock()
        self._stop_done_event = threading.Event()
        self._stop_done_error = ""
        self._stop_reason = ""
        self.started_at = None
        self.run_once = False
        self.on_status_change = None
        self._pending_activate_tasks = []
        self._recovery_in_progress = False
        self.device = SimpleNamespace(
            control_manager=_ReleaseManager(), screen_manager=_ReleaseManager())
        self.watchdog = _StopThing()
        self.operationer = _StopThing()
        self.transition_manager = object()
        self.task_queue = _Queue()
        self.executor = _Executor()
        self.task_state_store = _Store()
        self._device_readiness_instance = _Readiness()
        self.calls = []
        self.ocr_notes = []
        self.close_hook = None

    # StopSequence 步骤钩子
    def _restore_all_temp_activations(self):
        pass

    def _set_phase(self, kind, phase, message=""):
        self.calls.append(("phase", kind, phase))

    def notify_run_state(self, *args, **kwargs):
        pass

    def _wait_clicker_stopped(self, task, timeout=3.0):
        return True

    def _join_task_threads(self, tasks, timeout=5.0):
        return []

    def _shutdown_clicker_engine(self):
        self.calls.append(("shutdown_clicker",))

    def _ensure_no_stale_contacts(self, reason):
        self.calls.append(("stale", reason))
        return True

    def _reset_once_progress(self):
        pass

    def _system_sample(self, tag):
        pass

    def _note_ocr_running(self, running):
        self.ocr_notes.append(bool(running))

    def _maybe_release_ocr(self, reason):
        self.calls.append(("ocr_release", reason))

    def _push_snapshot(self):
        pass

    def _release_device(self):
        self.calls.append(("release_device",))
        self.watchdog = None
        self.device = None
        self._device_readiness_instance.reset()

    def _finish_lifecycle(self, kind, error=""):
        self.calls.append(("finish_lifecycle", kind, error))
        self.state.finish_stop("stop:failed" if error else "stop:done",
                               error=error)

    def _mark_stop_done(self, error=""):
        self.calls.append(("mark_stop_done", error))
        self._stop_done_error = error
        self._stop_done_event.set()

    def _reset_stop_done(self):
        self._stop_done_error = ""
        self._stop_done_event.clear()

    def _close_emulator_before_stop_done(self):
        self.calls.append(("close_emulator",))
        if self.close_hook is not None:
            self.close_hook()


class _ActiveFake:
    """支持真实异步启停线程与可控收尾闸门的生命周期替身。"""

    def __init__(self, serial="emulator-5560", *, block_stop=False,
                 stop_fails=False):
        self.serial = serial
        self.running = False
        self.status = "idle"
        self.device = None
        self._start_thread = None
        self._stop_thread = None
        self._stop_done_event = threading.Event()
        self._stop_done_error = ""
        self.cancel = threading.Event()
        self.stop_entered = threading.Event()
        self.stop_gate = threading.Event()
        if not block_stop:
            self.stop_gate.set()
        self.stop_fails = stop_fails
        self.start_calls = 0
        self.stop_calls = 0
        self.device = object()

    def configured_serial(self):
        return self.serial

    def active_serial(self):
        return self.serial

    def get_status(self):
        return {"status": self.status, "running": self.running}

    def start_async(self):
        self.start_calls += 1
        self.status = "starting"
        self.device = object()

        def work():
            self.cancel.wait(2)

        self._start_thread = threading.Thread(target=work, daemon=True)
        self._start_thread.start()
        return StartOutcome(ok=True, code="accepted")

    def stop_async(self, reason=""):
        self.stop_calls += 1
        self._stop_done_event.clear()
        self.cancel.set()

        def work():
            try:
                self.stop_entered.set()
                self.stop_gate.wait(2)
                if self.stop_fails:
                    self._stop_done_error = "模拟器关闭失败"
                    return
                start = self._start_thread
                if start is not None and start is not threading.current_thread():
                    start.join(0.5)
                self.running = False
                self.status = "done"
                self.device = None
            finally:
                self._stop_done_event.set()

        self._stop_thread = threading.Thread(target=work, daemon=True)
        self._stop_thread.start()
        return StartOutcome(ok=True, code="accepted")

    def wait_stop_done(self):
        self._stop_done_event.wait(2)
        return not bool(self._stop_done_error)


class ManagerStopPrimitiveTest(unittest.TestCase):
    def test_destroy_starting_cancels_and_waits_before_discard_release(self):
        manager = SchedulerManager()
        svc = _ActiveFake(block_stop=True)
        manager.put("Config_1", svc)
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        return_value=SimpleNamespace(actual_serial="", conflict=None,
                                                     note="")):
            self.assertTrue(manager.reserve_serial("Config_1", "emulator-5560") is None)
            self.assertTrue(manager.start_scheduler("Config_1").ok)
        self.assertTrue(svc._start_thread.is_alive())
        result = []
        destroy_thread = threading.Thread(
            target=lambda: result.append(manager.destroy("Config_1",
                                                         stop_thread_wait=2.0)),
            daemon=True)
        destroy_thread.start()
        self.assertTrue(svc.stop_entered.wait(1.0))
        self.assertTrue(svc.cancel.is_set(), "STARTING 销毁必须触发取消信号")
        self.assertIsNotNone(manager.peek("Config_1"),
                             "收尾未完成不得提前 discard")
        self.assertIn("Config_1", manager.serial_leases(),
                      "收尾未完成不得提前释放租约")
        rejected = manager.start_scheduler("Config_1")
        self.assertFalse(rejected.ok)
        self.assertIn("销毁", rejected.detail)
        svc.stop_gate.set()
        destroy_thread.join(2.0)
        self.assertEqual(result, [True])
        self.assertIsNone(manager.peek("Config_1"))
        self.assertNotIn("Config_1", manager.serial_leases())
        self.assertFalse(svc._start_thread.is_alive())
        self.assertFalse(svc._stop_thread.is_alive())
        # 同串口可再次启动
        manager.put("Config_1", _ActiveFake())
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        return_value=SimpleNamespace(actual_serial="", conflict=None,
                                                     note="")):
            self.assertTrue(manager.reserve_serial("Config_1", "emulator-5560") is None)

    def test_stop_failure_retains_instance_and_lease(self):
        manager = SchedulerManager()
        svc = _ActiveFake(stop_fails=True)
        manager.put("Config_1", svc)
        self.assertIsNone(manager.reserve_serial("Config_1", "emulator-5560"))
        svc.running = True
        svc.status = "running"
        ok = manager.destroy("Config_1", stop_thread_wait=1.0)
        self.assertFalse(ok)
        self.assertIs(manager.peek("Config_1"), svc)
        self.assertIn("Config_1", manager.serial_leases(),
                      "停止收尾失败必须保留租约")

    def test_shutdown_all_covers_starting_stopping_error_and_shared_deadline(self):
        manager = SchedulerManager()
        stuck = _ActiveFake(block_stop=True)
        manager.put("Stuck", stuck)
        self.assertIsNone(manager.reserve_serial("Stuck", "emulator-5560"))
        stuck.status = "starting"
        good = _ActiveFake()
        good.running = True
        good.status = "running"
        manager.put("Good", good)
        self.assertIsNone(manager.reserve_serial("Good", "emulator-5561"))
        started = time.monotonic()
        failed = manager.shutdown_all("程序退出", timeout=0.25)
        elapsed = time.monotonic() - started
        self.assertEqual(failed, ["Stuck"])
        self.assertLess(elapsed, 1.5)
        self.assertIsNotNone(manager.peek("Stuck"))
        self.assertIn("Stuck", manager.serial_leases())
        self.assertIsNone(manager.peek("Good"))
        self.assertNotIn("Good", manager.serial_leases())
        stuck.stop_gate.set()

    def test_error_stop_async_cleanup_is_not_reported_as_not_running(self):
        from backend.services.scheduler_service import SchedulerService

        svc = bare_new(SchedulerService)
        svc.logger = logging.getLogger("verify.lifecycle.p4.error")
        svc.running = False
        svc._start_thread = None
        svc._stop_thread = None
        svc._life_lock = threading.RLock()
        svc._lock = threading.RLock()
        svc.state = SchedulerState()
        svc.state.fail_runtime("boom")
        svc.device = SimpleNamespace(control_manager=_ReleaseManager(),
                                     screen_manager=_ReleaseManager())
        svc.watchdog = None
        svc.operationer = None
        svc.transition_manager = None
        svc._task_state_store_instance = _Store()
        svc._task_state_store_instance.state = SchedulerState()
        svc._task_state_store_instance.state.fail_runtime("boom")
        svc._note_ocr_running = lambda running: None
        svc._lifecycle_status = lambda: svc.state.status
        svc._set_phase = lambda *a, **k: None
        svc._push_snapshot = lambda: None
        seen = []
        svc.stop = lambda reason="": (seen.append(reason), svc._mark_stop_done(""),
                                      svc.state.stop_finished())[0]
        outcome = svc.stop_async("清理 ERROR")
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.code, "accepted")
        svc._stop_thread.join(1.0)
        self.assertEqual(seen, ["清理 ERROR"])


class ErrorAndReadinessCleanupTest(unittest.TestCase):
    def test_error_loop_death_cleanup_releases_all_resources_and_keeps_error(self):
        svc = _CleanupService(SchedulerStatus.ERROR)
        seq = StopSequence(svc)
        error = seq.cleanup_after_error("扫描循环异常退出")
        self.assertEqual(error, "")
        self.assertIs(svc.state.status, SchedulerStatus.ERROR)
        self.assertEqual(svc.device, None)
        self.assertEqual(svc.operationer, None)
        self.assertEqual(svc.watchdog, None)
        self.assertEqual(svc.task_state_store.reset_calls, 1)
        self.assertEqual(svc._device_readiness_instance.resets, 1)
        self.assertIn(False, svc.ocr_notes)
        self.assertIn(("shutdown_clicker",), svc.calls)
        self.assertTrue(svc._stop_done_event.is_set())
        self.assertTrue(any(c[0] == "mark_stop_done" for c in svc.calls))

    def test_explicit_stop_sequence_on_error_runs_idempotent_cleanup(self):
        svc = _CleanupService(SchedulerStatus.ERROR)
        seq = StopSequence(svc)
        self.assertTrue(seq.run("异常清理"))
        self.assertIs(svc.state.status, SchedulerStatus.IDLE)
        self.assertIsNone(svc.device)
        self.assertEqual(svc.task_state_store.reset_calls, 1)
        self.assertEqual(svc._device_readiness_instance.resets, 1)
        self.assertTrue(svc._stop_done_event.is_set())
        # 幂等第二次不再错误报告为已成功清理
        self.assertFalse(seq.run("重复"))

    def test_normal_stop_resets_readiness_and_closes_before_stop_done(self):
        svc = _CleanupService(SchedulerStatus.RUNNING)
        entered = threading.Event()
        gate = threading.Event()

        def hook():
            entered.set()
            gate.wait(2)

        svc.close_hook = hook
        seq = StopSequence(svc)
        worker = threading.Thread(target=lambda: seq.run("正常停止"), daemon=True)
        worker.start()
        self.assertTrue(entered.wait(1.0))
        self.assertFalse(svc._stop_done_event.is_set(),
                         "模拟器关闭完成前不得置 stop_done/释放租约")
        gate.set()
        worker.join(2.0)
        self.assertIs(svc.state.status, SchedulerStatus.IDLE)
        self.assertEqual(svc._device_readiness_instance.resets, 1,
                         "正常停止必须释放设备并重置 readiness，不能残留 READY")
        self.assertTrue(svc._stop_done_event.is_set())
        close_idx = svc.calls.index(("close_emulator",))
        done_idx = next(i for i, c in enumerate(svc.calls) if c[0] == "mark_stop_done")
        self.assertLess(close_idx, done_idx)


class LaunchChainCoordinatorTest(unittest.TestCase):
    def setUp(self):
        from backend.api import device as device_api
        self.api = device_api
        self.api._LAUNCH_STATE.clear()
        self.api._LAUNCH_THREADS.clear()
        self.addCleanup(self.api._LAUNCH_STATE.clear)
        self.addCleanup(self.api._LAUNCH_THREADS.clear)
        self.addCleanup(lambda: [t.join(1.0) for t in list(self.api._LAUNCH_THREADS.values())])
        self.pending_patch = mock.patch.object(
            self.api, "_global_action_pending", return_value=False)
        self.pending_patch.start()
        self.addCleanup(self.pending_patch.stop)

    def test_manual_double_request_single_chain_then_reusable_after_done(self):
        entered = threading.Event()
        gate = threading.Event()
        calls = []

        def fake_chain(config_id):
            calls.append(config_id)
            entered.set()
            gate.wait(2)
            self.api._launch_update(config_id, phase="done", ok=True,
                                    message="完成", step="done")

        with mock.patch.object(self.api, "_run_launch_chain", side_effect=fake_chain):
            first = self.api.request_launch_chain("Config_1", "manual")
            self.assertTrue(first["ok"])
            self.assertTrue(first["accepted"])
            self.assertTrue(entered.wait(1.0))
            second = self.api.request_launch_chain("Config_1", "manual")
            self.assertTrue(second["ok"])
            self.assertTrue(second["already_running"])
            self.assertEqual(calls, ["Config_1"], "双击/并发只能启动一条链")
            gate.set()
            state = self.api._wait_launch_complete("Config_1")
            self.assertTrue(state["ok"])
            self.assertEqual(state["phase"], "done")
            third = self.api.request_launch_chain("Config_1", "manual")
            self.assertTrue(third["ok"])
            self.assertTrue(third["accepted"])
            self.api._wait_launch_complete("Config_1")
            self.assertEqual(calls, ["Config_1", "Config_1"],
                             "完成后占用必须释放，可再次启动")

    def test_global_pending_and_running_scheduler_reject_without_running_chain(self):
        called = []
        with mock.patch.object(self.api, "_run_launch_chain",
                               side_effect=lambda cid: called.append(cid)):
            with mock.patch.object(self.api, "_global_action_pending",
                                   return_value=True):
                res = self.api.request_launch_chain("Config_1")
            self.assertTrue(res["rejected"])
            self.assertFalse(res["ok"])
            self.assertIn("全局", res["message"])
            from backend.api import scheduler as scheduler_api
            fake_sched = SimpleNamespace(
                running=True, get_status=lambda: {"status": "running"})
            fake_manager = SimpleNamespace(global_action_pending=False,
                                           peek=lambda cid: fake_sched)
            with mock.patch.object(scheduler_api, "scheduler_manager", fake_manager):
                res2 = self.api.request_launch_chain("Config_1")
            self.assertTrue(res2["rejected"])
            self.assertIn("调度器", res2["message"])
        self.assertEqual(called, [], "拒绝时绝不能调用控制器/启动链")

    def test_exception_releases_occupancy_and_logs_error_state(self):
        with mock.patch.object(self.api, "_run_launch_chain",
                               side_effect=RuntimeError("炸了")), \
                mock.patch.object(self.api.config_service, "get_config",
                                  return_value=None):
            res = self.api.request_launch_chain("Config_E", "manual")
            self.assertTrue(res["accepted"])
            state = self.api._wait_launch_complete("Config_E")
        self.assertFalse(state["ok"])
        self.assertEqual(state["phase"], "error")
        self.assertNotIn("Config_E", self.api._LAUNCH_THREADS)
        with mock.patch.object(self.api, "_run_launch_chain",
                               side_effect=lambda cid: self.api._launch_update(
                                   cid, phase="done", ok=True)):
            again = self.api.request_launch_chain("Config_E", "manual")
            self.assertTrue(again["accepted"])
            self.api._wait_launch_complete("Config_E")

    def test_scheduled_and_manual_race_only_one_chain(self):
        entered = threading.Event()
        gate = threading.Event()
        calls = []

        def fake_chain(config_id):
            calls.append(config_id)
            entered.set()
            gate.wait(2)
            self.api._launch_update(config_id, phase="done", ok=True,
                                    message="完成", step="done")

        with mock.patch.object(self.api, "_run_launch_chain", side_effect=fake_chain):
            scheduled = threading.Thread(
                target=self.api._scheduled_fire,
                args=({"config_id": "Config_S", "at": "12:00",
                       "start_scheduler": False},), daemon=True)
            scheduled.start()
            self.assertTrue(entered.wait(1.0))
            manual = self.api.request_launch_chain("Config_S", "manual")
            self.assertTrue(manual["already_running"])
            gate.set()
            scheduled.join(2.0)
            self.assertEqual(calls, ["Config_S"])
            self.assertFalse(self.api._LAUNCH_THREADS.get("Config_S") is not None
                             and self.api._LAUNCH_THREADS["Config_S"].is_alive())


class ProcessAndExitHelperTest(unittest.TestCase):
    def test_main_and_coordinator_exit_use_hidden_helper_with_returncode(self):
        rels = [
            "backend/main.py",
            "backend/services/run_finished_coordinator.py",
        ]
        for rel in rels:
            src = (ROOT / rel).read_text(encoding="utf-8")
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                self.assertFalse(
                    isinstance(fn, ast.Attribute)
                    and isinstance(fn.value, ast.Name)
                    and fn.value.id == "subprocess"
                    and fn.attr in ("run", "Popen", "call", "check_output"),
                    f"{rel}:{node.lineno} 仍直接调用 subprocess")
        from backend.services import run_finished_coordinator as coord
        with mock.patch("xuan_process.run_hidden",
                        return_value=SimpleNamespace(returncode=0)) as runner:
            self.assertTrue(coord._default_shutdown())
        self.assertEqual(runner.call_args.args[0], ["shutdown", "/s", "/t", "0"])
        with mock.patch("xuan_process.run_hidden",
                        return_value=SimpleNamespace(returncode=1)):
            self.assertFalse(coord._default_shutdown())


if __name__ == "__main__":
    unittest.main(verbosity=2)
