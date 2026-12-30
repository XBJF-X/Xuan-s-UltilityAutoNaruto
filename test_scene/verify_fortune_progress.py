"""离线验证招财进度及点击决策。只提供虚构的 OCR 文本，不启动设备。"""
import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.core.legacy.Exceptions import StepFailedError, TaskCompleted
from backend.core.legacy.fortune_progress import parse_fortune_progress


def load_task_module(name):
    path = ROOT / "backend/core/legacy/Task" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OfflineBase:
    def run(self):
        pass  # 保留任务自身的初始化，省略后台线程。


base = SimpleNamespace(BaseTask=OfflineBase,
                       TransitionOn=load_task_module("transition_registry").TransitionOn)
with patch.dict(sys.modules, {"backend.core.legacy.Task.BaseTask": base}):
    fortune = load_task_module("JinBiZhaoCai")


def rows(*texts):
    return [SimpleNamespace(text=text) for text in texts]


class FortuneProgressTest(unittest.TestCase):
    def setUp(self):
        self.areas = {}
        self.task = fortune.JinBiZhaoCai()
        self.task.config = Mock()
        self.task.config.get_task_exe_param.return_value = 10
        self.task.logger = Mock()
        self.task.operationer = Mock()
        self.task.operationer.ocr_recognize.side_effect = self.areas.get
        self.click = self.task.operationer.click_and_wait
        self.click.return_value = True
        self.task.run()

    def step(self, *combined):
        self.areas["已招财次数"] = rows(*combined)
        return self.task.transition_func["招财"](self.task)

    def test_labels_override_confidence_order(self):
        for group in [("第 2 / 8 轮，累积投币：0/10",),
                      ("第2/8轮", "累积投币：0/10"),
                      ("累积投币：0/10", "第2/8轮"),
                      ("投币：0/10，第2/8轮",)]:
            with self.subTest(group=group), self.assertRaises(TaskCompleted):
                self.step(*group)
            self.assertEqual(self.task.process_times, 10)
        self.click.assert_not_called()
        self.assertEqual(self.task.operationer.ocr_recognize.call_count, 4)

    def test_unlabelled_order_is_not_used(self):
        self.areas.update(招财轮次=rows("2/8"), 累积投币=rows("0/10"))
        with self.assertRaises(TaskCompleted):
            self.step("0/10", "2/8")
        self.click.assert_not_called()

    def test_one_label_with_matching_subregions(self):
        self.areas.update(招财轮次=rows("第1/8轮"), 累积投币=rows("9/10"))
        self.assertFalse(self.step("第1/8轮"))
        self.click.assert_called_once_with("金币招财")
        with self.assertRaises(TaskCompleted):
            self.step("第2/8轮，累积投币：0/10")
        self.click.assert_called_once()

    def test_conflicting_unlabelled_pairs_cannot_authorize_a_click(self):
        self.areas.update(招财轮次=rows("1/8"), 累积投币=rows("0/10"))
        for text in ["0/10，2/8", "1/8，1/8", "第1/8轮，投币：-0/10"]:
            with self.subTest(text=text), self.assertRaises(StepFailedError):
                self.step(text)
        self.click.assert_not_called()

    def test_invalid_or_ambiguous_progress_never_clicks(self):
        for text in ["0/10，2/8", "第0/8轮，投币：0/10", "第9/8轮，投币：0/10",
                     "第1/0轮，投币：0/10", "第1/8轮，投币：0/0", "第1/8轮，投币：11/10",
                     "第1/8轮，投币：-1/10", "第1/8轮，投币：1/10/5", "第1/8轮，投币：0/10，2/8",
                     "第1/8轮，第2/8轮，投币：0/10", "第18轮，累积币/10", ""]:
            with self.subTest(text=text), self.assertRaises(StepFailedError):
                self.step(text)
        self.click.assert_not_called()

    def test_conflicting_or_bad_subregions_never_click(self):
        for round_text, coins in [("1/8", "0/10"), ("2/8", "2/0"), ("2/8", "11/10"),
                                  ("2/8", "-1/10"), ("2/8", "2/10 3/10"),
                                  ("2/8", "第1/8轮"), ("投币：2/8", "0/10")]:
            self.areas.update(招财轮次=rows(round_text), 累积投币=rows(coins))
            with self.subTest(round_text=round_text, coins=coins), self.assertRaises(StepFailedError):
                self.step("第2/8轮")
        self.click.assert_not_called()

    def test_no_second_click_without_progress(self):
        self.assertFalse(self.step("第1/8轮，投币：2/10"))
        for count in (2, 1):
            with self.assertRaises(StepFailedError):
                self.step(f"第1/8轮，投币：{count}/10")
        self.click.assert_called_once()
        self.assertFalse(self.step("第1/8轮，投币：3/10"))
        self.assertEqual(self.click.call_count, 2)

    def test_failed_click_is_not_success(self):
        self.click.return_value = False
        with self.assertRaises(StepFailedError):
            self.step("第1/8轮，投币：2/10")
        self.click.assert_called_once()

    def test_exhausted_capacity(self):
        self.task.target_times = 100
        with self.assertRaises(StepFailedError):
            self.step("第8/8轮，投币：10/10")
        self.click.assert_not_called()

    def test_previous_number_pair_api_is_preserved(self):
        self.assertEqual(fortune.extract_number_pairs(rows("第1/8轮，投币：0/10")), [(1, 8), (0, 10)])
        self.assertIsNone(fortune.single_number_pair(rows("第1/8轮，投币：0/10")))
        self.assertEqual(fortune.single_number_pair(rows("第 1 / 8 轮")), (1, 8))
        self.assertEqual(fortune.extract_number_pairs(rows("0／10")), [])
        self.assertEqual(parse_fortune_progress({"已招财次数": rows("第1/8轮，投币：0/10")}.get),
                         ((1, 8), (0, 10)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
