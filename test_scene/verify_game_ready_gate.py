# -*- coding: utf-8 -*-
"""回归：启动就绪门禁（等"可操作画面"，自动点「开始游戏」，**不重启火影**）。

用户第十二轮：一键启动把火影拉起来后立即起调度器，画面还停在登录页/加载页，
任务当场就开始点 → 等待画面稳定超时，严重时触发 watchdog。门禁在起任务前
等"可识别且非登录页"的画面，登录页会自动点「开始游戏」；超预算则**不启动**
（一键启动本来就在重启游戏，再重启只会打转）。

这里用假 device/operationer 驱动，不连真设备、不真的等 90 秒。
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


def _make_service(scenes, *, timeout=5.0, running=True):
    """构造一个只跑 `_ensure_game_ready` 的服务实例（绕过 __init__ 的重活）。"""

    class _Svc:
        pass

    svc = _Svc()
    svc.logger = _Logger()
    svc.running = running
    svc.config = _Config({"启动就绪等待秒": timeout})
    svc._phases = []
    svc._set_phase = lambda kind, phase, message="", **k: svc._phases.append((phase, message))
    svc._scenes = list(scenes)
    svc._clicks = []
    svc._restarts = []
    svc._read_scene_name = lambda: (svc._scenes.pop(0) if svc._scenes else "")
    svc._click_login_start = lambda: (svc._clicks.append(1), True)[1]
    # 门禁必须**不**调用重启：给它一个会记录调用的钩子，测试里断言从未被调用
    svc.device = type("_Dev", (), {"app_restart": lambda self: svc._restarts.append(1)})()
    svc._ensure_game_ready = svc_mod.SchedulerService._ensure_game_ready.__get__(svc)
    return svc


class GameReadyGateTest(unittest.TestCase):
    def setUp(self):
        self._old_interval = svc_mod.GAME_READY_INTERVAL
        self._old_confirm = svc_mod.GAME_READY_CONFIRM
        svc_mod.GAME_READY_INTERVAL = 0.0
        svc_mod.GAME_READY_CONFIRM = 2

    def tearDown(self):
        svc_mod.GAME_READY_INTERVAL = self._old_interval
        svc_mod.GAME_READY_CONFIRM = self._old_confirm

    def test_login_page_clicked_then_ready(self):
        svc = _make_service(["登录界面-开始游戏", "主场景", "主场景"])
        ok, msg = svc._ensure_game_ready()
        self.assertTrue(ok, msg)
        self.assertEqual(len(svc._clicks), 1, "登录页应自动点一次「开始游戏」")
        self.assertEqual(svc._restarts, [], "门禁不允许重启火影")
        self.assertTrue(any(p[0] == "start:game" for p in svc._phases),
                        "要有阶段文案让 UI 显示进展")

    def test_requires_two_stable_frames(self):
        svc = _make_service(["主场景", "任务集会所", "任务集会所"])
        ok, _ = svc._ensure_game_ready()
        self.assertTrue(ok)
        # 换场景算重置：前两帧不同 → 第 2、3 帧才凑够连续 2 帧
        self.assertEqual(len(svc._clicks), 0)

    def test_timeout_reports_reason_without_restart(self):
        svc = _make_service(["未知场景"] * 40, timeout=1.0)
        ok, msg = svc._ensure_game_ready()
        self.assertFalse(ok)
        self.assertIn("火影未进入可识别画面", msg)
        self.assertIn("请确认已登录", msg)
        self.assertEqual(svc._restarts, [], "即使超时也不能重启火影（用户明确要求）")

    def test_click_is_capped(self):
        svc = _make_service(["登录界面-开始游戏"] * 20, timeout=1.0)
        ok, _ = svc._ensure_game_ready()
        self.assertFalse(ok)
        self.assertLessEqual(len(svc._clicks), svc_mod.GAME_LOGIN_CLICK_LIMIT,
                             "点不动时不能无限点")

    def test_stop_requested_during_wait(self):
        svc = _make_service([""] * 40, timeout=5.0, running=False)
        ok, msg = svc._ensure_game_ready()
        self.assertFalse(ok)
        self.assertIn("取消", msg, "等待期间用户点了停止 → 立刻退出")

    def test_unknown_scene_does_not_count_as_ready(self):
        svc = _make_service(["未知场景"] * 40, timeout=1.0)
        ok, _ = svc._ensure_game_ready()
        self.assertFalse(ok, "未知场景不能算就绪")


class StartGateWiringTest(unittest.TestCase):
    """门禁失败必须是"启动失败"而不是"启动成功后再报错"。"""

    def test_start_code_exists_and_is_not_already_running(self):
        self.assertEqual(svc_mod.START_CODE_GAME_NOT_READY, "game_not_ready")
        outcome = svc_mod.StartOutcome(ok=False, code=svc_mod.START_CODE_GAME_NOT_READY,
                                       detail="火影未进入可识别画面")
        self.assertFalse(outcome.ok)
        self.assertFalse(outcome.already_running)

    def test_gate_runs_before_watchdog_start(self):
        import inspect

        src = inspect.getsource(svc_mod.SchedulerService.start_with_outcome)
        self.assertIn("_ensure_game_ready", src)
        self.assertLess(src.index("_ensure_game_ready"), src.index("self.watchdog.start()"),
                        "门禁必须在监视器启动之前：否则门禁期间的等待会被判成卡死")


if __name__ == "__main__":
    unittest.main(verbosity=2)
