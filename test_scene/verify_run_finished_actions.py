# -*- coding: utf-8 -*-
"""回归：RunFinishedCoordinator（方案 B：全局结束动作）。

覆盖用户确认的语义：
- 事件只触发，每轮从 Manager 全量实时快照判断（不缓存 finished）；
- 先完成的配置后来重新启动 → 不得关机；
- 全部已启动配置非活跃后才执行全局动作；
- 单配置动作 none / close_scheduler / close_emulator；
- close_program：只关闭配置级=close_emulator 的模拟器；
- shutdown：关闭全部模拟器；失败仍继续关机；
- 未启动配置不在 Manager 实例表中，不参与。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services.run_finished_coordinator import (  # noqa: E402
    GLOBAL_CLOSE_PROGRAM,
    GLOBAL_NONE,
    GLOBAL_SHUTDOWN,
    RunFinishedCoordinator,
)
from backend.services.scheduler_runtime import (  # noqa: E402
    EVENT_FINISHED,
    RunStateEvent,
    SchedulerRuntimeSnapshot,
)


class _FakeScheduler:
    def __init__(self, config_id, *, quiescent=True, action="none", status="stopped",
                 finished_naturally=True):
        self.config_id = config_id
        self.quiescent = quiescent
        self.action = action
        self.status = status
        self.finished_naturally = finished_naturally
        self.stop_calls = []
        self.config = _FakeConfig(config_id)

    def runtime_snapshot(self):
        return {
            "config_id": self.config_id,
            "status": self.status,
            "quiescent": self.quiescent,
            "active_tasks": 0 if self.quiescent else 1,
            "pending_activation": False,
            "local_finish_action": self.action,
            "finished_naturally": self.finished_naturally,
            "generation": 1,
            "error": "",
        }

    def stop(self, reason=""):
        self.stop_calls.append(reason)
        self.quiescent = True
        self.status = "stopped"


class _FakeConfig:
    def __init__(self, config_id):
        self._id = config_id
        self.config_path = type("P", (), {"stem": config_id})()

    def get_config(self, key, default=None):
        return default


class _FakeManager:
    def __init__(self, schedulers=None):
        self._items = {s.config_id: s for s in (schedulers or [])}
        self.stop_calls = []
        self.exit_reason = ""
        self.run_finished = {}
        self._subscribers = []

    def items(self):
        return list(self._items.items())

    def peek(self, config_id):
        return self._items.get(str(config_id))

    def put(self, scheduler):
        self._items[scheduler.config_id] = scheduler

    def remove(self, config_id):
        self._items.pop(config_id, None)

    def snapshot_all(self):
        return [SchedulerRuntimeSnapshot(**s.runtime_snapshot()) for s in self._items.values()]

    def snapshot(self, config_id):
        sched = self.peek(config_id)
        return SchedulerRuntimeSnapshot(**sched.runtime_snapshot()) if sched else None

    def subscribe(self, callback):
        self._subscribers.append(callback)
        return lambda: None

    def request_stop(self, config_id, reason=""):
        self.stop_calls.append((config_id, reason))
        return True

    def wait_stop_done(self, config_id):
        return True

    def request_program_exit(self, reason):
        self.exit_reason = reason

    def set_run_finished_snapshot(self, snapshot):
        self.run_finished = dict(snapshot)


class _FakeEmulator:
    def __init__(self, *, ok=True):
        self.ok = ok
        self.calls = []

    @property
    def supported(self):
        return True

    def describe(self):
        return "fake"

    def stop(self):
        self.calls.append(1)
        return self.ok, "ok" if self.ok else "fail"


class SettingsContractTest(unittest.TestCase):
    """无旧版本兼容：只保留两个作用域的新键，旧键不得再出现。"""

    def test_default_config_has_finish_action(self):
        import json
        data = json.loads(Path(ROOT, "src", "DefaultConfig.json").read_text(encoding="utf-8"))
        self.assertEqual(data.get("结束后执行"), "none")

    def test_default_setting_has_global_finish_action(self):
        text = Path(ROOT, "src", "DefaultSetting.ini").read_text(encoding="utf-8")
        self.assertIn("结束后执行 = none", text)
        self.assertNotIn("运行结束后行为", text)
        self.assertNotIn("运行结束自动关闭模拟器", text)
        self.assertNotIn("运行结束自动关闭程序", text)

    def test_scheduler_service_reads_only_new_key(self):
        import inspect
        from backend.services.scheduler_service import SchedulerService
        src = inspect.getsource(SchedulerService.local_finish_action)
        self.assertIn("结束后执行", src)
        self.assertNotIn("运行结束后行为", src)


class CoordinatorTestBase(unittest.TestCase):
    def _make(self, schedulers, *, action=GLOBAL_NONE):
        manager = _FakeManager(schedulers)
        exit_calls = []
        shutdown_calls = []
        coordinator = RunFinishedCoordinator(
            manager,
            settings_fn=lambda: action,
            exit_fn=lambda reason: exit_calls.append(reason),
            shutdown_fn=lambda: (shutdown_calls.append(1), True)[1],
            flush_logs_fn=lambda: None,
            autostart=False,
        )
        self.addCleanup(coordinator.close)
        return manager, coordinator, exit_calls, shutdown_calls


class GlobalGateTest(CoordinatorTestBase):
    def test_created_but_unstarted_config_does_not_participate(self):
        s1 = _FakeScheduler("Config_1", quiescent=True)
        snap = s1.runtime_snapshot()
        snap["participating"] = False
        s1.runtime_snapshot = lambda: dict(snap)
        manager, coordinator, exits, _ = self._make([s1], action=GLOBAL_CLOSE_PROGRAM)
        coordinator.evaluate()
        self.assertEqual(exits, [], "仅构造未启动的配置不得触发全局动作")
        self.assertEqual(manager.stop_calls, [])

    def test_no_instances_never_acts(self):
        manager, coordinator, exits, _ = self._make([], action=GLOBAL_SHUTDOWN)
        coordinator.evaluate()
        self.assertTrue(manager.stop_calls == [])
        self.assertEqual(exits, [])
        self.assertEqual(coordinator.snapshot()["state"], "idle")

    def test_waits_for_all_quiescent(self):
        s1 = _FakeScheduler("Config_1")
        s2 = _FakeScheduler("Config_2", quiescent=False, status="running")
        manager, coordinator, exits, _ = self._make(
            [s1, s2], action=GLOBAL_CLOSE_PROGRAM)
        coordinator.evaluate()
        self.assertEqual(exits, [])
        self.assertEqual(coordinator.snapshot()["state"], "waiting")

        s2.quiescent = True
        s2.status = "stopped"
        coordinator.evaluate()
        self.assertEqual(exits, ["全部调度器运行结束"])

    def test_first_finished_restart_prevents_stale_shutdown(self):
        s1 = _FakeScheduler("Config_1")
        s2 = _FakeScheduler("Config_2", quiescent=False, status="running")
        manager, coordinator, exits, shutdowns = self._make(
            [s1, s2], action=GLOBAL_SHUTDOWN)
        coordinator.evaluate()                 # Config_1 finished, Config_2 active
        self.assertEqual(shutdowns, [])

        # Config_1 重新启动：实时快照必须让全局条件失效
        s1.quiescent = False
        s1.status = "running"
        s2.quiescent = True
        s2.status = "stopped"
        coordinator.evaluate()
        self.assertEqual(shutdowns, [])
        self.assertEqual(coordinator.snapshot()["state"], "waiting")

        s1.quiescent = True
        s1.status = "stopped"
        coordinator.evaluate()
        self.assertEqual(len(shutdowns), 1)

    def test_global_action_runs_once(self):
        s1 = _FakeScheduler("Config_1")
        manager, coordinator, exits, _ = self._make(
            [s1], action=GLOBAL_CLOSE_PROGRAM)
        coordinator.evaluate()
        coordinator.evaluate()
        self.assertEqual(len(exits), 1)

    def test_manual_stop_is_not_a_finish_event(self):
        """用户手动停止（quiescent=True 但 finished_naturally=False）不得触发结束动作。"""
        s1 = _FakeScheduler("Config_1", quiescent=True,
                            finished_naturally=False, status="stopped")
        manager, coordinator, exits, _ = self._make(
            [s1], action=GLOBAL_CLOSE_PROGRAM)
        coordinator.evaluate(events=[RunStateEvent("stopped", "Config_1", 1)])
        self.assertEqual(exits, [], "手动停止不是结束事件")
        self.assertEqual(manager.stop_calls, [])
        self.assertEqual(coordinator.snapshot()["state"], "waiting")

    def test_new_start_event_cancels_ready_action(self):
        s1 = _FakeScheduler("Config_1")
        manager, coordinator, exits, _ = self._make(
            [s1], action=GLOBAL_CLOSE_PROGRAM)
        coordinator._on_event(RunStateEvent("started", "Config_1", 1))
        coordinator.evaluate(events=[])
        self.assertEqual(exits, [])


class NaturalFinishSourceGuardTest(unittest.TestCase):
    def test_only_explicit_natural_checks_mark_finished(self):
        import inspect
        from backend.services.scheduler_service import SchedulerService
        preset = inspect.getsource(SchedulerService._notify_preset_finished)
        idle = inspect.getsource(SchedulerService._notify_account_idle)
        finish = inspect.getsource(SchedulerService._maybe_finish_account_run)
        stop = inspect.getsource(SchedulerService.stop)
        self.assertIn("_finished_naturally = True", preset)
        self.assertNotIn("_finished_naturally = True", idle,
                         "1 小时告一段落通知不得触发结束动作")
        self.assertNotIn("notify_run_state(\"finished\")", idle)
        self.assertIn("_finished_naturally = True", finish)
        self.assertIn("notify_run_state(\"finished\")", finish)
        self.assertNotIn("_finished_naturally = True", stop)


class LocalActionTest(CoordinatorTestBase):
    def _patch_emulator(self, emulator):
        from unittest.mock import patch
        return patch(
            "backend.services.emulator_control.EmulatorController.from_config",
            return_value=emulator)

    def test_close_scheduler_does_not_close_emulator(self):
        s1 = _FakeScheduler("Config_1", action="close_scheduler")
        manager, coordinator, _, _ = self._make([s1], action=GLOBAL_NONE)
        with self._patch_emulator(_FakeEmulator()) as factory:
            coordinator.evaluate(events=[RunStateEvent(EVENT_FINISHED, "Config_1", 1)])
        self.assertEqual(manager.stop_calls, [("Config_1", "运行结束：关闭本配置调度器")])
        factory.assert_not_called()

    def test_close_emulator_stops_then_closes(self):
        s1 = _FakeScheduler("Config_1", action="close_emulator")
        manager, coordinator, _, _ = self._make([s1], action=GLOBAL_NONE)
        emu = _FakeEmulator()
        with self._patch_emulator(emu):
            coordinator.evaluate(events=[RunStateEvent(EVENT_FINISHED, "Config_1", 1)])
        self.assertEqual(len(manager.stop_calls), 1)
        self.assertEqual(emu.calls, [1])

    def test_close_emulator_failure_does_not_block_global(self):
        s1 = _FakeScheduler("Config_1", action="close_emulator")
        manager, coordinator, exits, _ = self._make(
            [s1], action=GLOBAL_CLOSE_PROGRAM)
        with self._patch_emulator(_FakeEmulator(ok=False)):
            coordinator.evaluate(events=[RunStateEvent(EVENT_FINISHED, "Config_1", 1)])
        self.assertEqual(len(exits), 1, "模拟器关闭失败仍继续关程序")


class ManualProgramCloseGuardTest(unittest.TestCase):
    def test_manual_program_shutdown_does_not_invoke_coordinator(self):
        """用户关程序走 main._shutdown_schedulers → manager.shutdown_all，
        不应触发全局结束后动作（协调器只由自然结束事件驱动）。"""
        import inspect
        from backend import main as main_mod
        src = inspect.getsource(main_mod._shutdown_schedulers)
        self.assertIn("shutdown_all", src)
        self.assertNotIn("RunFinishedCoordinator", src)
        self.assertNotIn("evaluate(", src)

        from backend.services.run_finished_coordinator import RunFinishedCoordinator
        evaluate_src = inspect.getsource(RunFinishedCoordinator.evaluate)
        self.assertIn("finished_naturally", evaluate_src,
                      "全局动作必须只认自然结束")


class GlobalProgramExitTest(CoordinatorTestBase):
    def test_close_program_closes_all_emulators(self):
        """全局关闭程序不参考独立配置的结束后行为：所有模拟器都要关。"""
        s1 = _FakeScheduler("Config_1", action="close_emulator")
        s2 = _FakeScheduler("Config_2", action="close_scheduler")
        s3 = _FakeScheduler("Config_3", action="none")
        manager, coordinator, exits, _ = self._make(
            [s1, s2, s3], action=GLOBAL_CLOSE_PROGRAM)
        emus = {}

        def _factory(cfg):
            emu = _FakeEmulator()
            emus[cfg.config_path.stem] = emu
            return emu

        from unittest.mock import patch
        with patch("backend.services.emulator_control.EmulatorController.from_config",
                   side_effect=_factory):
            coordinator.evaluate()
        self.assertEqual(set(emus), {"Config_1", "Config_2", "Config_3"})
        self.assertEqual(len(exits), 1)

    def test_shutdown_closes_all_emulators_even_local_none(self):
        s1 = _FakeScheduler("Config_1", action="none")
        s2 = _FakeScheduler("Config_2", action="close_scheduler")
        manager, coordinator, exits, shutdowns = self._make(
            [s1, s2], action=GLOBAL_SHUTDOWN)
        emus = {}

        def _factory(cfg):
            emu = _FakeEmulator()
            emus[cfg.config_path.stem] = emu
            return emu

        from unittest.mock import patch
        with patch("backend.services.emulator_control.EmulatorController.from_config",
                   side_effect=_factory):
            coordinator.evaluate()
        self.assertEqual(set(emus), {"Config_1", "Config_2"})
        self.assertEqual(shutdowns, [1])
        self.assertEqual(exits, [])

    def test_shutdown_continues_when_emulator_close_fails(self):
        s1 = _FakeScheduler("Config_1", action="none")
        manager, coordinator, _, shutdowns = self._make(
            [s1], action=GLOBAL_SHUTDOWN)

        from unittest.mock import patch
        with patch("backend.services.emulator_control.EmulatorController.from_config",
                   return_value=_FakeEmulator(ok=False)):
            coordinator.evaluate()
        self.assertEqual(shutdowns, [1], "模拟器失败仍应关机（OS 兜底）")

    def test_stop_failure_aborts_global_action(self):
        s1 = _FakeScheduler("Config_1")
        manager, coordinator, exits, _ = self._make(
            [s1], action=GLOBAL_CLOSE_PROGRAM)
        manager.request_stop = lambda *a, **k: False
        coordinator.evaluate()
        self.assertEqual(exits, [])
        self.assertEqual(coordinator.snapshot()["state"], "failed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
