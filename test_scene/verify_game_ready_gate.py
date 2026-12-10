# -*- coding: utf-8 -*-
"""回归：启动就绪门禁（等"可操作画面"，自动点「开始游戏」，**不重启火影**）。

用户第十二轮：一键启动把火影拉起来后立即起调度器，画面还停在登录页/加载页，
任务当场就开始点 → 等待画面稳定超时，严重时触发 watchdog。门禁在起任务前
等"可识别且非登录页"的画面，登录页会自动点「开始游戏」；超预算则**不启动**
（一键启动本来就在重启游戏，再重启只会打转）。

这里用假 device/operationer 驱动，不连真设备、不真的等 180 秒。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services import scheduler_service as svc_mod  # noqa: E402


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

    def texts(self, level=None):
        return [t for lv, t in self.records if level is None or lv == level]


class _Config:
    def __init__(self, overrides=None):
        self._d = dict(overrides or {})

    def get_config(self, key, default=None):
        return self._d.get(key, default)


def _make_service(scenes, *, running=True, control_ready=True,
                  auto_recover=False, stop_after=None):
    """构造一个只跑 `_ensure_game_ready` 的服务实例（绕过 __init__ 的重活）。"""

    class _Svc:
        pass

    class _ControlManager:
        def __init__(self):
            self.ready = control_ready
            self.recover_calls = 0

        def recover_control(self):
            self.recover_calls += 1
            if auto_recover:
                self.ready = True
            return self.ready

    class _Device:
        def __init__(self):
            self.control_manager = _ControlManager()
            self.screen_size = (1600, 900)
            self.taps = []
            self.restarts = []

        def click(self, x, y, times=1):
            self.taps.append((x, y))
            return True

        def app_restart(self):
            self.restarts.append(1)

    svc = _Svc()
    svc.logger = _Logger()
    svc.running = running
    svc.config = _Config({})
    svc._phases = []
    svc._set_phase = lambda kind, phase, message="", **k: svc._phases.append((phase, message))
    svc._scenes = list(scenes)
    svc._clicks = []
    svc.device = _Device()
    svc._read_count = 0

    def _read_scene():
        svc._read_count += 1
        if stop_after is not None and svc._read_count >= stop_after:
            svc.running = False
            return ""
        return svc._scenes.pop(0) if svc._scenes else ""

    svc._read_scene_name = _read_scene
    svc._click_login_start = lambda: (svc._clicks.append(1), True)[1]
    svc._control_ready = lambda: svc.device.control_manager.ready
    svc._game_is_foreground = lambda: True
    svc._ensure_game_ready = svc_mod.SchedulerService._ensure_game_ready.__get__(svc)
    return svc


class GameReadyGateTest(unittest.TestCase):
    def setUp(self):
        self._saved = (svc_mod.GAME_READY_INTERVAL, svc_mod.GAME_READY_CONFIRM,
                       svc_mod.GAME_LOGIN_CLICK_INTERVAL,
                       svc_mod.GAME_LOGIN_CLICK_LIMIT,
                       svc_mod.GAME_CONTROL_RECOVER_INTERVAL)
        svc_mod.GAME_READY_INTERVAL = 0.0
        svc_mod.GAME_READY_CONFIRM = 2
        svc_mod.GAME_LOGIN_CLICK_INTERVAL = 0.0
        svc_mod.GAME_LOGIN_CLICK_LIMIT = 5
        svc_mod.GAME_CONTROL_RECOVER_INTERVAL = 0.0

    def tearDown(self):
        (svc_mod.GAME_READY_INTERVAL, svc_mod.GAME_READY_CONFIRM,
         svc_mod.GAME_LOGIN_CLICK_INTERVAL,
         svc_mod.GAME_LOGIN_CLICK_LIMIT,
         svc_mod.GAME_CONTROL_RECOVER_INTERVAL) = self._saved

    def test_login_page_clicked_then_ready(self):
        svc = _make_service(["登录界面-开始游戏", "主场景", "主场景"])
        ok, msg = svc._ensure_game_ready()
        self.assertTrue(ok, msg)
        self.assertEqual(len(svc._clicks), 1, "登录页应自动点一次「开始游戏」")
        self.assertEqual(svc.device.restarts, [], "门禁不允许重启火影")
        self.assertTrue(any(p[0] == "start:game" for p in svc._phases),
                        "要有阶段文案让 UI 显示进展")

    def test_requires_two_stable_frames(self):
        svc = _make_service(["主场景", "任务集会所", "任务集会所"])
        ok, _ = svc._ensure_game_ready()
        self.assertTrue(ok)
        # 换场景算重置：前两帧不同 → 第 2、3 帧才凑够连续 2 帧
        self.assertEqual(len(svc._clicks), 0)

    def test_unknown_scene_waits_without_restart(self):
        """未知/加载页一直等待，不按秒数失败，也不重启火影。"""
        svc = _make_service(["未知场景"] * 40, stop_after=6)
        ok, msg = svc._ensure_game_ready()
        self.assertFalse(ok)
        self.assertIn("取消", msg, "只有用户停止才退出")
        self.assertEqual(svc.device.restarts, [], "未知画面不能重启火影")

    def test_click_is_capped(self):
        svc = _make_service(["登录界面-开始游戏"] * 20, stop_after=20)
        ok, _ = svc._ensure_game_ready()
        self.assertFalse(ok)
        self.assertLessEqual(len(svc._clicks), svc_mod.GAME_LOGIN_CLICK_LIMIT,
                             "点不动时不能无限点")

    def test_stop_requested_during_wait(self):
        svc = _make_service([""] * 40, running=False)
        ok, msg = svc._ensure_game_ready()
        self.assertFalse(ok)
        self.assertIn("取消", msg, "等待期间用户点了停止 → 立刻退出")

    def test_unknown_scene_does_not_count_as_ready(self):
        svc = _make_service(["未知场景"] * 40, stop_after=5)
        ok, _ = svc._ensure_game_ready()
        self.assertFalse(ok, "未知场景不能算就绪")

    def test_unknown_scene_does_not_tap_center(self):
        """未知画面只等待，不再点屏幕中央（2026-12 用户确认：盲点没有可靠语义）。"""
        svc = _make_service(["未知场景", "未知场景", "登录界面-开始游戏",
                             "主场景", "主场景"])
        ok, msg = svc._ensure_game_ready()
        self.assertTrue(ok, msg)
        self.assertEqual(svc.device.taps, [], "未知画面不能点屏幕中央")
        self.assertFalse(hasattr(svc_mod, "GAME_UNKNOWN_TAP_LIMIT"),
                         "中央点击常量应删除")

    def test_login_click_waits_for_control(self):
        """输入通道没就绪时不要浪费点击次数（现场:连点 3 次全丢在空中）。"""
        svc = _make_service(["登录界面-开始游戏"] * 6, stop_after=6, control_ready=False)
        ok, _ = svc._ensure_game_ready()
        self.assertFalse(ok)
        self.assertEqual(svc._clicks, [], "控制实例未就绪时不该发起点「开始游戏」")

        svc2 = _make_service(["登录界面-开始游戏", "主场景", "主场景"])
        ok2, msg2 = svc2._ensure_game_ready()
        self.assertTrue(ok2, msg2)
        self.assertEqual(len(svc2._clicks), 1, "通道就绪后应立即点一次")

    def test_gate_actively_recovers_control(self):
        """输入通道失效时门禁不能干等：要主动请求重建，恢复后立即点登录。"""
        svc = _make_service(["登录界面-开始游戏", "登录界面-开始游戏",
                             "主场景", "主场景"],
                            control_ready=False, auto_recover=True)
        ok, msg = svc._ensure_game_ready()
        self.assertTrue(ok, msg)
        self.assertGreaterEqual(svc.device.control_manager.recover_calls, 1)
        self.assertGreaterEqual(len(svc._clicks), 1)

    def test_login_clicks_are_spaced(self):
        """两次「开始游戏」之间要留间隔，避免把 5 次机会在 2 秒内点完。"""
        svc_mod.GAME_LOGIN_CLICK_INTERVAL = 30.0
        svc = _make_service(["登录界面-开始游戏"] * 20, stop_after=20)
        ok, msg = svc._ensure_game_ready()
        self.assertFalse(ok)
        self.assertEqual(len(svc._clicks), 1, f"间隔内的重复点击要跳过（{msg}）")


class StartGateWiringTest(unittest.TestCase):
    """门禁失败必须是"启动失败"而不是"启动成功后再报错"。"""

    def test_start_code_exists_and_is_not_already_running(self):
        self.assertEqual(svc_mod.START_CODE_GAME_NOT_READY, "game_not_ready")
        outcome = svc_mod.StartOutcome(ok=False, code=svc_mod.START_CODE_GAME_NOT_READY,
                                       detail="火影未进入可识别画面")
        self.assertFalse(outcome.ok)
        self.assertFalse(outcome.already_running)

    def test_startup_gate_has_no_wall_clock_deadline(self):
        """启动门禁不再使用固定等待秒数/旧配置覆盖。"""
        import inspect

        src = inspect.getsource(svc_mod.SchedulerService._ensure_game_ready)
        self.assertNotIn("启动就绪等待秒", src)
        self.assertNotIn("GAME_READY_TIMEOUT", src)
        self.assertIn("while True", src)

    def test_gate_runs_before_watchdog_start(self):
        import inspect

        src = inspect.getsource(svc_mod.SchedulerService.start_with_outcome)
        self.assertIn("_ensure_game_ready", src)
        self.assertLess(src.index("_ensure_game_ready"), src.index("self.watchdog.start()"),
                        "门禁必须在监视器启动之前：否则门禁期间的等待会被判成卡死")


if __name__ == "__main__":
    unittest.main(verbosity=2)
