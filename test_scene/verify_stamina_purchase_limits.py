"""离线走购买体力的两个真实场景处理函数，不启动线程或连接游戏。"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from _factories import bare_new

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.core.legacy.Exceptions import StepFailedError, TaskCompleted
from backend.core.legacy.OcrText import OcrResultList, OcrText

with patch.dict(sys.modules, {"backend.core.legacy.Operationer": SimpleNamespace(Operationer=object)}):
    from backend.core.legacy.Task.BaseTask import BaseTask
    from backend.core.legacy.Task.GouMaiTiLi import GouMaiTiLi


def rows(*texts):
    return OcrResultList(OcrText(text, [0, 0, 10, 10]) for text in texts)


class StaminaPurchaseTest(unittest.TestCase):
    def setUp(self):
        self.task = task = bare_new(GouMaiTiLi)
        task.task_name = "购买体力"
        task.logger = Mock()
        task.config = Mock()
        self.params = {"购买体力次数": 1, "购买后消耗体力": True}
        task.config.get_task_exe_param.side_effect = (
            lambda name, key, default=None: self.params.get(key, default))
        self.ocr = {"已购体力次数": rows("已购买 0/10")}
        task.operationer = Mock()
        task.operationer.ocr_recognize.side_effect = self.ocr.get
        self.clicks = []
        self.failed_clicks = set()

        def click(name, **kwargs):
            self.clicks.append(name)
            return name not in self.failed_clicks

        task.operationer.click_and_wait.side_effect = click
        task._activate_another_task = Mock()
        with patch.object(BaseTask, "run"):
            task.run()

    def home(self):
        return GouMaiTiLi.transition_func["主场景"](self.task)

    def popup(self, *texts):
        self.ocr["剩余购买次数"] = rows(*texts)
        return GouMaiTiLi.transition_func["购买体力"](self.task)

    def test_zero_never_buys_even_when_popup_overreads(self):
        self.params["购买体力次数"] = 0
        with self.assertRaises(TaskCompleted):
            self.home()
            self.popup("18")
        self.assertEqual(self.clicks, [])
        self.task._activate_another_task.assert_called_once_with("消耗体力")

    def test_already_bought_target_does_not_buy_again(self):
        self.ocr["已购体力次数"] = rows("1/10")
        self.params["购买后消耗体力"] = False
        with self.assertRaises(TaskCompleted):
            self.home()
            self.popup("10")
        self.assertNotIn("购买", self.clicks)
        self.task._activate_another_task.assert_not_called()

    def test_invalid_limit_fails_before_opening_purchase(self):
        for value in [-1, True, 101, "1.5", None]:
            self.params["购买体力次数"] = value
            with self.subTest(value=value), self.assertRaises(StepFailedError):
                self.home()
        self.assertEqual(self.clicks, [])
        self.task._activate_another_task.assert_not_called()

    def test_return_to_home_does_not_reset_last_click(self):
        self.params["购买体力次数"] = "1"
        self.home()
        self.assertFalse(self.popup("10"))
        self.assertEqual(self.home(), "购买体力")
        with self.assertRaises(StepFailedError):
            self.popup("10")
        self.assertEqual(self.clicks.count("购买"), 1)
        self.task._activate_another_task.assert_not_called()

    def test_stale_popup_never_buys_twice(self):
        self.home()
        self.assertFalse(self.popup("10"))
        with self.assertRaises(StepFailedError):
            self.popup("10")
        self.assertEqual(self.clicks.count("购买"), 1)
        self.task._activate_another_task.assert_not_called()

    def test_ambiguous_popup_never_buys(self):
        self.home()
        for readings in [("10", "8"), ("10/9",), ("-10",), ("11",), ("8",)]:
            with self.subTest(readings=readings), self.assertRaises(StepFailedError):
                self.popup(*readings)
        self.assertNotIn("购买", self.clicks)

    def test_empty_ocr_does_not_complete_unfinished_purchase(self):
        self.home()
        with self.assertRaises(StepFailedError):
            self.popup()
        self.task._activate_another_task.assert_not_called()

    def test_header_is_required_and_must_be_consistent(self):
        with self.assertRaises(StepFailedError):
            self.popup("10")
        for value in ["11/10", "0/0", "0/10 1/9", "1/10/9", "-1/10", ""]:
            self.ocr["已购体力次数"] = rows(value)
            with self.subTest(value=value), self.assertRaises(StepFailedError):
                self.home()
        self.assertNotIn("购买", self.clicks)

    def test_failed_purchase_is_not_success(self):
        self.failed_clicks.add("购买")
        self.home()
        with self.assertRaises(StepFailedError):
            self.popup("10")
        self.task._activate_another_task.assert_not_called()

    def test_only_remaining_budget_is_used(self):
        self.params["购买体力次数"] = 3
        self.ocr["已购体力次数"] = rows("已购买 1 / 10")
        self.assertEqual(self.home(), "购买体力")
        self.assertFalse(self.popup("9"))
        self.assertFalse(self.popup("8"))
        self.task._activate_another_task.assert_not_called()
        with self.assertRaises(TaskCompleted):
            self.popup("7")
        self.assertEqual(self.clicks, ["体力信息", "购买", "购买", "X"])
        self.task._activate_another_task.assert_called_once_with("消耗体力")

    def test_daily_cap_and_disabled_followup(self):
        self.params.update(购买体力次数=100, 购买后消耗体力=False)
        self.ocr["已购体力次数"] = rows("9/10")
        self.home()
        self.assertFalse(self.popup("1 次"))
        with self.assertRaises(TaskCompleted):
            self.popup("0次")
        self.assertEqual(self.clicks.count("购买"), 1)
        self.task._activate_another_task.assert_not_called()


if __name__ == "__main__":
    unittest.main()
