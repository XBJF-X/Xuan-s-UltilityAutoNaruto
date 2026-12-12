# -*- coding: utf-8 -*-
"""回归：启动就绪门禁（批次 A 已抽为独立 GameReadyGate）。

门禁行为（用户第十二轮确认）：
- 等“可操作画面”，登录页自动点「开始游戏」，**不重启火影**；
- 未知/加载页只等待，不按秒数失败，也不盲点中央；
- 输入通道未就绪时不消耗点击次数，并主动请求重建；
- 只有用户停止调度器才取消。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services import scheduler_service as svc_mod  # noqa: E402
from backend.services.scheduler import game_ready_gate as gate_mod  # noqa: E402
from backend.services.scheduler.game_ready_gate import (  # noqa: E402
    GameReadyGate,
    GameReadyHooks,
)
from _factories import bare_new  # noqa: E402


class _Logger:
    def __init__(self):
        self.records = []

    def _add(self, level, msg, *args):
        try:
            text = msg % args if args else msg
        except Exception:
            text = str(msg)
        self.records.append((level, text))

    def debug(self, m, *a, **k):
        self._add("DEBUG", m, *a)

    def info(self, m, *a, **k):
        self._add("INFO", m, *a)

    def warning(self, m, *a, **k):
        self._add("WARNING", m, *a)

    def error(self, m, *a, **k):
        self._add("ERROR", m, *a)

    def getChild(self, name):        # noqa: N802
        return self


class _Hooks:
    def __init__(self, scenes, *, control_ready=True, auto_recover=False,
                 stop_after=None):
        self.scenes = list(scenes)
        self.control_ready = control_ready
        self.auto_recover = auto_recover
        self.stop_after = stop_after
        self.reads = 0
        self.taps = []
        self.clicks = []
        self.phases = []
        self.recover_calls = 0
        self.timeline = 0.0

    def read_scene_name(self):
        self.reads += 1
        if self.stop_after is not None and self.reads >= self.stop_after:
            return ""
        return self.scenes.pop(0) if self.scenes else ""

    def is_foreground(self):
        return True

    def control_ready_hook(self):
        return self.control_ready

    def recover_control(self):
        self.recover_calls += 1
        if self.auto_recover:
            self.control_ready = True

    def click_login_start(self):
        self.clicks.append(1)
        return True

    def app_start(self):
        raise AssertionError("门禁不应重启火影")

    def set_phase(self, message):
        self.phases.append(message)

    def should_cancel(self):
        return self.stop_after is not None and self.reads >= self.stop_after

    def sleep(self, seconds):
        self.timeline += max(0.0, float(seconds))

    def clock(self):
        return self.timeline


def _make_gate(scenes, **kwargs):
    hooks = _Hooks(scenes, **kwargs)
    gate = GameReadyGate(GameReadyHooks(
        read_scene_name=hooks.read_scene_name,
        is_foreground=hooks.is_foreground,
        control_ready=hooks.control_ready_hook,
        recover_control=hooks.recover_control,
        click_login_start=hooks.click_login_start,
        app_start=hooks.app_start,
        set_phase=hooks.set_phase,
        should_cancel=hooks.should_cancel,
        sleep=hooks.sleep,
        clock=hooks.clock,
    ), logger=_Logger())
    return gate, hooks


class GameReadyGateTest(unittest.TestCase):
    def setUp(self):
        self._saved = (gate_mod.GAME_READY_INTERVAL, gate_mod.GAME_READY_CONFIRM,
                       gate_mod.GAME_LOGIN_CLICK_INTERVAL,
                       gate_mod.GAME_LOGIN_CLICK_LIMIT,
                       gate_mod.GAME_CONTROL_RECOVER_INTERVAL)
        gate_mod.GAME_READY_INTERVAL = 0.0
        gate_mod.GAME_READY_CONFIRM = 2
        gate_mod.GAME_LOGIN_CLICK_INTERVAL = 0.0
        gate_mod.GAME_LOGIN_CLICK_LIMIT = 5
        gate_mod.GAME_CONTROL_RECOVER_INTERVAL = 0.0

    def tearDown(self):
        (gate_mod.GAME_READY_INTERVAL, gate_mod.GAME_READY_CONFIRM,
         gate_mod.GAME_LOGIN_CLICK_INTERVAL,
         gate_mod.GAME_LOGIN_CLICK_LIMIT,
         gate_mod.GAME_CONTROL_RECOVER_INTERVAL) = self._saved

    def test_login_page_clicked_then_ready(self):
        gate, hooks = _make_gate(["登录界面-开始游戏", "主场景", "主场景"])
        result = gate.ensure_ready()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(len(hooks.clicks), 1, "登录页应自动点一次「开始游戏」")
        self.assertTrue(hooks.phases, "要有阶段文案让 UI 显示进展")

    def test_requires_two_stable_frames(self):
        gate, hooks = _make_gate(["主场景", "任务集会所", "任务集会所"])
        result = gate.ensure_ready()
        self.assertTrue(result.ok)
        self.assertEqual(len(hooks.clicks), 0)

    def test_unknown_scene_waits_without_restart(self):
        gate, hooks = _make_gate(["未知场景"] * 40, stop_after=6)
        result = gate.ensure_ready()
        self.assertFalse(result.ok)
        self.assertIn("取消", result.message)

    def test_click_is_capped(self):
        gate, hooks = _make_gate(["登录界面-开始游戏"] * 20, stop_after=20)
        result = gate.ensure_ready()
        self.assertFalse(result.ok)
        self.assertLessEqual(len(hooks.clicks), gate_mod.GAME_LOGIN_CLICK_LIMIT)

    def test_stop_requested_during_wait(self):
        gate, hooks = _make_gate([""] * 40, stop_after=1)
        result = gate.ensure_ready()
        self.assertFalse(result.ok)
        self.assertIn("取消", result.message)

    def test_unknown_with_x_scene_is_playable(self):
        """未知含X场景可点 X 关掉，属于可操作场景，不能一直等。"""
        gate, _hooks = _make_gate(["未知含X场景", "未知含X场景"])
        result = gate.ensure_ready()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(gate.last_name, "未知含X场景")

    def test_unknown_scene_does_not_count_as_ready(self):
        gate, _hooks = _make_gate(["未知场景"] * 40, stop_after=5)
        self.assertFalse(gate.ensure_ready().ok)

    def test_unknown_scene_does_not_tap_center(self):
        gate, hooks = _make_gate(["未知场景", "未知场景", "登录界面-开始游戏",
                                  "主场景", "主场景"])
        result = gate.ensure_ready()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(hooks.taps, [], "未知画面不能点屏幕中央")

    def test_login_click_waits_for_control(self):
        gate, hooks = _make_gate(["登录界面-开始游戏"] * 6, stop_after=6,
                                 control_ready=False)
        self.assertFalse(gate.ensure_ready().ok)
        self.assertEqual(hooks.clicks, [], "控制实例未就绪时不该发起点「开始游戏」")

        gate2, hooks2 = _make_gate(["登录界面-开始游戏", "主场景", "主场景"])
        self.assertTrue(gate2.ensure_ready().ok)
        self.assertEqual(len(hooks2.clicks), 1)

    def test_gate_actively_recovers_control(self):
        gate, hooks = _make_gate(["登录界面-开始游戏", "登录界面-开始游戏",
                                  "主场景", "主场景"],
                                 control_ready=False, auto_recover=True)
        result = gate.ensure_ready()
        self.assertTrue(result.ok, result.message)
        self.assertGreaterEqual(hooks.recover_calls, 1)
        self.assertGreaterEqual(len(hooks.clicks), 1)

    def test_login_clicks_are_spaced(self):
        gate_mod.GAME_LOGIN_CLICK_INTERVAL = 30.0
        gate, hooks = _make_gate(["登录界面-开始游戏"] * 20, stop_after=20)
        self.assertFalse(gate.ensure_ready().ok)
        self.assertEqual(len(hooks.clicks), 1, "间隔内的重复点击要跳过")


class StartGateWiringTest(unittest.TestCase):
    def test_start_code_exists_and_is_not_already_running(self):
        self.assertEqual(svc_mod.START_CODE_GAME_NOT_READY, "game_not_ready")
        outcome = svc_mod.StartOutcome(
            ok=False, code=svc_mod.START_CODE_GAME_NOT_READY,
            detail="火影未进入可识别画面")
        self.assertFalse(outcome.ok)
        self.assertFalse(outcome.already_running)

    def test_gate_has_no_wall_clock_deadline(self):
        import inspect

        src = inspect.getsource(gate_mod.GameReadyGate.ensure_ready)
        self.assertNotIn("GAME_READY_TIMEOUT", src)
        self.assertIn("while True", src)

    def test_service_delegates_to_gate_and_runs_before_watchdog(self):
        import inspect

        src = inspect.getsource(svc_mod.SchedulerService._ensure_game_ready)
        self.assertIn("game_ready_gate", src)
        start_src = inspect.getsource(svc_mod.SchedulerService.start_with_outcome)
        self.assertIn("_ensure_game_ready", start_src)
        self.assertLess(start_src.index("_ensure_game_ready"),
                        start_src.index("self.watchdog.start()"))


class ServiceFactoryWiringTest(unittest.TestCase):
    def test_game_ready_gate_property_builds_once(self):
        """回归：_collaborator 不能再给已绑定 factory 多传一个 self（启动崩溃）。"""
        import logging
        svc = bare_new(svc_mod.SchedulerService,
                       logger=logging.getLogger("verify.gate.factory"))
        gate = svc.game_ready_gate
        self.assertIsInstance(gate, GameReadyGate)
        self.assertIs(gate, svc.game_ready_gate, "协作者必须懒加载且只构造一次")


if __name__ == "__main__":
    unittest.main(verbosity=2)
