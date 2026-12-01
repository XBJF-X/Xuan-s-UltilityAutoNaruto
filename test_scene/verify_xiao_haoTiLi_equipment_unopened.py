# -*- coding: utf-8 -*-
"""验证「消耗体力」装备界面的装备轮换逻辑（材料未开启 / 关卡未开放）。

背景：低练度账号进入「装备」后三个按钮[可装备][可合成][可扫荡]都可能匹配不到，
材料状态栏显示「未开启」；在材料详情点[扫荡]也可能弹「关卡未开放」。
两种情况都说明"这件装备这次做不了事"，应换一件候选继续，全部候选都不行才
放弃整个装备合成子任务。

实现：
- `_skip_when_materials_unopened()`：OCR 元素 `可扫荡_OCR` 读到「未开启」→
  把当前装备记进 `_equipment_unavailable`；
- 材料详情里命中「关卡未开放」→ 同样记进该集合，并点 X 退出材料详情；
- `_ensure_available_armor()`：配置里的装备已不可用时切到下一件候选（写回配置），
  候选全都不可用 → 返回 False，由「装备」处理函数标记完成并推进子任务。

断言：
1. 识别区域来自资源库 OCR 元素，任务内不手搓坐标；
2. 「未开启」只做标记，不再当场点装备/写配置（换装备统一交给 `_ensure_available_armor`）；
3. 轮换顺序跳过已标记的候选，排除头盔，写回「合成目标装备」；
4. 候选全不可用 → 跳过装备合成（update_progress + set_next_scene）；
5. 「可装备」命中但「一键添加」点不到 → 继续尝试[可合成]/[可扫荡]（不留死路）；
6. 原有优先级（已满阶 / 超影扫荡 / 进阶 / 三入口）不被改动。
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
HELPERS = {
    "_current_armor_name",
    "_ensure_available_armor",
    "_mark_armor_unavailable",
    "_skip_when_materials_unopened",
}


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
        if node.name in HELPERS or is_equipment_handler:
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


class EquipmentRotationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = TASK_FILE.read_text(encoding="utf-8")
        cls.task_type = _load_task_class()

    def _task(self, current_index=0, texts=(), clickable=(), unavailable=(),
              ocr_raises=False):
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
        task._equipment_unavailable = set(unavailable)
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

    def test_rotation_candidates_exclude_headgear(self):
        candidates = self.source.split("armor_switch_candidates")[1].split(")")[0]
        self.assertNotIn("头盔", candidates, "头盔不参与轮换（它没有可合成的材料位）")

    # ---------------- 「未开启」只做标记 ----------------

    def test_unopened_marks_armor_without_switching_here(self):
        task = self._task(current_index=0, texts=["未开启"])
        self.assertTrue(task._skip_when_materials_unopened())
        self.assertIn("武器", task._equipment_unavailable)
        task.config.set_task_exe_param.assert_not_called()
        task.operationer.click_and_wait.assert_not_called()
        task._XiaoHaoTiLi__update_progress.assert_not_called()

    def test_no_unopened_text_does_nothing(self):
        task = self._task(texts=["可扫荡", "一键添加"])
        self.assertFalse(task._skip_when_materials_unopened())
        self.assertEqual(task._equipment_unavailable, set())
        task.config.set_task_exe_param.assert_not_called()

    def test_empty_ocr_result_does_nothing(self):
        task = self._task(texts=())
        self.assertFalse(task._skip_when_materials_unopened())
        self.assertEqual(task._equipment_unavailable, set())

    # ---------------- 换装备（_ensure_available_armor） ----------------

    def test_available_armor_needs_no_switch(self):
        task = self._task(current_index=3)
        self.assertTrue(task._ensure_available_armor())
        task.config.set_task_exe_param.assert_not_called()

    def test_switches_to_next_candidate_and_persists(self):
        task = self._task(current_index=0, unavailable={"武器"})
        self.assertTrue(task._ensure_available_armor())
        task.config.set_task_exe_param.assert_called_once_with("消耗体力", "合成目标装备", 2)
        warns = [str(c) for c in task.logger.info.call_args_list]
        self.assertTrue(any("胸甲" in w for w in warns))

    def test_switch_skips_already_unavailable_candidates(self):
        task = self._task(current_index=0, unavailable={"武器", "胸甲"})
        self.assertTrue(task._ensure_available_armor())
        self.assertEqual(task.config.set_task_exe_param.call_args.args, ("消耗体力", "合成目标装备", 3))

    def test_switch_from_headgear_starts_at_first_candidate(self):
        task = self._task(current_index=1, unavailable={"头盔"})
        self.assertTrue(task._ensure_available_armor())
        self.assertEqual(task.config.set_task_exe_param.call_args.args, ("消耗体力", "合成目标装备", 0))

    def test_all_candidates_unavailable_returns_false(self):
        task = self._task(current_index=0,
                          unavailable={"武器", "胸甲", "忍之书", "项链", "戒指"})
        self.assertFalse(task._ensure_available_armor())
        task.config.set_task_exe_param.assert_not_called()

    # ---------------- 「装备」处理函数 ----------------

    def test_handler_skips_subtask_when_all_armor_unavailable(self):
        task = self._task(current_index=0,
                          unavailable={"武器", "胸甲", "忍之书", "项链", "戒指"})
        task.handle_equipment()
        task._XiaoHaoTiLi__update_progress.assert_called_once_with()
        task._XiaoHaoTiLi__set_next_scene.assert_called_once_with()
        task.operationer.click_and_wait.assert_not_called()

    def test_handler_clicks_configured_armor(self):
        task = self._task(current_index=4, clickable={"可扫荡"})
        task.handle_equipment()
        self.assertEqual(task.operationer.click_and_wait.call_args_list[0].args, ("项链",))

    def test_buttons_keep_original_priority(self):
        for action in ("可合成", "可扫荡"):
            with self.subTest(action=action):
                task = self._task(clickable={action})
                self.assertFalse(task.handle_equipment())
                task.operationer.ocr_recognize.assert_not_called()
                self.assertNotIn("武器", task._equipment_unavailable,
                                 "正常路径不应误标记装备不可用")

    def test_one_key_add_ocr_fallback(self):
        task = self._task(clickable={"可装备", "一键添加_OCR"})
        self.assertFalse(task.handle_equipment())
        task.operationer.click_and_wait.assert_any_call(
            "一键添加_OCR", match_text="一键添加", full_match=True)
        warns = [str(c) for c in task.logger.warning.call_args_list]
        self.assertFalse(any("未能点击" in w for w in warns),
                         "OCR 兜底点到了就不该记 warning")

    def test_one_key_add_failure_keeps_trying_other_entries(self):
        """P2：「可装备」命中但「一键添加」点不到 → 继续试[可合成]/[可扫荡]，不留死路。"""
        task = self._task(clickable={"可装备", "可扫荡"})
        self.assertFalse(task.handle_equipment())
        names = [call.args[0] for call in task.operationer.click_and_wait.call_args_list]
        self.assertEqual(names, ["武器", "超影扫荡", "进阶", "可装备", "一键添加",
                                 "一键添加_OCR", "可合成", "可扫荡"])
        warns = [str(c) for c in task.logger.warning.call_args_list]
        self.assertTrue(any("继续尝试其它入口" in w for w in warns))

    def test_one_key_add_failure_falls_back_to_unopened_check(self):
        task = self._task(clickable={"可装备"}, texts=["未开启"])
        self.assertFalse(task.handle_equipment())
        self.assertIn("武器", task._equipment_unavailable)
        self.assertFalse(task._XiaoHaoTiLi__update_progress.called,
                         "只有候选全不可用时才跳过子任务")

    def test_advanced_takes_precedence(self):
        task = self._task(clickable={"进阶", "可装备"})
        self.assertFalse(task.handle_equipment())
        names = [call.args[0] for call in task.operationer.click_and_wait.call_args_list]
        self.assertEqual(names, ["武器", "超影扫荡", "进阶"])

    def test_super_shadow_takes_precedence(self):
        task = self._task(clickable={"超影扫荡", "可装备"})
        self.assertFalse(task.handle_equipment())
        task._XiaoHaoTiLi__update_progress.assert_called_once_with()
        task._XiaoHaoTiLi__set_next_scene.assert_called_once_with()

    def test_full_level_armor_skips_subtask(self):
        task = self._task()
        task.operationer.detect_element.return_value = True
        self.assertFalse(task.handle_equipment())
        task._XiaoHaoTiLi__update_progress.assert_called_once_with()
        task._XiaoHaoTiLi__set_next_scene.assert_called_once_with()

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
