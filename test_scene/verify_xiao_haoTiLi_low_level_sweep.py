# -*- coding: utf-8 -*-
"""验证「消耗体力」材料详情分支在低等级账号下能识别「扫荡」按钮，并处理「关卡未开放」。

Issue #6：低等级账号材料详情按钮文案为「扫荡」，高等级账号为「一键扫荡」。
原实现只做 IMG 模板匹配「一键扫荡」，低等级界面匹配失败后落到「合成/装备」。

实现方式（全部走资源库元素，任务内不再手搓 OCR_AREA / 整屏 OCR）：
- 扫荡：模板 `一键扫荡` 优先，失败后用 OCR 元素 `材料详情按钮_OCR`
  （ROI 与「一键扫荡」一致，`match_text="扫荡"`）兜底；
- 提交：同一 OCR 元素 + `match_text="提交"` + `full_match=True`；
- 关卡未开放：点过[扫荡]后用模板元素 `关卡未开放` 判定（一次匹配），
  命中即跳过整个装备合成子任务，不做 OCR、不做连续点击计数兜底。

断言：
1. 模板「一键扫荡」优先，OCR 兜底紧随其后；
2. OCR 分支直接使用资源库元素名，源码里没有任何 `Element(...)` / `ElementType`；
3. 「提交」用 `full_match=True`，避免误点「提交查看」之类的文本；
4. 「超影扫荡」与装备界面原有调用未被改动；
5. 「关卡未开放」用 `detect_element` 模板判定，且只在点过[扫荡]之后才判定；
6. 已删除的整屏 OCR、退出游戏判断、BACK、20s 窗口 + 3 次计数不得回归；
7. 隔离执行真实处理函数，验证分支优先级、关卡未开放的跳过行为与返回值。
"""
import ast
import logging
import unittest
from pathlib import Path
from unittest.mock import Mock

logging.basicConfig(level=logging.CRITICAL)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
TASK_FILE = _PROJECT_ROOT / "backend" / "core" / "legacy" / "Task" / "XiaoHaoTiLi.py"
DETAIL_SCENE = "装备-材料详情"
LEVEL_LOCKED = "关卡未开放"


def _task_class():
    tree = ast.parse(TASK_FILE.read_text(encoding="utf-8"))
    return next(node for node in tree.body if isinstance(node, ast.ClassDef))


def _detail_handler(task_class):
    for node in task_class.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        for decorator in node.decorator_list:
            if (isinstance(decorator, ast.Call)
                    and getattr(decorator.func, "id", "") == "TransitionOn"
                    and decorator.args
                    and getattr(decorator.args[0], "value", None) == DETAIL_SCENE):
                return node
    raise AssertionError(f"未找到 [{DETAIL_SCENE}] 处理函数")


def _load_handler_type():
    """把处理函数单独抽出来执行（保留类名，避免私有属性名被改写）。"""
    task_class = _task_class()
    handler = _detail_handler(task_class)
    method = ast.parse(ast.unparse(handler)).body[0]
    method.decorator_list = []
    method.name = "handle_material_detail"
    isolated = ast.parse(ast.unparse(task_class)).body[0]
    isolated.bases = []
    isolated.decorator_list = []
    isolated.body = [method]
    namespace = {}
    exec(compile(ast.Module(body=[isolated], type_ignores=[]), str(TASK_FILE), "exec"),
         namespace)
    return namespace[task_class.name]


class _FakeOperationer:
    """按 (元素名, match_text) 组合决定点击是否命中；detect 只认「关卡未开放」。"""

    def __init__(self, hits=(), level_locked=False):
        self.hits = {(name, match_text) for name, match_text in hits}
        self.level_locked = level_locked
        self.calls = []
        self.detect_calls = []

    def click_and_wait(self, element, match_text="", full_match=False, **kwargs):
        self.calls.append((element, match_text, full_match))
        return (element, match_text) in self.hits

    def detect_element(self, element, match_text="", full_match=False, **kwargs):
        self.detect_calls.append((element, kwargs))
        return bool(self.level_locked) if element == LEVEL_LOCKED else False


class XiaoHaoTiLiSweepTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = TASK_FILE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)
        cls.task_class = _task_class()
        cls.handler = _detail_handler(cls.task_class)
        cls.handler_body = ast.unparse(cls.handler)

    # ---------------- 源码/结构断言 ----------------

    def test_material_detail_keeps_template_first(self):
        # ast.unparse 会把字符串常量统一成单引号，这里按元素名比较位置
        self.assertLess(
            self.handler_body.index("一键扫荡"),
            self.handler_body.index("材料详情按钮_OCR"),
            "模板匹配必须优先于 OCR 兜底",
        )

    def test_material_detail_uses_resource_ocr_element(self):
        self.assertIn('click_and_wait("材料详情按钮_OCR", match_text="扫荡")',
                      self.source,
                      "扫荡兜底应直接使用资源库元素 [材料详情按钮_OCR]")

    def test_no_handmade_ocr_area_in_task(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = getattr(func, "id", None) or getattr(func, "attr", None)
                self.assertNotEqual(name, "Element",
                                    "任务内不应再手搓 OCR_AREA 元素，改用资源库元素")
            if isinstance(node, ast.Attribute):
                self.assertNotEqual(node.attr, "OCR_AREA",
                                    "任务内不应再引用 ElementType.OCR_AREA")
        self.assertNotIn("from backend.tools.models import", self.source)
        self.assertNotIn("from backend.core.enums import", self.source)

    def test_submit_uses_full_match(self):
        self.assertIn('"材料详情按钮_OCR", match_text="提交", full_match=True', self.source)

    def test_level_locked_uses_template_element(self):
        self.assertIn('detect_element("关卡未开放"', self.source,
                      "「关卡未开放」应使用资源库模板元素判定")
        # 不允许退回整屏 OCR / 关闭弹窗的旧实现
        self.assertNotIn("_dismiss_level_locked_notice", self.source)
        self.assertNotIn('ocr_recognize("关卡未开放"', self.source)

    def test_super_shadow_branch_unchanged(self):
        self.assertIn('click_and_wait("超影扫荡")', self.source)
        self.assertNotIn('click_and_wait("超影扫荡", match_text="扫荡")', self.source)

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

    def test_removed_guards_do_not_come_back(self):
        """整屏 OCR 兜底、退出游戏判断、BACK、连续点击计数均已删除。"""
        for removed in (
            "_dismiss_level_locked_notice",
            "_material_sweep_area",
            "_click_material_sweep_by_ocr",
            "_click_material_submit_by_ocr",
            "_material_sweep_count",
            "_material_sweep_last_ts",
            "退出游戏",
            "退出登录",
            "press_key",
        ):
            self.assertNotIn(removed, self.source, f"已删除的逻辑不应回归: {removed}")

    def test_no_hardcoded_level_or_device(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                self.assertNotRegex(
                    node.value,
                    r"(?i)(level|等级|分辨率|机型)",
                    "任务文件不应写入账号等级/设备判断",
                )

    # ---------------- 行为断言（隔离执行真实处理函数） ----------------

    def _run(self, hits, level_locked=False):
        op = _FakeOperationer(hits, level_locked=level_locked)
        task = _load_handler_type()()
        task.operationer = op
        task.logger = Mock()
        task.current_task = "装备合成"
        task._XiaoHaoTiLi__update_progress = Mock()
        task._XiaoHaoTiLi__set_next_scene = Mock(return_value=False)
        result = task.handle_material_detail()
        return result, op, task

    def test_template_success_keeps_original_priority(self):
        result, op, task = self._run({("一键扫荡", "")})
        self.assertFalse(result)
        self.assertEqual(op.calls, [("一键扫荡", "", False)])
        task._XiaoHaoTiLi__update_progress.assert_not_called()
        task._XiaoHaoTiLi__set_next_scene.assert_not_called()

    def test_sweep_ocr_fallback_after_template_miss(self):
        result, op, _task = self._run({("材料详情按钮_OCR", "扫荡")})
        self.assertFalse(result)
        self.assertEqual(op.calls, [
            ("一键扫荡", "", False),
            ("材料详情按钮_OCR", "扫荡", False),
        ])

    def test_composition_and_equipment_keep_original_priority(self):
        for action in ("合成", "装备"):
            with self.subTest(action=action):
                result, op, _task = self._run({(action, "")})
                self.assertFalse(result)
                self.assertEqual(op.calls[-1][:2], (action, ""))
                self.assertEqual(op.detect_calls, [],
                                 "没点[扫荡]时不该做「关卡未开放」判定")

    def test_submit_is_last_fallback_with_full_match(self):
        result, op, task = self._run({("材料详情按钮_OCR", "提交")})
        self.assertFalse(result)
        self.assertEqual(op.calls[-1], ("材料详情按钮_OCR", "提交", True))
        self.assertEqual(len(op.calls), 5, "提交应排在最后一条兜底分支")
        self.assertEqual(op.detect_calls, [], "没点[扫荡]时不做提示判定")
        task._XiaoHaoTiLi__update_progress.assert_not_called()

    def test_nothing_matched_returns_false_without_skipping(self):
        result, op, task = self._run(set())
        self.assertFalse(result, "全不命中时只返回 False，不自行跳过子任务")
        self.assertEqual(len(op.calls), 5)
        self.assertEqual([call[0] for call in op.calls],
                         ["一键扫荡", "材料详情按钮_OCR", "合成", "装备",
                          "材料详情按钮_OCR"])
        self.assertEqual(len(op.detect_calls), 1,
                         "本轮什么都没点到时也要确认一次「关卡未开放」")
        task._XiaoHaoTiLi__update_progress.assert_not_called()

    def test_level_locked_when_nothing_clicked(self):
        """上一轮点[扫荡]弹的提示仍挡着、本轮按钮都点不到 → 命中提示后跳过。"""
        result, op, task = self._run(set(), level_locked=True)
        self.assertFalse(result)
        self.assertEqual(op.detect_calls[0][0], LEVEL_LOCKED)
        task._XiaoHaoTiLi__update_progress.assert_called_once_with()
        task._XiaoHaoTiLi__set_next_scene.assert_called_once_with()

    def test_level_locked_skips_equipment_compose(self):
        result, op, task = self._run({("一键扫荡", "")}, level_locked=True)
        self.assertFalse(result)
        self.assertEqual(op.detect_calls[0][0], LEVEL_LOCKED,
                         "应在点完[扫荡]后用模板元素判定「关卡未开放」")
        task._XiaoHaoTiLi__update_progress.assert_called_once_with()
        task._XiaoHaoTiLi__set_next_scene.assert_called_once_with()

    def test_level_locked_after_ocr_sweep_too(self):
        result, op, task = self._run({("材料详情按钮_OCR", "扫荡")}, level_locked=True)
        self.assertFalse(result)
        self.assertEqual(len(op.detect_calls), 1, "OCR 兜底点完后同样要判定提示")
        task._XiaoHaoTiLi__update_progress.assert_called_once_with()

    def test_level_locked_uses_short_timeout(self):
        """判定是「点完扫荡立刻确认」，不应长时间重试（区别于旧 OCR 兜底）。"""
        _result, op, _task = self._run({("一键扫荡", "")}, level_locked=True)
        max_time = op.detect_calls[0][1].get("max_time")
        self.assertIsNotNone(max_time, "应显式指定 max_time 控制判定耗时")
        self.assertLessEqual(max_time, 1.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
