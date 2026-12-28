# -*- coding: utf-8 -*-
"""追击晓组织：没有“领取”按钮时改为次日12:00复查，而不是排到下周。"""
from __future__ import annotations

import logging
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _factories import bare_new  # noqa: E402
from backend.core.legacy.Exceptions import TaskCompleted  # noqa: E402
from backend.core.legacy.Task.BaseTask import BaseTask  # noqa: E402
from backend.core.legacy.Task.ZhuiJiXiaoZuZhi import ZhuiJiXiaoZuZhi  # noqa: E402

_TZ = ZoneInfo("Asia/Shanghai")
REWARD_HANDLER = ZhuiJiXiaoZuZhi.transition_func["追击晓组织-奖励"]
# 固定日期基准：2026-09-10 为周四、09-13 为周日、09-14 为周一
THU_1400 = datetime(2026, 9, 10, 14, 0, tzinfo=_TZ)
FRI_1200 = datetime(2026, 9, 11, 12, 0, tzinfo=_TZ)
SUN_1200 = datetime(2026, 9, 13, 12, 0, tzinfo=_TZ)
MON_1200 = datetime(2026, 9, 14, 12, 0, tzinfo=_TZ)


class _FakeOperationer:
    def __init__(self, results):
        self.results = list(results)
        self.search_calls = []
        self.clicks = []

    def search_and_click(self, elements, swipes, **kwargs):
        self.search_calls.append((list(elements), list(swipes), dict(kwargs)))
        return self.results.pop(0)

    def click_and_wait(self, element, *args, **kwargs):
        self.clicks.append(element)
        return True


class ZhuiJiClaimFallbackTest(unittest.TestCase):
    def _task(self, results):
        task = bare_new(ZhuiJiXiaoZuZhi)
        task.logger = logging.getLogger(
            f"verify.zhuiji.{id(self)}.{len(results)}")
        task.logger.propagate = False
        task.tz_info = _TZ
        task.operationer = _FakeOperationer(results)
        task.last_run_time = THU_1400
        task._claimed_this_run = False
        task._defer_to_next_day_noon = False
        return task

    def test_no_claim_button_schedules_next_day_noon(self):
        task = self._task([False])
        with self.assertRaises(TaskCompleted) as ctx:
            REWARD_HANDLER(task)
        self.assertIn("次日 12:00", str(ctx.exception))
        self.assertEqual(task.operationer.clicks, ["X"])
        self.assertEqual(len(task.operationer.search_calls), 1)
        self.assertFalse(task._claimed_this_run)
        self.assertTrue(task._defer_to_next_day_noon)
        self.assertEqual(task.on_complete(THU_1400), FRI_1200)
        self.assertEqual(task.on_complete(THU_1400).tzinfo, _TZ)
        self.assertFalse(task._defer_to_next_day_noon, "标记只消费一次")

    def test_no_claim_button_rolls_over_sunday_and_year(self):
        task = self._task([False])
        with self.assertRaises(TaskCompleted):
            REWARD_HANDLER(task)
        self.assertEqual(task.on_complete(SUN_1200), MON_1200)
        # 跨年也按“当前日期 + 1 天”的当地 12:00，不简单加 24 小时。
        task = self._task([False])
        with self.assertRaises(TaskCompleted):
            REWARD_HANDLER(task)
        nye = datetime(2026, 12, 31, 23, 50, tzinfo=_TZ)
        self.assertEqual(task.on_complete(nye),
                         datetime(2027, 1, 1, 12, 0, tzinfo=_TZ))

    def test_successful_claim_keeps_weekly_schedule(self):
        task = self._task([True, False])
        self.assertIs(REWARD_HANDLER(task), False)
        self.assertTrue(task._claimed_this_run)
        self.assertFalse(task._defer_to_next_day_noon)
        with self.assertRaises(TaskCompleted):
            REWARD_HANDLER(task)
        self.assertEqual(task.operationer.clicks, ["X"])
        self.assertFalse(task._defer_to_next_day_noon)
        # 成功领取后的收尾保持原有每周排期（下一个周一12:00）。
        self.assertEqual(task.on_complete(THU_1400),
                         datetime(2026, 9, 14, 12, 0, tzinfo=_TZ))

    def test_run_resets_per_execution_flags(self):
        task = self._task([])
        task._claimed_this_run = True
        task._defer_to_next_day_noon = True
        with mock.patch.object(BaseTask, "run", return_value=None):
            task.run()
        self.assertFalse(task._claimed_this_run)
        self.assertFalse(task._defer_to_next_day_noon)

    def test_next_day_noon_is_inside_execute_rules(self):
        """次日12:00对周窗口是合法排期（周四→周五在本周；周日→周一属下一周期）。"""
        task = self._task([False])
        with self.assertRaises(TaskCompleted):
            REWARD_HANDLER(task)
        nxt = task.on_complete(THU_1400)
        self.assertFalse(task._check_window_invalid(nxt),
                         "周四得到的周五12:00应在当前周窗口内")
        task = self._task([False])
        task.last_run_time = SUN_1200
        with self.assertRaises(TaskCompleted):
            REWARD_HANDLER(task)
        nxt = task.on_complete(SUN_1200)
        self.assertEqual(nxt, MON_1200)
        self.assertFalse(
            task._check_window_invalid(nxt, task.get_next_cycle_day(SUN_1200)),
            "周日得到的周一12:00应在下一周窗口内")

    def test_success_then_no_more_buttons_does_not_repeat_daily(self):
        task = self._task([True, False])
        self.assertIs(REWARD_HANDLER(task), False)
        with self.assertRaises(TaskCompleted):
            REWARD_HANDLER(task)
        self.assertEqual(task.on_complete(THU_1400),
                         base_on_complete(ZhuiJiXiaoZuZhi, task, THU_1400))


def base_on_complete(cls, task, now):
    return BaseTask.on_complete(task, now)


if __name__ == "__main__":
    unittest.main(verbosity=2)
