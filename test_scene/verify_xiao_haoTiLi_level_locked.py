# -*- coding: utf-8 -*-
"""验证「消耗体力」材料详情分支对「关卡未开放」提示的处理。

背景：低等级账号在材料详情点「扫荡」后，关卡未开放会弹提示且画面不跳转，
`装备-材料详情` 处理函数被反复触发，任务卡死不跳过该子任务。

断言：
1. 存在「探测 + 关闭」提示的方法，且以整屏 OCR 区域识别「未开放」；
2. 识别到提示后优先点「确定/知道了/关闭」，都点不到时回退返回键；
3. 未识别到提示时不动作（不误关正常界面）；
4. 处理函数在点过「扫荡」之后才做提示判定，并在判定成立时标记完成并推进下一场景；
5. 存在「连续点击不跳转」的次数上限兜底；
6. 不引入固定账号等级/设备判断。
"""
import ast
import logging
import types
import unittest
from pathlib import Path

logging.basicConfig(level=logging.CRITICAL)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
TASK_FILE = _PROJECT_ROOT / "backend" / "core" / "legacy" / "Task" / "XiaoHaoTiLi.py"


def _load_func(tree, name):
    return next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == name
    )


class LevelLockedNoticeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = TASK_FILE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def _run_dismiss(self, texts, clickable):
        """在假环境里执行 _dismiss_level_locked_notice。"""
        clicks = []
        pressed = []

        class FakeOperationer:
            def get_element(self, name):
                assert name == "一键扫荡"
                return types.SimpleNamespace(scene_id="scene-material")

            def ocr_recognize(self, area):
                return [types.SimpleNamespace(text=t) for t in texts]

            def click_and_wait(self, element, match_text="", **kwargs):
                clicks.append(match_text)
                return match_text in clickable

            def press_key(self, key, wait_time=0):
                pressed.append(key)

        namespace = {
            "Element": lambda **kwargs: types.SimpleNamespace(**kwargs),
            "ElementType": types.SimpleNamespace(OCR_AREA=2),
        }
        exec(
            compile(ast.Module(body=[_load_func(self.tree, "_material_sweep_area")],
                               type_ignores=[]), str(TASK_FILE), "exec"),
            namespace,
        )
        exec(
            compile(ast.Module(body=[_load_func(self.tree, "_dismiss_level_locked_notice")],
                               type_ignores=[]), str(TASK_FILE), "exec"),
            namespace,
        )
        task = types.SimpleNamespace(
            operationer=FakeOperationer(),
            logger=logging.getLogger("fake"),
        )
        task._material_sweep_area = types.MethodType(
            namespace["_material_sweep_area"], task
        )
        result = namespace["_dismiss_level_locked_notice"](task)
        return result, clicks, pressed

    def test_dismiss_when_notice_present(self):
        ok, clicks, pressed = self._run_dismiss(["关卡未开放"], {"确定"})
        self.assertTrue(ok, "识别到「未开放」应判定为已处理")
        self.assertIn("确定", clicks)
        self.assertEqual(pressed, [], "点到按钮时不应再按返回键")

    def test_no_back_key_when_buttons_missing(self):
        ok, clicks, pressed = self._run_dismiss(["关卡未开放"], set())
        self.assertFalse(ok, "按钮都点不到时不应判定为已处理")
        self.assertEqual(pressed, [], "绝不能按系统返回键：会在主场景弹出「是否退出游戏」")

    def test_exit_game_dialog_is_not_clicked(self):
        ok, clicks, pressed = self._run_dismiss(
            ["是否退出游戏", "关卡未开放"], {"确定"}
        )
        self.assertFalse(ok, "出现退出游戏确认框时不能判定为已处理")
        self.assertNotIn("确定", clicks, "点击「确定」会直接退出游戏")
        self.assertEqual(pressed, [])

    def test_no_action_without_notice(self):
        ok, clicks, pressed = self._run_dismiss(["一键扫荡", "合成", "装备"], {"确定"})
        self.assertFalse(ok, "没有提示文案时不应判定为已处理")
        self.assertEqual(clicks, [])
        self.assertEqual(pressed, [])

    def test_detects_against_full_screen_ocr(self):
        func = _load_func(self.tree, "_material_sweep_area")
        consts = {n.value for n in ast.walk(func)
                  if isinstance(n, ast.Constant) and isinstance(n.value, int)}
        self.assertIn(1600, consts)
        self.assertIn(900, consts, "探测区域应为整屏，避免提示位置变化后漏判")

    def test_handler_skips_after_detection(self):
        handler = next(
            node for node in ast.walk(self.tree)
            if isinstance(node, ast.FunctionDef)
            and any(
                isinstance(d, ast.Call) and getattr(d.func, "id", "") == "TransitionOn"
                and d.args and getattr(d.args[0], "value", None) == "装备-材料详情"
                for d in node.decorator_list
            )
        )
        body = ast.unparse(handler)
        self.assertIn("_dismiss_level_locked_notice()", body)
        self.assertIn("__update_progress()", body)
        self.assertIn("__set_next_scene()", body)
        self.assertIn("一键扫荡", body)
        self.assertLess(body.index("click_and_wait('一键扫荡')"),
                        body.index("_dismiss_level_locked_notice()"),
                        "应先尝试扫荡，再判定提示")
        self.assertIn("_material_sweep_count", body, "缺少连续点击兜底计数")

    def test_no_system_back_key_in_task(self):
        source = self.source
        self.assertNotIn(
            'press_key("BACK")', source,
            "任务中禁止按系统返回键：会弹出「是否退出游戏」并被误点确定",
        )

    def test_no_hardcoded_level_or_device(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                self.assertNotRegex(
                    node.value, r"(?i)(level|等级数值|机型)",
                    "任务文件不应写入账号等级/设备判断",
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
