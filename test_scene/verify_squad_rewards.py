"""离线验证小队突袭四倍奖励。仅用内存状态模拟勾选、点击和画面刷新。"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from _factories import bare_new

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.core.legacy.Exceptions import StepFailedError, TaskCompleted

# 使用真实场景注册和处理器，只隔离设备依赖。
with patch.dict(sys.modules, {"backend.core.legacy.Operationer": SimpleNamespace(Operationer=object)}):
    from backend.core.legacy.Task.XiaoDuiTuXi import XiaoDuiTuXi


class SquadRewardTest(unittest.TestCase):
    def make_task(self, target=0, completed=0, selected=True, *, click_ok=True,
                  refresh=True, exhausted=False):
        task = bare_new(XiaoDuiTuXi)
        task.logger = Mock()
        task.zhuzhan_reward_collected = True
        task.four_reward_times = target
        task.four_reward_collected_times = completed
        self.clicks = []
        self.selected = selected

        def detect(name, **kwargs):
            return {"今日收益次数已达上限": exhausted,
                    "四倍奖励-选中": self.selected is True,
                    "四倍奖励-未选中": self.selected is False}[name]

        def click(name, **kwargs):
            self.clicks.append(name)
            if name == "出战":
                return True
            if not click_ok or not detect(name):
                return False
            if refresh:
                self.selected = not self.selected
            return True

        task.operationer = SimpleNamespace(detect_element=detect, click_and_wait=click)
        return lambda: XiaoDuiTuXi.transition_func["小队突袭-组织助战"](task)

    def test_failed_toggle_never_starts(self):
        for target, completed, selected in [(0, 0, True), (1, 1, True), (1, 0, False)]:
            with self.subTest(target=target, completed=completed):
                step = self.make_task(target, completed, selected, click_ok=False)
                with self.assertRaises(StepFailedError):
                    step()
                self.assertNotIn("出战", self.clicks)

    def test_click_ack_without_state_change_is_not_confirmation(self):
        step = self.make_task(refresh=False)
        with self.assertRaises(StepFailedError):
            step()
        self.assertEqual(self.clicks, ["四倍奖励-选中"])

    def test_unrecognized_checkbox_never_starts(self):
        step = self.make_task(selected=None)
        with self.assertRaises(StepFailedError):
            step()
        self.assertNotIn("出战", self.clicks)

    def test_verified_state_allows_one_start_within_limit(self):
        for target, completed in [(0, 0), (1, 0), (1, 1), (2, 1), (2, 2)]:
            for selected in (False, True):
                with self.subTest(target=target, completed=completed, selected=selected):
                    step = self.make_task(target, completed, selected)
                    self.assertFalse(step())
                    self.assertEqual(self.selected, completed < target)
                    self.assertEqual(self.clicks.count("出战"), 1)
                    self.assertEqual(len(self.clicks), 1 if selected == self.selected else 2)

    def test_daily_limit_does_not_touch_checkbox(self):
        step = self.make_task(exhausted=True)
        with self.assertRaises(TaskCompleted):
            step()
        self.assertEqual(self.clicks, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
