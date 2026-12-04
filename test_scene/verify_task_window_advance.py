# -*- coding: utf-8 -*-
"""验证【天地战场 / 要塞争夺战】新增的「提前多少秒进入界面」参数。

覆盖点：

1. 参数名（``PARAM_ADVANCE_SECONDS``）与 ``src/DefaultConfig.json`` 的展示 schema
   （INT / 0~120 / 默认 0 / 描述里必须有"活动入口未开启"的警告）；
2. 窗口**起点**按参数前移、**终点不变**（终点仍由"本任务执行多少分钟后执行叛忍"控制）；
3. 非法/越界值收敛：``None`` / 非数字 / 布尔 / 负数 / >120 都不会把窗口推到离谱位置；
4. ``默认 0`` 时行为与改造前逐字一致（与 ``WeeklySlot`` 原始窗口对比）；
5. ``Custom.default_time``（= 任务的"下次执行时间"）随之前移。
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

from backend.core.legacy.Task.schedule import ScheduleContext, Weekday, WeeklySlot, Window
from backend.core.legacy.Task.TianDiZhanChang import _wednesday_slot
from backend.core.legacy.Task.window_advance import (
    MAX_ADVANCE_SECONDS,
    PARAM_ADVANCE_SECONDS,
    advance_windows,
    read_advance_seconds,
)
from backend.core.legacy.Task.YaoSaiZhengDuoZhan import _saturday_slot

TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_CONFIG = Path(_PROJECT_ROOT) / "src" / "DefaultConfig.json"

# 2026-09-16 是周三；2026-09-12 是周六
WED_BASE = datetime(2026, 9, 16, 14, 0, tzinfo=TZ)
SAT_BASE = datetime(2026, 9, 12, 14, 0, tzinfo=TZ)

TASK_WED = "天地战场"
TASK_SAT = "要塞争夺战"
WED_OPEN = dtime(21, 0)
SAT_OPEN = dtime(20, 0)


class _FakeCtx:
    """ScheduleContext 替身：只提供 param()。"""

    def __init__(self, params=None):
        self.params = params or {}

    def param(self, task_name, param_name, default=None):
        return self.params.get((task_name, param_name), default)


def _advance_ctx(task_name, seconds):
    return _FakeCtx({(task_name, PARAM_ADVANCE_SECONDS): seconds})


def _real_ctx(params):
    """真实 ScheduleContext（供 Custom.bind 使用，验证 default_time）。"""
    return ScheduleContext(tz=TZ,
                           param=lambda task, name, default: params.get((task, name), default))


class ReadAdvanceSecondsTest(unittest.TestCase):
    """参数读取与收敛"""

    def test_default_when_missing(self):
        self.assertEqual(read_advance_seconds(None, TASK_WED), 0)
        self.assertEqual(read_advance_seconds(_FakeCtx(), TASK_WED), 0)

    def test_valid_range(self):
        for seconds in (0, 1, 30, 120):
            self.assertEqual(read_advance_seconds(_advance_ctx(TASK_WED, seconds), TASK_WED),
                             seconds)

    def test_out_of_range_is_clamped(self):
        cases = {999: MAX_ADVANCE_SECONDS, 121: MAX_ADVANCE_SECONDS, -10: 0, -1: 0}
        for raw, expected in cases.items():
            self.assertEqual(read_advance_seconds(_advance_ctx(TASK_WED, raw), TASK_WED),
                             expected, f"参数 {raw} 应收敛到 {expected}")

    def test_invalid_values_fall_back_to_zero(self):
        for raw in ("abc", None, "", [], True, False, 3.9):
            expected = 3 if raw == 3.9 else 0
            self.assertEqual(read_advance_seconds(_advance_ctx(TASK_WED, raw), TASK_WED),
                             expected, f"非法值 {raw!r} 应按 {expected} 处理")

    def test_upper_bound_matches_default_config(self):
        schema = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
        for task in (TASK_WED, TASK_SAT):
            param = schema["任务"][task]["执行参数"][PARAM_ADVANCE_SECONDS]
            self.assertEqual(param["最大值"], MAX_ADVANCE_SECONDS,
                             f"[{task}] 参数上限必须与代码常量一致")


class AdvanceWindowsTest(unittest.TestCase):
    """advance_windows 纯函数行为"""

    def test_shift_start_only(self):
        start = datetime(2026, 9, 16, 21, 0, tzinfo=TZ)
        end = start + timedelta(minutes=30)
        shifted = advance_windows([Window(start, end)], 90)[0]
        self.assertEqual(shifted.start, start - timedelta(seconds=90))
        self.assertEqual(shifted.end, end, "终点不应被移动")

    def test_zero_or_negative_keeps_windows(self):
        start = datetime(2026, 9, 16, 21, 0, tzinfo=TZ)
        end = start + timedelta(minutes=30)
        for seconds in (0, -5):
            self.assertEqual(advance_windows([Window(start, end)], seconds),
                             [Window(start, end)])

    def test_unbounded_start_stays_none(self):
        self.assertEqual(advance_windows([Window(None, None)], 60), [Window(None, None)])


class WindowScheduleTest(unittest.TestCase):
    """两个任务的窗口：起点前移、终点不变"""

    def _assert_shifted(self, fn, base, task, open_at, seconds):
        win = fn(base, _advance_ctx(task, seconds))[0]
        expected_start = datetime.combine(base.date(), open_at, tzinfo=TZ) - timedelta(
            seconds=seconds)
        expected_end = datetime.combine(base.date(), dtime(open_at.hour, 30), tzinfo=TZ)
        self.assertEqual(win.start, expected_start, f"{task} 起点应为 {expected_start}")
        self.assertEqual(win.end, expected_end, f"{task} 终点不应被移动")
        return win

    def test_tiandizhanchang(self):
        for seconds in (0, 10, 30, 120):
            self._assert_shifted(_wednesday_slot, WED_BASE, TASK_WED, WED_OPEN, seconds)

    def test_yaosaizhengduozhan(self):
        for seconds in (0, 10, 30, 120):
            self._assert_shifted(_saturday_slot, SAT_BASE, TASK_SAT, SAT_OPEN, seconds)

    def test_zero_offset_matches_weekly_slot(self):
        """默认 0 秒时必须与改造前（WeeklySlot 直接窗口）逐字一致"""
        for seconds_ctx in (None, _FakeCtx(), _advance_ctx(TASK_WED, 0)):
            self.assertEqual(
                _wednesday_slot(WED_BASE, seconds_ctx),
                WeeklySlot(Weekday.WED, WED_OPEN, dtime(21, 30)).windows(WED_BASE))
        for seconds_ctx in (None, _FakeCtx(), _advance_ctx(TASK_SAT, 0)):
            self.assertEqual(
                _saturday_slot(SAT_BASE, seconds_ctx),
                WeeklySlot(Weekday.SAT, SAT_OPEN, dtime(20, 30)).windows(SAT_BASE))

    def test_end_still_follows_panren_minute(self):
        """提前参数不能影响"叛忍联动"的终点计算"""
        ctx = _FakeCtx({
            (TASK_WED, "执行结束后是否有叛忍"): True,
            (TASK_WED, "本任务执行多少分钟后执行叛忍"): 40,
            (TASK_WED, PARAM_ADVANCE_SECONDS): 60,
        })
        win = _wednesday_slot(WED_BASE, ctx)[0]
        self.assertEqual(win.start, datetime(2026, 9, 16, 20, 59, tzinfo=TZ))
        self.assertEqual(win.end, datetime(2026, 9, 16, 21, 40, tzinfo=TZ))

    def test_invalid_param_keeps_original_window(self):
        for raw in (999, -30, "abc", True):
            win = _wednesday_slot(WED_BASE, _advance_ctx(TASK_WED, raw))[0]
            expected_start = datetime.combine(
                WED_BASE.date(), WED_OPEN, tzinfo=TZ) - timedelta(
                seconds=read_advance_seconds(_advance_ctx(TASK_WED, raw), TASK_WED))
            self.assertEqual(win.start, expected_start, f"参数 {raw!r} 的起点计算不一致")


class NextExecuteTimeTest(unittest.TestCase):
    """Custom.default_time（任务的"下次执行时间"）随提前参数前移"""

    def test_default_time_shifts_earlier(self):
        from backend.core.legacy.Task.TianDiZhanChang import TianDiZhanChang
        from backend.core.legacy.Task.YaoSaiZhengDuoZhan import YaoSaiZhengDuoZhan

        cases = [
            (TianDiZhanChang, TASK_WED, WED_BASE, datetime(2026, 9, 16, 21, 0, tzinfo=TZ)),
            (YaoSaiZhengDuoZhan, TASK_SAT, SAT_BASE, datetime(2026, 9, 12, 20, 0, tzinfo=TZ)),
        ]
        for cls, task, base, open_dt in cases:
            for seconds in (0, 30, 120):
                bound = cls.schedule.bind(
                    _real_ctx({(task, PARAM_ADVANCE_SECONDS): seconds}))
                self.assertEqual(bound.default_time(base),
                                 open_dt - timedelta(seconds=seconds),
                                 f"[{task}] 提前 {seconds}s 时下次执行时间不符")


class DefaultConfigSchemaTest(unittest.TestCase):
    """DefaultConfig 中的参数展示 schema（前端按此渲染 INT 输入框 + 描述）"""

    def test_schema(self):
        schema = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
        for task in (TASK_WED, TASK_SAT):
            param = schema["任务"][task]["执行参数"][PARAM_ADVANCE_SECONDS]
            self.assertEqual(param["类型"], "INT")
            self.assertEqual(param["当前值"], 0, f"[{task}] 默认必须为 0")
            self.assertEqual(param["最小值"], 0, f"[{task}] 只允许提前，最小值必须为 0")
            self.assertEqual(param["最大值"], 120)
            desc = param["描述"]
            self.assertTrue(desc, f"[{task}] 描述不能为空")
            self.assertIn("警告", desc, f"[{task}] 描述必须包含警告")
            self.assertIn("活动入口", desc, f"[{task}] 警告需说明活动入口可能尚未开启")


if __name__ == "__main__":
    unittest.main(verbosity=2)
