# -*- coding: utf-8 -*-
"""验证看门狗场景分类冻结（登录/更新/加载/停服）与“可操作场景才解冻”。

覆盖：
1. heartbeat 进入 UPDATE/LOGIN → 场景相关判定 hold；
2. 回到 NORMAL → release；
3. 冷启动 suspend 期间，版本更新页不算“可操作场景”，不能提前解冻；
4. 连续 2 帧可操作场景才解冻。
全部离线。
"""
from __future__ import annotations

import os
import sys
import unittest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

from backend.services.watchdog_service import (  # noqa: E402
    SceneCategory,
    TimeoutWatchdog,
)


class _Logger:
    def __init__(self):
        self.records = []

    def _add(self, level, msg, *args):
        try:
            text = msg % args if args else msg
        except Exception:
            text = str(msg)
        self.records.append((level, text))

    def info(self, msg, *args):
        self._add("INFO", msg, *args)

    def warning(self, msg, *args):
        self._add("WARNING", msg, *args)

    def error(self, msg, *args):
        self._add("ERROR", msg, *args)

    def debug(self, msg, *args):
        self._add("DEBUG", msg, *args)

    def getChild(self, name):  # noqa: N802
        return self


class _Config:
    def get_config(self, key, default=None):
        return default


class _Device:
    def screen_cap(self, allow_reuse=True):
        return object()


class _Task:
    task_name = "编号任务"

    def attach_watchdog(self, wd):
        pass

    def detach_watchdog(self):
        pass


def _watchdog():
    return TimeoutWatchdog(_Config(), _Device(), None, _Logger())


class UnknownWithXPlayableTest(unittest.TestCase):
    def test_unknown_with_x_is_playable_but_plain_unknown_is_not(self):
        from backend.services.watchdog_service import is_playable_scene
        self.assertTrue(is_playable_scene("未知含X场景"))
        self.assertFalse(is_playable_scene("未知场景"))
        wd = _watchdog()
        self.assertTrue(wd._is_playable_scene("未知含X场景"))


class WatchdogStateObjectTest(unittest.TestCase):
    def test_suspend_and_scene_hold_are_state_objects(self):
        from backend.services.scheduler.watchdog_state import (
            SceneHoldState, SuspensionState,
        )
        wd = _watchdog()
        wd.attach_task(_Task())
        self.assertIsInstance(wd._suspend, SuspensionState)
        self.assertIsInstance(wd._scene_hold, SceneHoldState)

        wd.suspend("restart", max_seconds=10)
        self.assertTrue(wd._suspend.active())
        self.assertEqual(wd._suspend.reason, "restart")
        self.assertGreater(wd.suspend_remaining(), 0)
        wd.resume("test")
        self.assertFalse(wd._suspend.active())

        wd.heartbeat("版本更新1")
        self.assertTrue(wd._scene_hold.active)
        self.assertEqual(wd._scene_hold.category, SceneCategory.UPDATE)
        wd.heartbeat("主场景")
        self.assertFalse(wd._scene_hold.active)

    def test_status_snapshot_uses_state_object(self):
        wd = _watchdog()
        wd.attach_task(_Task())
        wd.suspend("restart")
        status = wd.get_status()
        self.assertTrue(status["suspended"])
        self.assertEqual(status["suspend_reason"], "restart")
        self.assertIn("suspend_remaining", status)


class SceneHoldTest(unittest.TestCase):
    def test_update_scene_holds_and_normal_releases(self):
        wd = _watchdog()
        wd.attach_task(_Task())
        wd.heartbeat("版本更新1")
        self.assertTrue(wd.is_scene_held())
        self.assertIs(wd._scene_hold.category, SceneCategory.UPDATE)
        wd.heartbeat("主场景")
        self.assertFalse(wd.is_scene_held())
        self.assertIs(wd._scene_hold.category, SceneCategory.NORMAL)

    def test_login_prefix_holds(self):
        wd = _watchdog()
        wd.attach_task(_Task())
        wd.heartbeat("登录界面-开始游戏")
        self.assertTrue(wd.is_scene_held())
        self.assertIs(wd._scene_hold.category, SceneCategory.LOGIN)

    def test_unknown_scene_does_not_release_hold(self):
        wd = _watchdog()
        wd.attach_task(_Task())
        wd.heartbeat("版本更新2")
        self.assertTrue(wd.is_scene_held())
        wd.heartbeat("未知场景")
        self.assertTrue(wd.is_scene_held(),
                        "更新页切到未知过渡画面时不能提前解除冻结")

    def test_suspend_does_not_resume_on_update_scene(self):
        wd = _watchdog()
        wd.attach_task(_Task())
        wd.suspend("game-restart")
        self.assertTrue(wd.is_suspended())
        wd.heartbeat("版本更新1")
        self.assertTrue(wd.is_suspended(),
                        "版本更新页不是可操作场景，不能解冻重启冻结")

    def test_suspend_resumes_after_two_playable_frames(self):
        wd = _watchdog()
        wd.attach_task(_Task())
        wd.suspend("game-restart")
        wd.heartbeat("主场景")
        self.assertTrue(wd.is_suspended(), "单帧不足以防抖")
        wd.heartbeat("主场景")
        self.assertFalse(wd.is_suspended(), "连续 2 帧可操作场景应解冻")


if __name__ == "__main__":
    unittest.main(verbosity=2)
