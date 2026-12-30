"""扫荡前必须确认选项，装备轮换失败不得沿用原来的不可用装备。"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from _factories import bare_new

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.core.legacy.Exceptions import StepFailedError
with patch.dict(sys.modules, {"backend.core.legacy.Operationer": SimpleNamespace(Operationer=object)}):
    from backend.core.legacy.Task.XiaoHaoTiLi import XiaoHaoTiLi


class SweepGuardTest(unittest.TestCase):
    def setUp(self):
        self.task = t = bare_new(XiaoHaoTiLi)
        t.task_name = "消耗体力"
        t.logger = Mock()
        t.operationer = Mock()
        self.clicks = []
        t.operationer.click_and_wait.side_effect = lambda name, **kw: self.clicks.append(name) or True
        t.operationer.detect_element.return_value = False

    def sweep(self, subtask):
        self.task.current_task = subtask
        return XiaoHaoTiLi.transition_func["材料详情-扫荡"](self.task)

    def test_unconfirmed_auto_stop_cannot_start(self):
        with self.assertRaises(StepFailedError):
            self.sweep("装备合成")
        self.assertNotIn("开始扫荡", self.clicks)

    def test_unconfirmed_ten_sweeps_cannot_start(self):
        with self.assertRaises(StepFailedError):
            self.sweep("修罗副本")
        self.assertNotIn("开始扫荡", self.clicks)

    def test_already_selected_starts_without_toggle(self):
        self.task.operationer.detect_element.return_value = True
        for subtask in ("装备合成", "修罗副本"):
            with self.subTest(subtask=subtask):
                self.clicks.clear()
                self.assertFalse(self.sweep(subtask))
                self.assertEqual(self.clicks, ["开始扫荡"])

    def test_confirm_after_click(self):
        for subtask, toggle, selected in [
                ("装备合成", "材料足够后自动停止-未选中", "材料足够后自动停止-选中"),
                ("修罗副本", "扫荡10次", "扫荡10次-选中")]:
            with self.subTest(subtask=subtask):
                self.clicks.clear()
                self.task.operationer.detect_element.side_effect = (
                    lambda name, **kw: name == selected and toggle in self.clicks)
                self.assertFalse(self.sweep(subtask))
                self.assertEqual(self.clicks, [toggle, "开始扫荡"])

    def test_failed_equipment_switch_stops_before_action(self):
        t = self.task
        t._equipment_unavailable = {"武器"}
        t.config = Mock()
        t.config.get_task_exe_param.return_value = 0
        t.config.set_task_exe_param.return_value = False
        t.operationer.click_and_wait.side_effect = lambda name, **kw: self.clicks.append(name) or False
        t.operationer.ocr_recognize.return_value = []
        with self.assertRaises(StepFailedError):
            XiaoHaoTiLi.transition_func["装备"](t)
        self.assertEqual(self.clicks, [])


if __name__ == "__main__":
    unittest.main()
