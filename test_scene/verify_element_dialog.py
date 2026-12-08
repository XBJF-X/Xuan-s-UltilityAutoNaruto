# -*- coding: utf-8 -*-
"""回归：新建元素精简弹窗 ``ElementDialog``（2026-12-08 用户要求）。

资源管理器删除后，``ElementDialog`` 仍被场景编辑器"新建元素"复用。本轮按用户要求
精简为：名称 / 类型 / 标志元素；其余参数走默认值，创建后在编辑器右侧修改。
标志元素勾选时名称自动改为「标志」，取消且未改过则清空。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    import PySide6.QtWidgets  # noqa: F401

    _HAS_QT = True
except Exception:                                   # pragma: no cover
    _HAS_QT = False


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class ElementDialogTest(unittest.TestCase):
    """新建元素弹窗：只保留必要字段 + 默认值 + 标志元素语义。"""

    @classmethod
    def setUpClass(cls):
        import os

        os.environ.setdefault("XUAN_THEME_MODE", "light")
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _dialog(self, **kwargs):
        from ui.dialogs.element_edit import ElementDialog

        dialog = ElementDialog(**kwargs)
        dialog.show()
        self.app.processEvents()
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_only_required_fields_exist(self):
        dialog = self._dialog(scene_id="scene-a")
        for removed in ("scene_box", "match_box", "threshold_spin",
                        "ratio_x_spin", "ratio_y_spin", "roi_x_spin",
                        "roi_y_spin", "roi_w_spin", "roi_h_spin",
                        "ocr_spin", "coord_x_spin", "coord_y_spin",
                        "symbol_check"):
            self.assertFalse(hasattr(dialog, removed), f"被移除字段不应存在：{removed}")
        self.assertTrue(hasattr(dialog, "name_edit"))
        self.assertTrue(hasattr(dialog, "type_box"))
        self.assertTrue(hasattr(dialog, "symbol_switch"))

    def test_defaults_and_base_size(self):
        dialog = self._dialog(scene_id="scene-a", base_size=(800, 600))
        payload = dialog.payload()
        self.assertEqual(payload["match_type"], 0, "默认模板匹配")
        self.assertAlmostEqual(payload["threshold"], 0.8)
        self.assertAlmostEqual(payload["ocr_min_score"], 0.6)
        self.assertAlmostEqual(payload["ratio_x"], 0.5)
        self.assertEqual(payload["roi_width"], 800)
        self.assertEqual(payload["roi_height"], 600)
        self.assertEqual(payload["coordinate_x"], 0)
        self.assertFalse(payload["symbol"])
        self.assertEqual(dialog.scene_id(), "scene-a")

    def test_symbol_checked_renames_to_badge(self):
        dialog = self._dialog(scene_id="scene-a")
        self.assertEqual(dialog.name_edit.height() > 0, True)
        dialog.symbol_switch.setChecked(True)
        self.assertEqual(dialog.name_edit.text(), "标志")
        dialog.symbol_switch.setChecked(False)
        self.assertEqual(dialog.name_edit.text(), "", "取消且未改过时清空，允许重填")

    def test_type_change_resets_symbol(self):
        dialog = self._dialog(scene_id="scene-a", type_defaults=True)
        dialog.name_edit.setText("自己的名字")
        dialog.symbol_switch.setChecked(True)
        dialog.type_box.setCurrentIndex(1)          # 坐标
        self.assertFalse(dialog.symbol_switch.isChecked())
        self.assertEqual(dialog.name_edit.text(), "",
                         "类型切换重置标志时，名称若仍是「标志」则清空")

    def test_requires_name(self):
        dialog = self._dialog(scene_id="scene-a")
        dialog.name_edit.setText("")
        dialog._on_accept()
        self.assertEqual(dialog.result(), 0, "名称空时不能接受")
        dialog.name_edit.setText("返回")
        dialog._on_accept()
        self.assertNotEqual(dialog.result(), 0)

    def test_dense_controls_use_line_switch(self):
        from ui.resources.theme import px
        from ui.widgets.switch import LineSwitch

        dialog = self._dialog(scene_id="scene-a")
        self.assertIsInstance(dialog.symbol_switch, LineSwitch)
        self.assertEqual(dialog.name_edit.height(), px(26))
        self.assertEqual(dialog.type_box.height(), px(26))
        self.assertEqual(dialog.symbol_switch.height(), px(14),
                         "拨杆高度应接近字体、比原来的 26px 更矮")


if __name__ == "__main__":
    unittest.main(verbosity=2)
