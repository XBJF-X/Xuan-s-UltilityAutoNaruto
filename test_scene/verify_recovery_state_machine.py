# -*- coding: utf-8 -*-
"""恢复链状态机回归：条件驱动，不依赖固定等待秒数。"""
from __future__ import annotations

import contextlib
import logging
import os
import sys
import unittest
from types import SimpleNamespace

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

from backend.core.legacy.Screen.emulator_state import EmulatorRuntimeState  # noqa: E402
from backend.services.scheduler.recovery_state import (  # noqa: E402
    RecoveryBudgetExceeded,
    RecoveryCancelled,
    RecoveryPhase,
    RecoveryStateMachine,
)


class _Logger:
    def __init__(self):
        self.lines = []

    def info(self, msg, *args, **kwargs):
        self.lines.append(str(msg % args if args else msg))

    def warning(self, msg, *args, **kwargs):
        self.lines.append(str(msg % args if args else msg))

    def error(self, msg, *args, **kwargs):
        self.lines.append(str(msg % args if args else msg))

    def debug(self, msg, *args, **kwargs):
        self.lines.append(str(msg % args if args else msg))


class _Device:
    def __init__(self):
        self.serial = "emulator-5560"
        self.package_name = "com.tencent.KiHan"
        self.present = True
        self.booted = True
        self.ready = False
        self.stop_calls = 0
        self.start_calls = 0
        self.reconnect_calls = 0

    def emulator_state(self):
        return EmulatorRuntimeState(
            supported=True, present=self.present, booted=self.booted,
            window_ready=self.present,
        )

    def stop_emulator(self):
        self.stop_calls += 1
        self.present = False
        self.booted = False
        self.ready = False
        return True

    def start_emulator(self):
        self.start_calls += 1
        self.present = True
        self.booted = True       # 模拟启动后系统很快完成；另有测试覆盖一直不 boot
        self.ready = False
        return True

    def restart_emulator(self):
        return True

    def reconnect(self):
        self.reconnect_calls += 1
        self.ready = True
        return True

    def device_ready_for_use(self):
        return bool(self.present and self.booted and self.ready)

    @property
    def current_app_package(self):
        return self.package_name


class _Operationer:
    def __init__(self):
        self.app_restarts = 0
        self.app_starts = 0

    @contextlib.contextmanager
    def ignoring_stop(self):
        yield

    def app_restart(self):
        self.app_restarts += 1

    def app_start(self):
        self.app_starts += 1


class _FakeEmulatorController:
    """统一 EmulatorController 替身：通过设备状态变化模拟外部可观察结果。"""

    supported = True

    def __init__(self, device):
        self.device = device

    def stop(self):
        ok = bool(self.device.stop_emulator())
        return ok, "" if ok else "stop failed"

    def start(self):
        ok = bool(self.device.start_emulator())
        return ok, "" if ok else "start failed"


class _Watchdog:
    def __init__(self):
        self.scenes = ["主场景", "主场景"]
        self.clicks = 0

    def read_scene_name(self):
        return self.scenes.pop(0) if self.scenes else "主场景"

    def is_playable_scene(self, name):
        return name == "主场景"


class _Service:
    def __init__(self):
        self._clicked = 0

    def _click_login_start(self):
        self._clicked += 1
        return True


class _Controller:
    def __init__(self):
        self.logger = _Logger()
        self.device = _Device()
        self.operationer = _Operationer()
        self.watchdog = _Watchdog()
        self.service = _Service()
        self.stop_requested = False

    def _shutdown_pending(self):
        return self.stop_requested

    def _game_package(self):
        return self.device.package_name


class RecoveryStateMachineTest(unittest.TestCase):
    def test_emulator_restart_waits_for_observable_states(self):
        controller = _Controller()
        machine = RecoveryStateMachine(
            controller, poll_interval=0.001,
            emulator_controller=_FakeEmulatorController(controller.device))
        # boot 要等 start 之后才完成
        controller.device.booted = True
        machine.restart_emulator()
        self.assertIs(machine.phase, RecoveryPhase.READY)
        self.assertEqual(controller.device.stop_calls, 1)
        self.assertEqual(controller.device.start_calls, 1)
        self.assertGreaterEqual(controller.device.reconnect_calls, 1)
        self.assertEqual(controller.operationer.app_starts, 1)
        self.assertTrue(any("wait_emulator_exit" in line
                            for line in controller.logger.lines))

    def test_boot_never_ready_hits_overall_budget(self):
        controller = _Controller()
        controller.device.booted = False
        # 让 start 后仍不 boot
        original_start = controller.device.start_emulator

        def start():
            original_start()
            controller.device.booted = False
            return True

        controller.device.start_emulator = start
        machine = RecoveryStateMachine(
            controller, budget_seconds=0.03, poll_interval=0.005,
            emulator_controller=_FakeEmulatorController(controller.device))
        with self.assertRaises(RecoveryBudgetExceeded):
            machine.restart_emulator()

    def test_user_stop_cancels(self):
        controller = _Controller()
        controller.stop_requested = True
        machine = RecoveryStateMachine(
            controller, poll_interval=0.001,
            emulator_controller=_FakeEmulatorController(controller.device))
        with self.assertRaises(RecoveryCancelled):
            machine.restart_emulator()

    def test_game_restart_clicks_login_then_ready(self):
        controller = _Controller()
        controller.watchdog.scenes = ["登录界面-开始游戏", "主场景", "主场景"]
        machine = RecoveryStateMachine(controller, poll_interval=0.001)
        self.assertTrue(machine.restart_game())
        self.assertEqual(controller.operationer.app_restarts, 1)
        self.assertEqual(controller.service._clicked, 1)
        self.assertIs(machine.phase, RecoveryPhase.READY)

    def test_stop_command_failure_is_terminal(self):
        controller = _Controller()
        controller.device.stop_emulator = lambda: False
        controller.device.restart_emulator = lambda: False
        machine = RecoveryStateMachine(
            controller, poll_interval=0.001,
            emulator_controller=_FakeEmulatorController(controller.device))
        self.assertFalse(machine.restart_emulator())
        self.assertIs(machine.phase, RecoveryPhase.FAILED)

    def test_no_legacy_wall_clock_constants(self):
        import inspect
        import backend.services.scheduler.recovery as recovery_mod
        from backend.services.scheduler import recovery_state as state_mod

        src = inspect.getsource(recovery_mod) + inspect.getsource(state_mod)
        for name in ("T_RECOVER", "EMU_STOP_TIMEOUT",
                     "DEVICE_READY_TIMEOUT", "GAME_FRONT_TIMEOUT"):
            self.assertNotIn(name, src, f"恢复链仍保留固定等待常量：{name}")


class _FailureStore:
    def __init__(self):
        self.entries = []

    def record_system(self, kind, label, reason, detail=""):
        self.entries.append((kind, label, reason, detail))
        return {}


class _BudgetService:
    def __init__(self):
        self.logger = _Logger()
        self.watchdog = None
        self.task_queue = SimpleNamespace(get_tasks_by_status=lambda *_: [])
        self.task_failure_store = _FailureStore()
        self.recovery_in_progress = True
        self.stop_reasons = []
        self.notifications = []
        self.snapshots = 0

    def begin_recovery(self):
        return True

    def end_recovery(self):
        self.recovery_in_progress = False

    def _notify_user(self, title, reason):
        self.notifications.append((title, reason))

    def _push_snapshot(self):
        self.snapshots += 1

    def request_stop(self, reason):
        self.stop_reasons.append(reason)
        self.recovery_in_progress = False


class RecoveryTrackerTest(unittest.TestCase):
    def test_stats_and_self_diagnosis(self):
        from backend.services.scheduler.recovery import (
            RECOVERY_STREAK_LIMIT, RecoveryTracker,
        )
        tracker = RecoveryTracker()
        for _ in range(RECOVERY_STREAK_LIMIT):
            tracker.begin_attempt()
            tracker.mark_responsive()
        self.assertTrue(tracker.self_diagnosis())
        self.assertEqual(tracker.stats.responsive_streak,
                         RECOVERY_STREAK_LIMIT)
        tracker.mark_restart()
        self.assertFalse(tracker.self_diagnosis())
        tracker.reset_after_recovered()
        self.assertEqual(tracker.stats.last_result, "recovered")
        self.assertEqual(tracker.stats.streak, 0)


class RecoveryBudgetTest(unittest.TestCase):
    def test_overall_budget_stops_scheduler_and_records_alert(self):
        from types import SimpleNamespace as NS
        from backend.services.scheduler import recovery as recovery_mod
        from backend.services.watchdog_service import FreezeLevel

        service = _BudgetService()
        controller = recovery_mod.RecoveryController(service)

        def _raise(event):
            raise recovery_mod.RecoveryBudgetExceeded("恢复总时长超过 10 分钟")

        controller._recover = _raise
        event = NS(level=FreezeLevel.UNRECOGNIZED, task_name="任务", scene_name="", detail="")
        ok = controller.handle(event)
        self.assertFalse(ok)
        self.assertTrue(service.stop_reasons)
        self.assertIn("10 分钟", service.stop_reasons[0])
        self.assertEqual(len(service.task_failure_store.entries), 1)
        self.assertEqual(controller.tracker.stats.last_result, "timeout")
        self.assertEqual(controller.recovery_state()["state"], "idle",
                         "恢复结束后快照不能一直挂着 ready/failed")


if __name__ == "__main__":
    logging.basicConfig(level=logging.CRITICAL)
    unittest.main(verbosity=2)
