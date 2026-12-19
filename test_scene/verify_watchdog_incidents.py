# -*- coding: utf-8 -*-
"""v0.18 监视器事故判定与恢复流程回归（纯离线：假设备/假识别器，不碰真实模拟器）。

覆盖：
1. 「无法识别」判定：未知 60s + 画面最近 30s 静止 → UNRECOGNIZED；
   未知 60s 但画面在动 → 不告警；未知 180s 硬上限 → 告警；
2. 「画面停滞」：已知场景静止 60s → 探针点击 → 仍静止才 PICTURE_FROZEN；
   探针后画面恢复变化 → 不告警；
3. 截图连续失败 → EMULATOR_FROZEN；
4. 冷启动冻结：suspend 期间不判事故、连续两帧已知场景自动解冻、attach 保留冻结、
   wait_recognizable 成功/超时；
5. 恢复流程：L1 脱困成功即结束；L1 无响应 → L2 重启游戏；L2 失败 → L3 启停模拟器；
   全失败 → L4 记录系统条幅 + 通知 + request_stop；
6. 连续"有响应但恢复不了" → 判 XUAN 自身问题；
7. 恢复门闩：并发进入被拒绝；`ScanLoop.scan` 在恢复期间不启动新任务；
8. 心跳语义：未知场景累计、已知场景清零。
"""
from _factories import bare_new
import logging
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.services import watchdog_service as wd  # noqa: E402
from backend.services.scheduler.failure_store import SYSTEM_KEY, TaskFailureStore  # noqa: E402
from backend.services.scheduler.recovery import RecoveryController  # noqa: E402
from backend.services.scheduler.scan_loop import ScanLoop  # noqa: E402

LOGGER = logging.getLogger("verify.watchdog")
LOGGER.setLevel(logging.DEBUG)


def _frame(value: int):
    return np.full((90, 160), value, dtype=np.uint8)


class _FakeConfig:
    def __init__(self, **values):
        self.values = values

    def get_config(self, key, default=None):
        return self.values.get(key, default)


class _FakeRecognizer:
    """画面均值 < 50 → 未知场景；否则主场景。"""

    def scene(self, frame, bool_debug=False, hint=None):
        return "未知场景" if float(np.asarray(frame).mean()) < 50 else "主场景"


class _FakeDevice:
    def __init__(self, frames=None):
        self.frames = list(frames or [_frame(0)])
        self.caps = 0
        self.package_name = "com.tencent.KiHan"
        self.current_app_package = self.package_name
        self.stop_calls = 0
        self.start_calls = 0
        self.reconnect_calls = 0
        self.restart_calls = 0

    def screen_cap(self):
        value = self.frames[min(self.caps, len(self.frames) - 1)]
        self.caps += 1
        return value

    def stop_emulator(self):
        self.stop_calls += 1
        return True

    def start_emulator(self):
        self.start_calls += 1
        return True

    def restart_emulator(self):
        self.restart_calls += 1
        return True

    def reconnect(self):
        self.reconnect_calls += 1
        return True


class _FakeOperationer:
    def __init__(self, device, on_click=None):
        self.device = device
        self.recognizer = _FakeRecognizer()
        self.scene_graph = SimpleNamespace(get_element=lambda scene, name: None)
        self.on_click = on_click
        self.clicks = 0

    @contextmanager
    def ignoring_stop(self):
        yield

    def search_and_click(self, *args, **kwargs):
        self._click()
        return False

    def click_and_wait(self, *args, **kwargs):
        self._click()
        return False

    def _click(self):
        self.clicks += 1
        if self.on_click is not None:
            self.on_click()

    def app_restart(self):
        self.restart_count = getattr(self, "restart_count", 0) + 1

    def app_start(self):
        self.start_count = getattr(self, "start_count", 0) + 1


def _make_watchdog(frames=None, config=None, on_freeze=None):
    device = _FakeDevice(frames)
    operationer = _FakeOperationer(device)
    watchdog = wd.TimeoutWatchdog(
        config=config or _FakeConfig(),
        device=device,
        operationer=operationer,
        logger=LOGGER,
        on_freeze=on_freeze or (lambda event: None),
    )
    watchdog._current_task = SimpleNamespace(task_name="编号任务", attach_watchdog=lambda w: None,
                                             detach_watchdog=lambda: None)
    watchdog.probe_wait = lambda: 0.0
    return watchdog, device, operationer


def _freeze_now(monkeypatch_sleep=True):
    """让探针/等待里的 time.sleep 立即返回。"""
    return mock.patch.object(wd.time, "sleep", lambda _s: None)


class UnrecognizedTest(unittest.TestCase):
    def test_unknown_60s_static_30s_raises(self):
        events = []
        watchdog, _device, _op = _make_watchdog(
            frames=[_frame(0)], on_freeze=events.append)
        watchdog._unknown_since = wd.time.monotonic() - 61
        watchdog._static_since = wd.time.monotonic() - 31
        watchdog._last_frame = _frame(0)
        with _freeze_now():
            watchdog._check_once()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].level, wd.FreezeLevel.UNRECOGNIZED)
        self.assertIn("无法识别", events[0].detail)

    def test_unknown_but_animating_waits_for_hard_cap(self):
        events = []
        watchdog, device, _op = _make_watchdog(frames=[_frame(0)], on_freeze=events.append)
        watchdog._unknown_since = wd.time.monotonic() - 100
        watchdog._static_since = wd.time.monotonic() - 5
        watchdog._last_frame = _frame(99)  # 画面在变
        with _freeze_now():
            watchdog._check_once()
        self.assertEqual(events, [], "画面在动且未到硬上限时不应告警")

        watchdog._unknown_since = wd.time.monotonic() - 181
        with _freeze_now():
            watchdog._check_once()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].level, wd.FreezeLevel.UNRECOGNIZED)


class StaticPictureTest(unittest.TestCase):
    def test_static_known_scene_probe_no_response_raises(self):
        events = []
        watchdog, _device, _op = _make_watchdog(frames=[_frame(200)], on_freeze=events.append)
        watchdog._static_since = wd.time.monotonic() - 61
        watchdog._last_frame = _frame(200)
        with _freeze_now():
            watchdog._check_once()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].level, wd.FreezeLevel.PICTURE_FROZEN)

    def test_probe_click_recovers_picture(self):
        events = []
        watchdog, device, _op = _make_watchdog(frames=[_frame(200)], on_freeze=events.append)
        watchdog._static_since = wd.time.monotonic() - 61
        watchdog._last_frame = _frame(200)
        # 探针点击后下一张截图明显不同 → 误报解除
        device.frames = [_frame(200), _frame(10)]
        with _freeze_now():
            watchdog._check_once()
        self.assertEqual(events, [])

    def test_capture_failures_raise_emulator_frozen(self):
        events = []
        watchdog, device, _op = _make_watchdog(frames=[None], on_freeze=events.append)
        device.frames = [None]
        with _freeze_now():
            for _ in range(3):
                watchdog._check_once()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].level, wd.FreezeLevel.EMULATOR_FROZEN)


class StaticPictureExemptionTest(unittest.TestCase):
    """任务声明允许长时间静止的已知场景：不判 PICTURE_FROZEN/不探针，其他检测保留。"""

    def test_dongri_task_declares_home_static_scene(self):
        from backend.core.legacy.Task.DongRiYanHuaJi import DongRiYanHuaJi

        task = bare_new(DongRiYanHuaJi)
        self.assertIn("冬日烟花季-主页", task.static_picture_scenes)
        self.assertTrue(task.allows_static_picture("冬日烟花季-主页"))
        self.assertFalse(task.allows_static_picture("主场景"))
        self.assertFalse(task.allows_static_picture("冬日烟花季-点燃免费爆竹"),
                         "初始弹窗若长时间不动仍应被正常检测")
        self.assertEqual(task.task_max_duration.total_seconds(), 3 * 3600)

    def test_declared_scene_skips_probe_and_freezes_only_that_scene(self):
        from backend.core.legacy.Task.DongRiYanHuaJi import DongRiYanHuaJi

        events, probes = [], []
        watchdog, _device, _op = _make_watchdog(
            frames=[_frame(200)], on_freeze=events.append)
        task = bare_new(DongRiYanHuaJi)
        task.task_name = "冬日烟花季"
        watchdog._current_task = task
        watchdog._probe_and_still_static = (
            lambda _ref: probes.append(1) or True)
        watchdog.heartbeat("冬日烟花季-主页")
        watchdog._static_since = wd.time.monotonic() - 61
        watchdog._last_frame = _frame(200)
        with _freeze_now():
            watchdog._check_once()
        self.assertEqual(events, [], "冬日烟花季主页静止属于任务设计内等待")
        self.assertEqual(probes, [], "允许静止场景不应做探针点击")
        self.assertLess(watchdog.get_status()["static_seconds"], 5.0,
                        "豁免期间应重置静止计时，离开后重新累计 60s")

        # 离开声明场景后（主场景）仍按既有的 60s + 探针校验判 PICTURE_FROZEN
        watchdog.heartbeat("主场景")
        watchdog._static_since = wd.time.monotonic() - 61
        watchdog._last_frame = _frame(200)
        with _freeze_now():
            watchdog._check_once()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].level, wd.FreezeLevel.PICTURE_FROZEN)
        self.assertEqual(probes, [1])

        # 再次进入声明场景：不因旧告警状态/旧计时误触发（重置后正常跳过）
        events.clear()
        watchdog._awaiting_recovery = False
        watchdog.heartbeat("冬日烟花季-主页")
        watchdog._static_since = wd.time.monotonic() - 61
        watchdog._last_frame = _frame(200)
        with _freeze_now():
            watchdog._check_once()
        self.assertEqual(events, [])

    def test_static_picture_scenes_attr_fallback_without_method(self):
        """兼容只带 static_picture_scenes 的轻量任务对象/测试替身。"""
        events = []
        watchdog, _device, _op = _make_watchdog(
            frames=[_frame(200)], on_freeze=events.append)
        watchdog._current_task = SimpleNamespace(
            task_name="轻量任务", static_picture_scenes=("冬日烟花季-主页",))
        watchdog._last_scene = "冬日烟花季-主页"
        watchdog._static_since = wd.time.monotonic() - 61
        watchdog._last_frame = _frame(200)
        with _freeze_now():
            watchdog._check_once()
        self.assertEqual(events, [])

    def test_exempt_scene_still_raises_emulator_frozen_on_capture_failures(self):
        """静止豁免只跳过 PICTURE_FROZEN；截图连续失败仍应告警恢复。"""
        from backend.core.legacy.Task.DongRiYanHuaJi import DongRiYanHuaJi

        events = []
        watchdog, device, _op = _make_watchdog(
            frames=[None], on_freeze=events.append)
        task = bare_new(DongRiYanHuaJi)
        task.task_name = "冬日烟花季"
        watchdog._current_task = task
        watchdog.heartbeat("冬日烟花季-主页")
        device.frames = [None]
        with _freeze_now():
            for _ in range(3):
                watchdog._check_once()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].level, wd.FreezeLevel.EMULATOR_FROZEN)

    def test_default_task_without_declaration_still_raises(self):
        """未声明静止豁免的普通任务：原 PICTURE_FROZEN 行为不变。"""
        events = []
        watchdog, _device, _op = _make_watchdog(
            frames=[_frame(200)], on_freeze=events.append)
        watchdog._last_scene = "主场景"
        watchdog._static_since = wd.time.monotonic() - 61
        watchdog._last_frame = _frame(200)
        with _freeze_now():
            watchdog._check_once()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].level, wd.FreezeLevel.PICTURE_FROZEN)


class SuspendTest(unittest.TestCase):
    def test_suspend_blocks_check(self):
        events = []
        watchdog, _device, _op = _make_watchdog(frames=[_frame(0)], on_freeze=events.append)
        watchdog.suspend("game-restart")
        watchdog._unknown_since = wd.time.monotonic() - 300
        with _freeze_now():
            watchdog._check_once()
        self.assertEqual(events, [], "冻结期间不得判任何事故")

    def test_two_known_heartbeats_resume(self):
        watchdog, _device, _op = _make_watchdog()
        watchdog.suspend("game-restart")
        watchdog.heartbeat("主场景")
        self.assertTrue(watchdog.is_suspended(), "单帧不足以防抖")
        watchdog.heartbeat("主场景")
        self.assertFalse(watchdog.is_suspended())

    def test_attach_keeps_suspension(self):
        watchdog, _device, _op = _make_watchdog()
        watchdog.suspend("emulator-restart", max_seconds=120)
        task = SimpleNamespace(task_name="T", attach_watchdog=lambda w: None,
                               detach_watchdog=lambda: None)
        watchdog.attach_task(task)
        self.assertTrue(watchdog.is_suspended(), "任务启动不应提前解冻")

    def test_wait_recognizable_success_and_timeout(self):
        watchdog, device, _op = _make_watchdog(frames=[_frame(200)])
        self.assertTrue(watchdog.wait_recognizable(timeout=5, confirm_frames=2))
        self.assertFalse(watchdog.is_suspended())

        watchdog2, device2, _op2 = _make_watchdog(frames=[_frame(0)])

        class _Clock:
            t = 0.0

            def monotonic(self):
                return self.t

            def sleep(self, seconds):
                self.t += float(seconds)

        clock = _Clock()
        with mock.patch.object(wd.time, "monotonic", clock.monotonic), \
                mock.patch.object(wd.time, "sleep", clock.sleep):
            self.assertFalse(watchdog2.wait_recognizable(timeout=2))
        self.assertFalse(watchdog2.is_suspended(), "超时也必须解冻")

    def test_heartbeat_unknown_accumulates_known_clears(self):
        watchdog, _device, _op = _make_watchdog()
        watchdog.heartbeat("未知场景")
        self.assertIsNotNone(watchdog._unknown_since)
        watchdog.heartbeat("未知含X场景")
        self.assertIsNotNone(watchdog._unknown_since, "未知组互换不重置计时")
        watchdog.heartbeat("主场景")
        self.assertIsNone(watchdog._unknown_since)


class _FakeFailureStore(TaskFailureStore):
    pass


class _FakeService:
    def __init__(self, watchdog=None):
        self.logger = LOGGER
        self.config = _FakeConfig()
        self.watchdog = watchdog
        self.device = None
        self.operationer = None
        self.task_queue = SimpleNamespace(get_tasks_by_status=lambda status: [])
        self.executor = mock.Mock()
        self.failure_store = TaskFailureStore(SimpleNamespace(logger=LOGGER))
        self.notifications = []
        self.stop_requests = []
        self.snapshots = 0
        self._recovery = False
        self._gate_lock = __import__("threading").Lock()

    def begin_recovery(self):
        with self._gate_lock:
            if self._recovery:
                return False
            self._recovery = True
            return True

    def end_recovery(self):
        with self._gate_lock:
            self._recovery = False

    @property
    def recovery_in_progress(self):
        return self._recovery

    def _notify_user(self, title, message):
        self.notifications.append((title, message))

    def request_stop(self, reason):
        self.stop_requests.append(reason)

    def _push_snapshot(self):
        self.snapshots += 1

    def _wait_clicker_stopped(self, task):
        pass

    def _join_task_threads(self, tasks, timeout=5.0):
        pass


class RecoveryControllerTest(unittest.TestCase):
    def _controller(self, *, escape=(True, True), restart_game=True, restart_emu=True):
        watchdog = mock.Mock()
        watchdog.is_recognizable.return_value = True
        watchdog.wait_recognizable.return_value = False
        watchdog.capture_small.return_value = _frame(0)
        watchdog.changed.return_value = False
        service = _FakeService(watchdog)
        service.device = _FakeDevice([_frame(0)])
        service.operationer = _FakeOperationer(service.device)
        controller = RecoveryController(service)
        controller._escape_sequence = mock.Mock(return_value=escape)
        controller._restart_game = mock.Mock(return_value=restart_game)
        controller._restart_emulator = mock.Mock(return_value=restart_emu)
        return controller, service

    def _event(self, level=wd.FreezeLevel.UNRECOGNIZED):
        return wd.FreezeEvent(level=level, task_name="编号任务", detail="测试")

    def test_escape_success_skips_restarts(self):
        controller, service = self._controller(escape=(True, True))
        self.assertTrue(controller.handle(self._event()))
        controller._restart_game.assert_not_called()
        self.assertEqual(service.stop_requests, [])
        self.assertFalse(service.recovery_in_progress)
        self.assertEqual(service.failure_store.snapshot(), [])

    def test_escape_no_response_escalates_to_game_restart(self):
        controller, service = self._controller(escape=(False, False),
                                               restart_game=True)
        self.assertTrue(controller.handle(self._event()))
        controller._restart_game.assert_called_once()

    def test_background_game_restarts_without_escape_clicks(self):
        controller, service = self._controller(escape=(True, True))
        service.device.current_app_package = "com.android.launcher"
        self.assertTrue(controller.handle(self._event()))
        controller._escape_sequence.assert_not_called()
        controller._restart_game.assert_called_once()

    def test_screen_failure_restarts_emulator_without_escape(self):
        controller, service = self._controller(escape=(True, True),
                                               restart_emu=True)
        service.device.frames = [None]
        self.assertTrue(controller.handle(self._event()))
        controller._escape_sequence.assert_not_called()
        controller._restart_emulator.assert_called_once()
        controller._restart_game.assert_not_called()

    def test_control_unhealthy_reconnects_before_escape(self):
        controller, service = self._controller(escape=(True, True))
        service.device.device_ready = False

        def _reconnect():
            service.device.device_ready = True
            return True

        service.device.reconnect = _reconnect
        self.assertTrue(controller.handle(self._event()))
        controller._escape_sequence.assert_called_once()

    def test_foreground_query_failure_keeps_escape_path(self):
        controller, service = self._controller(escape=(True, True))
        service.device.current_app_package = ""
        self.assertTrue(controller.handle(self._event()))
        controller._escape_sequence.assert_called_once()

    def test_full_failure_records_system_alert_and_stops(self):
        controller, service = self._controller(escape=(False, False),
                                               restart_game=False,
                                               restart_emu=False)
        self.assertFalse(controller.handle(self._event()))
        self.assertEqual(len(service.stop_requests), 1)
        self.assertIn("自动恢复失败", service.stop_requests[0])
        alerts = service.failure_store.snapshot()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["key"], SYSTEM_KEY)
        self.assertEqual(len(service.notifications), 1)
        self.assertGreaterEqual(service.snapshots, 1)

    def test_second_concurrent_handle_rejected(self):
        controller, service = self._controller()
        service._recovery = True
        self.assertFalse(controller.handle(self._event()))
        controller._escape_sequence.assert_not_called()

    def test_xuan_fault_when_repeatedly_responsive(self):
        controller, service = self._controller(escape=(False, True),
                                               restart_game=False,
                                               restart_emu=False)
        controller.tracker.stats.streak = 3
        controller.tracker.stats.responsive_streak = 3
        controller.tracker.stats.restart_issued = 0
        reason = controller._failure_reason(self._event(), wd.FreezeLevel.PICTURE_FROZEN)
        self.assertIn("XUAN 自身问题", reason)

    def test_level_routing_skips_escape_for_picture_frozen(self):
        controller, service = self._controller(restart_game=True)
        controller.handle(self._event(wd.FreezeLevel.PICTURE_FROZEN))
        controller._escape_sequence.assert_not_called()
        controller._restart_game.assert_called_once()


class GateTest(unittest.TestCase):
    def test_scan_skips_while_recovery_running(self):
        service = SimpleNamespace(running=True, recovery_in_progress=True,
                                  logger=LOGGER)
        loop = ScanLoop(service)
        loop.scan()
        self.assertFalse(loop.scanning, "恢复期间 scan 应直接返回")

    def test_real_service_gate(self):
        from backend.services.scheduler_service import SchedulerService
        import threading
        service = bare_new(SchedulerService)
        service._lock = threading.Lock()
        service._recovery_in_progress = False
        self.assertTrue(service.begin_recovery())
        self.assertTrue(service.recovery_in_progress)
        self.assertFalse(service.begin_recovery())
        service.end_recovery()
        self.assertFalse(service.recovery_in_progress)


if __name__ == "__main__":
    unittest.main(verbosity=2)
