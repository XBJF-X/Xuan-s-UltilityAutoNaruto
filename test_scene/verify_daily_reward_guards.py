"""离线回归：商城、组织祈福入口未命中时不能继续领取或误记成功。"""
import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.core.legacy.Exceptions import StepFailedError, TaskCompleted


def load_task_module(name):
    path = ROOT / "backend/core/legacy/Task" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OfflineTask:
    def run(self):
        pass  # 只执行任务自己的初始化，不创建线程，不接触设备。


base = SimpleNamespace(BaseTask=OfflineTask,
                       TransitionOn=load_task_module("transition_registry").TransitionOn)
with patch.dict(sys.modules, {"backend.core.legacy.Task.BaseTask": base}):
    shop = load_task_module("ShangChengJiangLi")
    prayer = load_task_module("ZuZhiQiFu")


class ShopTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(shop, "time", Mock()))
        self.task = shop.ShangChengJiangLi()
        self.op = self.task.operationer = Mock()
        self.task.logger = Mock()
        self.task.run()
        self.step = self.task.transition_func["商城"]

    def test_exhausted_search_does_not_touch_rewards(self):
        self.op.search_and_click.side_effect = [1, 0] * (self.task.max_attempt_time + 1)
        for _ in range(self.task.max_attempt_time):
            self.assertIs(self.step(self.task), False)
        with self.assertRaises(StepFailedError):
            self.step(self.task)
        self.op.click_and_wait.assert_not_called()

    def test_missing_points_tab_does_not_claim(self):
        self.op.search_and_click.return_value = 1
        self.op.click_and_wait.return_value = False
        with self.assertRaises(StepFailedError):
            self.step(self.task)
        self.op.click_and_wait.assert_called_once_with("特权积分")

    def test_last_retry_can_still_succeed(self):
        self.op.search_and_click.side_effect = [1, 0] * self.task.max_attempt_time + [1, 1]
        self.op.click_and_wait.return_value = True
        for _ in range(self.task.max_attempt_time):
            self.assertIs(self.step(self.task), False)
        with self.assertRaises(TaskCompleted):
            self.step(self.task)
        self.assertEqual(self.op.click_and_wait.call_args_list,
                         [call("特权积分"), call("铜币领取", "领取"), call("X")])

    def test_no_unclaimed_coins_is_still_allowed(self):
        self.op.search_and_click.return_value = 1
        self.op.click_and_wait.side_effect = [True, False, True]
        with self.assertRaises(TaskCompleted):
            self.step(self.task)
        self.op.click_and_wait.assert_called_with("X")


class PrayerTest(unittest.TestCase):
    def setUp(self):
        self.task = prayer.ZuZhiQiFu()
        self.task.task_name = "组织祈福"
        self.task.logger = Mock()
        self.config = self.task.config = Mock()
        self.config.get_task_exe_prog.return_value = False
        self.task.operationer = Mock()
        self.click = self.task.operationer.click_and_wait
        self.step = self.task.transition_func["组织祈福"]

    def test_both_buttons_missing_does_not_record_progress(self):
        self.click.return_value = False
        with self.assertRaises(StepFailedError):
            self.step(self.task)
        self.assertEqual(self.click.call_args_list, [call("超影免费", wait_time=2), call("焚香祈福")])
        self.config.set_task_exe_prog.assert_not_called()

    def test_free_prayer_skips_incense(self):
        self.click.return_value = True
        self.assertIs(self.step(self.task), False)
        self.click.assert_called_once_with("超影免费", wait_time=2)
        self.config.set_task_exe_prog.assert_called_once_with("组织祈福", "祈福", True)

    def test_incense_remains_available(self):
        self.click.side_effect = [False, True]
        self.assertIs(self.step(self.task), False)
        self.click.assert_called_with("焚香祈福")
        self.config.set_task_exe_prog.assert_called_once_with("组织祈福", "祈福", True)

    def test_known_daily_limit_still_records_progress(self):
        self.assertIs(self.task.transition_func["组织祈福-今日次数已达上限"](self.task), False)
        self.click.assert_called_once_with("确定")
        self.config.set_task_exe_prog.assert_called_once_with("组织祈福", "祈福", True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
