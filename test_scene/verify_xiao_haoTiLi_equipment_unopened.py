# -*- coding: utf-8 -*-
"""验证「消耗体力」装备界面在材料「未开启」时切换合成目标装备。

背景：低练度账号进入「装备」后，三个按钮[可装备][可合成][可扫荡]都匹配不到，
材料状态栏显示「未开启」。原实现直接 return，任务反复停在原装备上空转。

期望：
1. 三个按钮都未命中后，才做「未开启」识别；
2. 识别区域来自资源库「装备」场景的 OCR 元素 `可扫荡_OCR`（ROI 覆盖材料状态行），
   任务内不再手搓坐标；
3. 命中「未开启」后，在「武器/胸甲/忍之书/项链/戒指」中按顺序换一件，
   跳过当前装备与已确认未开启的装备；
4. 切换成功后把「合成目标装备」写回配置，避免下一轮切回原装备；
5. 所有候选都未开启时跳过本次装备合成，不在候选之间死循环；
6. 未出现「未开启」时不做任何额外动作；
7. 「一键添加」模板点不到时用资源库 OCR 元素 `一键添加_OCR` 兜底，
   只有真点到才记「已一键添加」，否则记 warning。
"""
import ast
import copy
import logging
import unittest
from pathlib import Path
from unittest.mock import Mock

logging.basicConfig(level=logging.CRITICAL)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
TASK_FILE = _PROJECT_ROOT / "backend" / "core" / "legacy" / "Task" / "XiaoHaoTiLi.py"

ARMORS = ["武器", "头盔", "胸甲", "忍之书", "项链", "戒指"]


def _load_task_class():
    tree = ast.parse(TASK_FILE.read_text(encoding="utf-8"))
    module_constants = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id.startswith("armor_"):
                module_constants[target.id] = ast.literal_eval(node.value)
    task_class = next(node for node in tree.body if isinstance(node, ast.ClassDef))
    kept = []
    for node in task_class.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        is_equipment_handler = any(
            isinstance(decorator, ast.Call)
            and getattr(decorator.func, "id", "") == "TransitionOn"
            and decorator.args
            and getattr(decorator.args[0], "value", None) == "装备"
            for decorator in node.decorator_list
        )
        if node.name == "_skip_when_materials_unopened" or is_equipment_handler:
            method = copy.deepcopy(node)
            method.decorator_list = []
            if is_equipment_handler:
                method.name = "handle_equipment"
            kept.append(method)
    isolated_class = copy.deepcopy(task_class)
    isolated_class.bases = []
    isolated_class.decorator_list = []
    isolated_class.body = kept
    namespace = {
        "armor_coordinates": module_constants["armor_coordinates"],
        "armor_switch_candidates": module_constants["armor_switch_candidates"],
    }
    exec(compile(ast.Module(body=[isolated_class], type_ignores=[]), str(TASK_FILE), "exec"),
         namespace)
    return namespace[task_class.name]


class EquipmentUnopenedSwitchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = TASK_FILE.read_text(encoding="utf-8")
        cls.task_type = _load_task_class()

    def _task(self, current_index=0, texts=(), clickable=(), unopened=()):
        task = self.task_type()
        task.operationer = Mock()
        task.operationer.ocr_recognize.return_value = [
            Mock(text=text, score=0.99) for text in texts
        ]
        task.operationer.click_and_wait.side_effect = (
            lambda element, match_text="", **kwargs:
            (match_text if not isinstance(element, str) else element) in clickable
        )
        task.operationer.detect_element.return_value = False
        task.logger = Mock()
        task.task_name = "消耗体力"
        task._equipment_unopened = set(unopened)
        task.execute_progress = {"装备合成": {"是否完成": False, "场景": "装备"}}
        task.current_task = "装备合成"
        task.config = Mock()
        task.config.get_task_exe_param.return_value = current_index
        task._XiaoHaoTiLi__update_progress = Mock()
        task._XiaoHaoTiLi__set_next_scene = Mock(return_value=False)
        return task

    # ---------------- 源码/结构 ----------------

    def test_unopened_text_comes_from_resource_ocr_element(self):
        self.assertIn('ocr_recognize("可扫荡_OCR")', self.source,
                      "「未开启」识别应使用资源库元素 [可扫荡_OCR]")
        self.assertNotIn("_equipment_material_area", self.source)

    def test_no_handmade_ocr_area_in_task(self):
        tree = ast.parse(self.source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = getattr(func, "id", None) or getattr(func, "attr", None)
                self.assertNotEqual(name, "Element", "任务内不应再手搓 OCR_AREA 元素")
            if isinstance(node, ast.Attribute):
                self.assertNotEqual(node.attr, "OCR_AREA")
        self.assertNotIn("from backend.tools.models import", self.source)
        self.assertNotIn("from backend.core.enums import", self.source)

    def test_rotation_order_excludes_headgear(self):
        self.assertNotIn("头盔", self.source.split("armor_switch_candidates")[1].split(")")[0])

    # ---------------- 材料未开启轮换 ----------------

    def test_switches_to_next_candidate_and_persists(self):
        task = self._task(current_index=0, texts=["未开启"], clickable={"胸甲"})
        self.assertFalse(task._skip_when_materials_unopened())
        task.operationer.click_and_wait.assert_called_once_with("胸甲")
        task.config.set_task_exe_param.assert_called_once_with("消耗体力", "合成目标装备", 2)
        task.operationer.ocr_recognize.assert_called_once_with("可扫荡_OCR")

    def test_rotation_starts_after_current_armor(self):
        task = self._task(current_index=3, texts=["未开启"], clickable={"项链"})
        self.assertFalse(task._skip_when_materials_unopened())
        self.assertEqual(task.operationer.click_and_wait.call_args.args, ("项链",))
        self.assertEqual(
            task.config.set_task_exe_param.call_args.args,
            ("消耗体力", "合成目标装备", 4),
        )

    def test_skips_already_unopened_candidates(self):
        task = self._task(
            current_index=0,
            texts=["未开启"],
            clickable={"胸甲", "忍之书"},
            unopened={"胸甲"},
        )
        self.assertFalse(task._skip_when_materials_unopened())
        task.operationer.click_and_wait.assert_called_once_with("忍之书")
        self.assertEqual(task.config.set_task_exe_param.call_args.args[2], 3)

    def test_marks_current_as_unopened(self):
        task = self._task(current_index=4, texts=["未开启"], clickable={"武器"})
        task._skip_when_materials_unopened()
        self.assertIn("项链", task._equipment_unopened)

    def test_all_candidates_unopened_skips_subtask(self):
        task = self._task(
            current_index=0,
            texts=["未开启"],
            clickable=set(),
            unopened={"胸甲", "忍之书", "项链", "戒指"},
        )
        self.assertTrue(task._skip_when_materials_unopened())
        task._XiaoHaoTiLi__update_progress.assert_called_once_with()
        task.config.set_task_exe_param.assert_not_called()

    def test_no_unopened_text_does_nothing(self):
        task = self._task(texts=["可扫荡", "一键添加"], clickable={"胸甲"})
        self.assertFalse(task._skip_when_materials_unopened())
        task.operationer.click_and_wait.assert_not_called()
        task.config.set_task_exe_param.assert_not_called()
        task._XiaoHaoTiLi__update_progress.assert_not_called()

    def test_empty_ocr_result_does_nothing(self):
        task = self._task(texts=(), clickable={"胸甲"})
        self.assertFalse(task._skip_when_materials_unopened())
        task.operationer.click_and_wait.assert_not_called()
        task._XiaoHaoTiLi__update_progress.assert_not_called()

    # ---------------- 处理函数优先级 ----------------

    def test_buttons_keep_original_priority(self):
        for action in ("可装备", "可合成", "可扫荡"):
            with self.subTest(action=action):
                task = self._task(texts=["未开启"], clickable={action, "胸甲"})
                self.assertFalse(task.handle_equipment())
                task.operationer.ocr_recognize.assert_not_called()
                task.config.set_task_exe_param.assert_not_called()

    def test_handler_skips_when_all_unopened(self):
        task = self._task(
            current_index=0,
            texts=["未开启"],
            clickable=set(),
            unopened={"胸甲", "忍之书", "项链", "戒指"},
        )
        task.handle_equipment()
        task._XiaoHaoTiLi__set_next_scene.assert_called_once_with()

    def test_one_key_add_falls_back_to_resource_ocr(self):
        task = self._task(clickable={"可装备", "一键添加_OCR"})
        self.assertFalse(task.handle_equipment())
        task.operationer.click_and_wait.assert_called_with(
            "一键添加_OCR", match_text="一键添加", full_match=True)
        warns = [str(call) for call in task.logger.warning.call_args_list]
        self.assertFalse(any("未能点击" in w for w in warns),
                         "OCR 兜底点到了就不该记 warning")

    def test_handler_logs_warning_when_add_fails(self):
        task = self._task(clickable={"可装备"})
        self.assertFalse(task.handle_equipment())
        warns = [str(call) for call in task.logger.warning.call_args_list]
        self.assertTrue(any("一键添加" in w for w in warns),
                        "一键添加没点到时应记 warning，而不是谎报已添加")

    def test_no_hardcoded_level_or_device(self):
        for node in ast.walk(ast.parse(self.source)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                self.assertNotRegex(
                    node.value,
                    r"(?i)(level|等级数值|机型)",
                    "任务文件不应写入账号等级/设备判断",
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
