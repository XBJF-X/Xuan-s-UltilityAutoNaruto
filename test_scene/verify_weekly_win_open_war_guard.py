# -*- coding: utf-8 -*-
"""每周胜场“开战”5 次上限保护回归（2026-12-21）。

需求：
- 在“忍术对战”累计点击 5 次“开战”仍停留本场景 → 点击 X，清零计数并声明
  return "忍术对战"（由 BaseTask 字符串落点机制重新导航回忍术对战重试）；
- 保留正常每轮双点节奏（2+2+1 共 5 次点击，第 4 轮入口才判断并点 X）；
- 不做 X 连续失败二次保护；X 后重新累计 5 次点击；
- 新执行周期 / reset_task_exe_prog / not checked / 决斗任务入口均清零计数；
- 正常进入战斗路径、finished=True 收尾路径不受影响。
"""
from __future__ import annotations

import logging
import sys
import unittest
import uuid
from collections import defaultdict
from pathlib import Path
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _factories import bare_new  # noqa: E402
from backend.core.legacy.Exceptions import TaskCompleted  # noqa: E402
from backend.core.legacy.Task.MeiRiShengChang import MeiRiShengChang  # noqa: E402
from backend.core.legacy.Task.MeiZhouShengChang import MeiZhouShengChang  # noqa: E402

HANDLER = MeiZhouShengChang.transition_func["忍术对战"]
DUEL_HANDLER = MeiZhouShengChang.transition_func["忍术对战-决斗任务"]


class _CaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


class _FakeClicker:
    def __init__(self):
        self.stop_calls = 0
        self.coordinates = None

    def stop(self):
        self.stop_calls += 1

    def update_coordinates(self, coordinates):
        self.coordinates = list(coordinates)


class _FakeOcr:
    def __init__(self, wins):
        self._wins = wins

    def get_first_number(self):
        return self._wins

    def texts(self):
        return [f"本周胜场数 {self._wins}"]


class _FakeOperationer:
    def __init__(self):
        self.clicker = _FakeClicker()
        self.clicks = []
        self.next_scene = None
        self.ocr_result = _FakeOcr(4)

    def click_and_wait(self, element, *args, **kwargs):
        self.clicks.append(element)
        return True

    def ocr_recognize(self, element, *args, **kwargs):
        return self.ocr_result


class _FakeConfig:
    def get_config(self, key, default=None):
        if key == "键位":
            return defaultdict(int)
        return default


class WeeklyOpenWarGuardTest(unittest.TestCase):
    def _make_task(self, *, checked=True, finished=False):
        task = bare_new(MeiZhouShengChang)
        task.logger = logging.getLogger(
            f"verify.weekly_open_war.{uuid.uuid4().hex[:8]}")
        task.logger.setLevel(logging.DEBUG)
        task.logger.propagate = False
        cap = _CaptureHandler()
        task.logger.addHandler(cap)
        self.addCleanup(task.logger.removeHandler, cap)
        task.operationer = _FakeOperationer()
        task.checked = checked
        task.finished = finished
        task.bool_click = False
        task._open_war_clicks = 0
        task._logged_once_keys = set()
        return task, cap

    def test_five_clicks_then_x_and_declare_retry(self):
        task, cap = self._make_task()

        # 第 1–3 轮：2 + 2 + 1 = 5 次点击“开战”，期间绝不点 X
        for _ in range(3):
            self.assertIs(HANDLER(task), False)
        self.assertEqual(task.operationer.clicks, ["开战"] * 5)
        self.assertEqual(task._open_war_clicks, 5)
        self.assertTrue(task.bool_click)
        self.assertEqual(cap.messages, [], "未满 5 次时不得写卡住告警")

        # 第 4 轮：仍识别为忍术对战 → 点 X，清零，返回字符串落点
        out = HANDLER(task)
        self.assertEqual(out, "忍术对战")
        self.assertEqual(task.operationer.clicks, ["开战"] * 5 + ["X"])
        self.assertEqual(task._open_war_clicks, 0)
        self.assertFalse(task.bool_click)
        self.assertEqual(task.operationer.clicker.stop_calls, 4)
        self.assertEqual(len(cap.messages), 1)
        self.assertIn("5 次", cap.messages[0])
        self.assertIn("开战", cap.messages[0])
        self.assertIn("X", cap.messages[0])
        self.assertIn("忍术对战", cap.messages[0])

        # 字符串落点由 BaseTask 归一化为 next_scene；本轮返回 False（不判完成）
        self.assertFalse(task._normalize_handler_result(out))
        self.assertEqual(task.operationer.next_scene, "忍术对战")

        # 重新回到忍术对战：计数从 0 开始，再次 2+2+1 后才触发下一轮 X
        self.assertIs(HANDLER(task), False)
        self.assertEqual(task.operationer.clicks[-3:], ["X", "开战", "开战"])
        self.assertEqual(task._open_war_clicks, 2)
        self.assertEqual(
            len([m for m in cap.messages if "累计点击" in m]), 1)

    def test_warning_only_on_escape_and_no_x_before_five(self):
        task, cap = self._make_task()
        for expected_used in (2, 4, 5):
            self.assertIs(HANDLER(task), False)
            self.assertEqual(task._open_war_clicks, expected_used)
            self.assertNotIn("X", task.operationer.clicks)
            self.assertEqual(cap.messages, [])
        self.assertEqual(HANDLER(task), "忍术对战")
        self.assertEqual(task.operationer.clicks.count("X"), 1)
        self.assertEqual(len(cap.messages), 1)

    def test_not_checked_starts_new_cycle_and_resets(self):
        task, _cap = self._make_task()
        self.assertIs(HANDLER(task), False)
        self.assertIs(HANDLER(task), False)
        self.assertEqual(task._open_war_clicks, 4)

        # 战斗/结算把 checked 置 False → 新一次“做任务”周期清零
        task.operationer.clicks.clear()
        task.checked = False
        self.assertIs(HANDLER(task), False)
        self.assertEqual(task.operationer.clicks, ["决斗任务"])
        self.assertEqual(task._open_war_clicks, 0)

        # 新周期重新从 0 计：5 次内不点 X
        task.operationer.clicks.clear()
        task.checked = True
        for _ in range(3):
            self.assertIs(HANDLER(task), False)
        self.assertEqual(task.operationer.clicks, ["开战"] * 5)
        self.assertEqual(task._open_war_clicks, 5)

        out = HANDLER(task)
        self.assertEqual(out, "忍术对战")
        self.assertEqual(task.operationer.clicks[-1], "X")
        self.assertEqual(task._open_war_clicks, 0)

    def test_reset_task_exe_prog_resets_counter(self):
        task, _cap = self._make_task()
        for _ in range(3):
            HANDLER(task)
        self.assertEqual(task._open_war_clicks, 5)
        task.checked = True
        task.finished = True

        self.assertTrue(task.reset_task_exe_prog())
        self.assertFalse(task.checked)
        self.assertFalse(task.finished)
        self.assertEqual(task._open_war_clicks, 0)

        # 复位后从 not checked 分支开始，不会立即误点 X
        task.operationer.clicks.clear()
        self.assertIs(HANDLER(task), False)
        self.assertEqual(task.operationer.clicks, ["决斗任务"])

    def test_run_resets_counter(self):
        task, _cap = self._make_task(checked=True, finished=True)
        task.config = _FakeConfig()
        task._open_war_clicks = 4
        sentinel = object()
        with mock.patch.object(MeiRiShengChang, "run",
                               lambda self: sentinel):
            out = task.run()
        self.assertIs(out, sentinel)
        self.assertFalse(task.checked)
        self.assertFalse(task.finished)
        self.assertEqual(task._open_war_clicks, 0)
        self.assertEqual(len(task.operationer.clicker.coordinates), 7)

    def test_finished_branch_unchanged(self):
        task, cap = self._make_task(checked=True, finished=True)
        task._open_war_clicks = 2
        with self.assertRaises(TaskCompleted):
            HANDLER(task)
        self.assertEqual(task.operationer.clicks, ["X"])
        self.assertEqual(task._open_war_clicks, 0)
        self.assertEqual(cap.messages, ["结束执行"])

    def test_duel_task_handler_resets_counter(self):
        task, _cap = self._make_task(checked=False)
        task._open_war_clicks = 5
        out = DUEL_HANDLER(task)
        self.assertIs(out, False)
        self.assertTrue(task.checked)
        self.assertFalse(task.finished)
        self.assertEqual(task._open_war_clicks, 0)
        self.assertEqual(task.operationer.clicks, ["X"])

    def test_x_failure_retries_from_zero_without_extra_guard(self):
        """X 点击未生效/仍在忍术对战：重新 5 次点击后再点 X（不做二次保护）。"""
        task, cap = self._make_task()
        for _ in range(3):
            HANDLER(task)
        self.assertEqual(HANDLER(task), "忍术对战")  # 第 1 次 X
        self.assertEqual(task._open_war_clicks, 0)
        for _ in range(3):
            HANDLER(task)
        self.assertEqual(HANDLER(task), "忍术对战")  # X 未生效后再次 5 次 → X
        self.assertEqual(task.operationer.clicks.count("X"), 2)
        self.assertEqual(len(cap.messages), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
