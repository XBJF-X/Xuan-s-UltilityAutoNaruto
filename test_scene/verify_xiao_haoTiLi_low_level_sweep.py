# -*- coding: utf-8 -*-
"""验证「消耗体力」材料详情分支：低等级「扫荡」按钮 + 「关卡未开放」跳过。

Issue #6：低等级账号材料详情按钮文案为「扫荡」，高等级账号为「一键扫荡」。
原实现只做 IMG 模板匹配「一键扫荡」，低等级界面匹配失败后落到「合成/装备」。

当前实现（全部走资源库元素，任务内不手搓 OCR_AREA）：
- 扫荡：模板 `一键扫荡` 优先；失败后用 OCR 元素 `材料详情按钮_OCR` +
  `match_text="扫荡"` + `full_match=True` 兜底（低等级按钮是纯文字）；
- 关卡未开放：**点中任意一种扫荡按钮之后**用模板元素 `关卡未开放` 判定（max_time=0.5），
  命中即把当前装备记为不可用、点 X 退出材料详情，下一轮在「装备」场景换一件；
- 提交：OCR 元素 `材料详情按钮_OCR` + `match_text="提交"` + `full_match=True`。

断言：
1. 模板「一键扫荡」优先，OCR「扫荡」兜底紧随其后（full_match 精确匹配）；
2. 资源库里确实存在 `关卡未开放`（IMG）与 `材料详情按钮_OCR`（OCR_AREA）；
3. 任务内没有任何 `Element(...)` / `ElementType` 构造，也没有整屏 OCR；
4. 「关卡未开放」用 `detect_element` 模板判定，且只在点中扫荡后判定；
5. 已删除的逻辑不回归：整屏 OCR、退出游戏判断、BACK、20s 窗口 + 3 次计数；
6. 隔离执行真实处理函数，验证分支优先级、跳过行为与返回值。
"""
import ast
import logging
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import Mock

logging.basicConfig(level=logging.CRITICAL)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
TASK_FILE = _PROJECT_ROOT / "backend" / "core" / "legacy" / "Task" / "XiaoHaoTiLi.py"
DB_FILE = _PROJECT_ROOT / "src" / "database.db"
DETAIL_SCENE = "装备-材料详情"
LEVEL_LOCKED = "关卡未开放"
SWEEP_OCR = "材料详情按钮_OCR"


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
    """按 `(元素名, match_text)` 决定点击是否命中；detect 只认「关卡未开放」。

    注意：`材料详情按钮_OCR` 同时用于「扫荡」与「提交」，所以命中判定必须带 match_text，
    不能只按元素名（否则"提交"会误命中"扫荡"的桩）。
    """

    def __init__(self, hits=(), level_locked=False):
        self.hits = {(element, match_text) for element, match_text in hits}
        self.level_locked = level_locked
        self.calls = []
        self.detect_calls = []

    def click_and_wait(self, element, match_text="", full_match=False, **kwargs):
        self.calls.append((element, match_text, full_match, dict(kwargs)))
        return (element, match_text) in self.hits

    def detect_element(self, element, match_text="", full_match=False, **kwargs):
        self.detect_calls.append((element, kwargs))
        return bool(self.level_locked) if element == LEVEL_LOCKED else False


def _names(op):
    return [call[0] for call in op.calls]


def _keys(op):
    return [(call[0], call[1]) for call in op.calls]


class XiaoHaoTiLiSweepTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = TASK_FILE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)
        cls.task_class = _task_class()
        cls.handler = _detail_handler(cls.task_class)
        cls.handler_body = ast.unparse(cls.handler)

    # ---------------- 资源库元素 ----------------

    def test_resource_library_has_required_elements(self):
        con = sqlite3.connect(str(DB_FILE))
        try:
            rows = con.execute(
                """select e.name, e.type, e.symbol from element e
                   join scene s on s.id = e.scene_id
                   where s.name = ? and e.name in ('关卡未开放', '材料详情按钮_OCR')""",
                (DETAIL_SCENE,)).fetchall()
        finally:
            con.close()
        found = {name: (etype, symbol) for name, etype, symbol in rows}
        self.assertIn(LEVEL_LOCKED, found, "资源库缺少「关卡未开放」提示模板元素")
        self.assertEqual(found[LEVEL_LOCKED][0], "IMG")
        self.assertFalse(found[LEVEL_LOCKED][1], "提示元素不能是标志元素")
        self.assertIn(SWEEP_OCR, found, "资源库缺少「扫荡/提交」用的 OCR 元素")
        self.assertEqual(found[SWEEP_OCR][0], "OCR_AREA")
        self.assertFalse(found[SWEEP_OCR][1], "OCR 元素不能是标志元素")

    # ---------------- 源码/结构断言 ----------------

    def test_template_first_then_sweep_ocr(self):
        # ast.unparse 统一用单引号
        template_at = self.handler_body.index("'一键扫荡'")
        fallback_at = self.handler_body.index("match_text='扫荡'")
        self.assertLess(template_at, fallback_at,
                        "模板匹配必须优先于 OCR「扫荡」兜底")

    def test_sweep_fallback_is_ocr_full_match(self):
        self.assertIn(f'"{SWEEP_OCR}", match_text="扫荡", full_match=True',
                      self.source,
                      "低等级兜底应是 OCR 精确匹配「扫荡」")
        # 兜底点击不等画面稳定（wait_time=0），直接进入提示判定
        self.assertIn("match_text=\"扫荡\", full_match=True,wait_time=0", self.source,
                      "OCR 兜底点击应带 wait_time=0")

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

    def test_submit_uses_ocr_element_with_full_match(self):
        self.assertIn(f'"{SWEEP_OCR}", match_text="提交", full_match=True', self.source)

    def test_level_locked_uses_template_element(self):
        self.assertIn('detect_element("关卡未开放"', self.source,
                      "「关卡未开放」应使用资源库模板元素判定")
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
        task._mark_armor_unavailable = Mock()
        task._XiaoHaoTiLi__update_progress = Mock()
        task._XiaoHaoTiLi__set_next_scene = Mock(return_value=False)
        result = task.handle_material_detail()
        return result, op, task

    def test_template_success_keeps_original_priority(self):
        result, op, task = self._run({("一键扫荡", "")})
        self.assertFalse(result)
        self.assertEqual(_keys(op), [("一键扫荡", "")])
        self.assertEqual(len(op.detect_calls), 1, "模板点击后也要判定提示")
        task._mark_armor_unavailable.assert_not_called()
        task._XiaoHaoTiLi__update_progress.assert_not_called()

    def test_sweep_ocr_fallback_after_template_miss(self):
        result, op, _task = self._run({(SWEEP_OCR, "扫荡")})
        self.assertFalse(result)
        self.assertEqual(_keys(op), [("一键扫荡", ""), (SWEEP_OCR, "扫荡")])
        self.assertEqual(op.calls[1][2], True, "OCR 兜底必须 full_match（避免「扫荡10次」误匹配）")
        self.assertEqual(op.calls[1][3].get("wait_time"), 0,
                         "OCR 兜底点击不等画面稳定，直接进入提示判定")

    def test_level_locked_marks_armor_and_exits_detail(self):
        """点中[扫荡]后命中「关卡未开放」→ 标记装备不可用 + 点 X 退出材料详情。"""
        result, op, task = self._run({(SWEEP_OCR, "扫荡")}, level_locked=True)
        self.assertFalse(result)
        self.assertEqual(op.detect_calls[0][0], LEVEL_LOCKED)
        self.assertLessEqual(op.detect_calls[0][1].get("max_time"), 1.0,
                             "提示判定应有短超时，不做长重试")
        task._mark_armor_unavailable.assert_called_once_with("关卡未开放")
        self.assertIn("X", _names(op),
                      "命中提示后应退出材料详情，交给「装备」场景换一件再试")
        task._XiaoHaoTiLi__update_progress.assert_not_called()
        task._XiaoHaoTiLi__set_next_scene.assert_not_called()

    def test_level_locked_covered_on_template_branch_too(self):
        """高等级「一键扫荡」之后弹提示也要能判定（不再只在扫荡兜底分支）。"""
        result, op, task = self._run({("一键扫荡", "")}, level_locked=True)
        self.assertFalse(result)
        task._mark_armor_unavailable.assert_called_once_with("关卡未开放")
        self.assertIn("X", _names(op))

    def test_level_locked_not_marked_when_hint_absent(self):
        result, op, task = self._run({(SWEEP_OCR, "扫荡")}, level_locked=False)
        self.assertFalse(result)
        self.assertEqual(op.detect_calls[0][0], LEVEL_LOCKED)
        task._mark_armor_unavailable.assert_not_called()
        self.assertNotIn("X", _names(op),
                         "没有提示就不要退出材料详情")

    def test_composition_and_equipment_keep_original_priority(self):
        for action in ("合成", "装备"):
            with self.subTest(action=action):
                result, op, _task = self._run({(action, "")})
                self.assertFalse(result)
                self.assertEqual(_names(op)[0], "一键扫荡")
                self.assertIn((SWEEP_OCR, "扫荡"), _keys(op),
                              "模板未命中时应先试 OCR「扫荡」")
                self.assertEqual(_keys(op)[-1], (action, ""),
                                 f"[{action}]命中后不再往下尝试")
                self.assertNotIn((SWEEP_OCR, "提交"), _keys(op),
                                 "命中[合成]/[装备]后不应再试[提交]")
                self.assertEqual(op.detect_calls, [],
                                 "没点中[扫荡]时不做「关卡未开放」判定")

    def test_submit_is_last_fallback_with_full_match(self):
        result, op, task = self._run({(SWEEP_OCR, "提交")})
        self.assertFalse(result)
        self.assertEqual(_keys(op), [
            ("一键扫荡", ""),
            (SWEEP_OCR, "扫荡"),
            ("合成", ""),
            ("装备", ""),
            (SWEEP_OCR, "提交"),
        ])
        self.assertEqual(op.calls[-1][1:3], ("提交", True))
        self.assertEqual(op.detect_calls, [])
        task._XiaoHaoTiLi__update_progress.assert_not_called()

    def test_nothing_matched_returns_false_without_skipping(self):
        result, op, task = self._run(set())
        self.assertFalse(result)
        self.assertEqual(len(op.calls), 5)
        self.assertEqual(op.detect_calls, [])
        task._XiaoHaoTiLi__update_progress.assert_not_called()
        task._XiaoHaoTiLi__set_next_scene.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
