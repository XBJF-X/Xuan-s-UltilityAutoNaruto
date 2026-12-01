# -*- coding: utf-8 -*-
"""验证「消耗体力」材料详情分支在低等级账号下能识别「扫荡」按钮。

Issue #6：低等级账号材料详情按钮文案为「扫荡」，高等级账号为「一键扫荡」。
原实现只做 IMG 模板匹配「一键扫荡」，低等级界面匹配失败后落到「合成/装备」。
修复保留原模板优先，失败后用同一元素的 ROI 构造 OCR 区域并匹配「扫荡」。

断言：
1. 材料详情分支保留原「一键扫荡」模板调用；
2. 模板失败后走 OCR 兜底，且兜底使用原元素 ROI 与 match_text="扫荡"；
3. 「超影扫荡」分支未被改动；
4. 未引入固定坐标/账号等级判断。
"""
import ast
import copy
import logging
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

logging.basicConfig(level=logging.CRITICAL)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent

TASK_FILE = _PROJECT_ROOT / "backend" / "core" / "legacy" / "Task" / "XiaoHaoTiLi.py"


class XiaoHaoTiLiSweepTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = TASK_FILE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def test_material_detail_keeps_template_first(self):
        self.assertIn('click_and_wait("一键扫荡")', self.source)
        self.assertLess(
            self.source.index('click_and_wait("一键扫荡")'),
            self.source.index("_click_material_sweep_by_ocr()"),
            "模板匹配必须优先于 OCR 兜底",
        )

    def test_material_detail_has_ocr_fallback(self):
        self.assertIn("def _click_material_sweep_by_ocr", self.source)
        for snippet in (
            'self.operationer.get_element("一键扫荡")',
            "type=ElementType.OCR_AREA",
            "roi_x=source.roi_x",
            "roi_y=source.roi_y",
            "roi_width=source.roi_width",
            "roi_height=source.roi_height",
            'match_text="扫荡"',
        ):
            self.assertIn(snippet, self.source, f"OCR 兜底缺少: {snippet}")

    def test_ocr_fallback_builds_region_from_template(self):
        func = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, ast.FunctionDef)
            and node.name == "_click_material_sweep_by_ocr"
        )
        source = types.SimpleNamespace(
            scene_id="scene-1",
            ratio_x=0.5,
            ratio_y=0.5,
            roi_x=391,
            roi_y=630,
            roi_width=325,
            roi_height=136,
            ocr_min_score=0.8,
        )
        clicks = []

        class FakeOperationer:
            def get_element(self, name):
                assert name == "一键扫荡"
                return source

            def click_and_wait(self, element, match_text=""):
                clicks.append((element, match_text))
                return True

        namespace = {
            "Element": lambda **kwargs: types.SimpleNamespace(**kwargs),
            "ElementType": types.SimpleNamespace(OCR_AREA=2),
        }
        exec(
            compile(
                ast.Module(body=[func], type_ignores=[]),
                str(TASK_FILE),
                "exec",
            ),
            namespace,
        )

        task = types.SimpleNamespace(operationer=FakeOperationer())
        self.assertTrue(namespace["_click_material_sweep_by_ocr"](task))

        self.assertEqual(clicks[-1][1], "扫荡")
        element = clicks[-1][0]
        self.assertEqual(element.type, 2)
        self.assertEqual(element.roi_x, 391)
        self.assertEqual(element.roi_y, 630)
        self.assertEqual(element.roi_width, 325)
        self.assertEqual(element.roi_height, 136)
        self.assertEqual(element.ocr_min_score, 0.8)

    def test_super_shadow_branch_unchanged(self):
        self.assertIn('click_and_wait("超影扫荡")', self.source)
        self.assertNotIn('click_and_wait("超影扫荡", match_text="扫荡")', self.source)

    def test_no_hardcoded_level_or_device(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                self.assertNotRegex(
                    node.value,
                    r"(?i)(level|等级|分辨率|机型)",
                    "任务文件不应写入账号等级/设备判断",
                )

    def test_other_equipment_calls_unchanged(self):
        for call in (
            'click_and_wait("可装备")',
            'click_and_wait("一键添加")',
            'click_and_wait("可合成")',
            'click_and_wait("可扫荡")',
            'click_and_wait("进阶",max_time=0.5)',
            'click_and_wait("合成")',
            'click_and_wait("装备")',
        ):
            self.assertIn(call, self.source, f"原逻辑调用被改动: {call}")


class XiaoHaoTiLiSubmitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse(TASK_FILE.read_text(encoding="utf-8"))
        task_class = next(node for node in tree.body if isinstance(node, ast.ClassDef))
        methods = []
        for node in task_class.body:
            if not isinstance(node, ast.FunctionDef):
                continue
            is_detail_handler = any(
                isinstance(decorator, ast.Call)
                and getattr(decorator.func, "id", "") == "TransitionOn"
                and decorator.args
                and getattr(decorator.args[0], "value", None) == "装备-材料详情"
                for decorator in node.decorator_list
            )
            if node.name in ("_click_material_sweep_by_ocr", "_click_material_submit_by_ocr") or is_detail_handler:
                method = copy.deepcopy(node)
                method.decorator_list = []
                if is_detail_handler:
                    method.name = "handle_material_detail"
                methods.append(method)
        isolated_class = copy.deepcopy(task_class)
        isolated_class.bases = []
        isolated_class.decorator_list = []
        isolated_class.body = methods
        namespace = {
            "Element": lambda **kwargs: types.SimpleNamespace(**kwargs),
            "ElementType": types.SimpleNamespace(OCR_AREA=2),
            "datetime": datetime,
        }
        exec(compile(ast.Module(body=[isolated_class], type_ignores=[]), str(TASK_FILE), "exec"), namespace)
        cls.task_type = namespace[task_class.name]

    def _task(self, clickable=(), anchor_present=True, count=0):
        task = self.task_type()
        task.operationer = Mock()
        task.operationer.get_element.return_value = types.SimpleNamespace(
            scene_id="scene-material",
            ratio_x=0.5,
            ratio_y=0.5,
            roi_x=391,
            roi_y=630,
            roi_width=325,
            roi_height=136,
            ocr_min_score=0.8,
        ) if anchor_present else None
        task.operationer.click_and_wait.side_effect = (
            lambda element, match_text="", **kwargs:
            (element if isinstance(element, str) else match_text) in clickable
        )
        task.logger = Mock()
        task.current_task = "装备合成"
        task._material_sweep_count = count
        task._material_sweep_last_ts = datetime.now() if count else None
        task._dismiss_level_locked_notice = Mock(return_value=False)
        task._XiaoHaoTiLi__update_progress = Mock()
        task._XiaoHaoTiLi__set_next_scene = Mock(return_value=False)
        return task

    def test_submit_uses_existing_button_region_and_exact_text(self):
        task = self._task({"提交"})
        self.assertTrue(task._click_material_submit_by_ocr())
        call = task.operationer.click_and_wait.call_args
        area = call.args[0]
        self.assertEqual(area.type, 2)
        self.assertEqual((area.roi_x, area.roi_y, area.roi_width, area.roi_height), (391, 630, 325, 136))
        self.assertEqual((area.ratio_x, area.ratio_y), (0.5, 0.5))
        self.assertEqual(area.ocr_min_score, 0.8)
        self.assertEqual(call.kwargs, {"match_text": "提交", "full_match": True})

    def test_missing_region_does_not_click(self):
        task = self._task({"提交"}, anchor_present=False)
        self.assertFalse(task._click_material_submit_by_ocr())
        task.operationer.click_and_wait.assert_not_called()

    def test_submit_not_found_returns_false(self):
        task = self._task()
        self.assertFalse(task._click_material_submit_by_ocr())
        task.operationer.press_key.assert_not_called()

    def test_submit_at_retry_limit_resets_counter_without_skipping(self):
        task = self._task({"提交"}, count=2)
        self.assertFalse(task.handle_material_detail())
        self.assertEqual(task.operationer.click_and_wait.call_args.kwargs["match_text"], "提交")
        self.assertEqual(task._material_sweep_count, 0)
        self.assertIsNone(task._material_sweep_last_ts)
        self.assertEqual(task.current_task, "装备合成")
        task._dismiss_level_locked_notice.assert_not_called()
        task._XiaoHaoTiLi__update_progress.assert_not_called()
        task._XiaoHaoTiLi__set_next_scene.assert_not_called()
        task.operationer.press_key.assert_not_called()

    def test_template_success_keeps_original_priority(self):
        task = self._task({"一键扫荡", "提交"})
        self.assertFalse(task.handle_material_detail())
        task.operationer.click_and_wait.assert_called_once_with("一键扫荡")

    def test_sweep_ocr_success_keeps_original_priority(self):
        task = self._task({"扫荡", "提交"})
        self.assertFalse(task.handle_material_detail())
        self.assertEqual(task.operationer.click_and_wait.call_count, 2)
        self.assertEqual(task.operationer.click_and_wait.call_args.kwargs["match_text"], "扫荡")

    def test_composition_and_equipment_keep_original_priority(self):
        for action in ("合成", "装备"):
            with self.subTest(action=action):
                task = self._task({action, "提交"})
                self.assertFalse(task.handle_material_detail())
                self.assertEqual(task.operationer.click_and_wait.call_args.args, (action,))
                task._XiaoHaoTiLi__update_progress.assert_not_called()

    def test_missing_buttons_do_not_mark_task_complete_on_first_attempt(self):
        task = self._task()
        self.assertFalse(task.handle_material_detail())
        task._XiaoHaoTiLi__update_progress.assert_not_called()
        task._XiaoHaoTiLi__set_next_scene.assert_not_called()
        task.operationer.press_key.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
