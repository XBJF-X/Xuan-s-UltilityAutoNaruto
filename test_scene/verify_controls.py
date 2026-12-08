# -*- coding: utf-8 -*-
"""回归：参数页控件统一 / 滚轮行为（2026-12-08 用户要求）。

覆盖：
* 下拉框滚轮不改选中项；阈值数字框可用滚轮调整；普通数字框不响应滚轮；
* 场景编辑器/配置设置/设置页/任务参数/预约弹窗的输入框、下拉框、数字框统一
  26px（按 SCALE）高、13px 字号，按钮为 compact 26px；
* 标志元素使用绿色拨杆 ``LineSwitch``（ElementDialog 与场景编辑器）。
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XUAN_THEME_MODE", "light")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from PySide6.QtCore import QObject, QPoint, QPointF, Qt, Signal
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import (
        QApplication, QComboBox, QDateTimeEdit, QDoubleSpinBox, QLineEdit,
        QPushButton, QSpinBox, QTimeEdit, QWidget,
    )

    _HAS_QT = True
except Exception:                                   # pragma: no cover
    _HAS_QT = False


def _wheel(widget, delta: int = 120) -> None:
    pos = QPointF(widget.width() / 2, widget.height() / 2)
    global_pos = QPointF(widget.mapToGlobal(QPoint(1, 1)))
    event = QWheelEvent(
        pos, global_pos, QPoint(0, 0), QPoint(0, delta),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(widget, event)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class WheelBehaviourTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def test_combo_ignores_wheel(self):
        from ui.widgets.controls import NoWheelComboBox

        combo = NoWheelComboBox()
        combo.addItems(["A", "B", "C"])
        combo.setCurrentIndex(1)
        combo.show()
        self.app.processEvents()
        _wheel(combo, 120)
        self.assertEqual(combo.currentIndex(), 1, "滚轮不能改下拉框选中项")
        _wheel(combo, -120)
        self.assertEqual(combo.currentIndex(), 1)
        combo.deleteLater()

    def test_threshold_spin_accepts_wheel(self):
        from ui.widgets.controls import ThresholdSpinBox

        spin = ThresholdSpinBox()
        spin.setRange(0.0, 1.0)
        spin.setSingleStep(0.01)
        spin.setDecimals(2)
        spin.setValue(0.8)
        spin.show()
        self.app.processEvents()
        _wheel(spin, 120)
        self.assertAlmostEqual(spin.value(), 0.81, places=2)
        _wheel(spin, -120)
        self.assertAlmostEqual(spin.value(), 0.80, places=2)
        spin.deleteLater()

    def test_plain_spin_ignores_wheel(self):
        from ui.widgets.controls import NoWheelDoubleSpinBox

        spin = NoWheelDoubleSpinBox()
        spin.setRange(0.0, 1.0)
        spin.setSingleStep(0.01)
        spin.setValue(0.5)
        spin.show()
        self.app.processEvents()
        _wheel(spin, 120)
        self.assertAlmostEqual(spin.value(), 0.5, places=2)
        spin.deleteLater()


class _FakeHttp(QObject):
    json_ready = Signal(str, object)
    failed = Signal(str, str)

    def get(self, *args, **kwargs):
        return None


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class DenseControlsTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    @staticmethod
    def _height():
        from ui.resources.theme import px

        return px(26)

    @staticmethod
    def _switch_height():
        from ui.resources.theme import px

        return px(14)

    def _collect(self, root: QWidget):
        return (root.findChildren(QLineEdit) + root.findChildren(QComboBox)
                + root.findChildren(QSpinBox) + root.findChildren(QDoubleSpinBox))

    def test_scene_editor_dense_and_types(self):
        from ui.views.scene_editor import SceneEditorPage
        from ui.widgets.controls import (
            NoWheelComboBox, ThresholdSpinBox,
        )
        from ui.widgets.switch import LineSwitch

        page = SceneEditorPage()
        page.show()
        self.app.processEvents()
        self.assertIsInstance(page.el_type_box, NoWheelComboBox)
        self.assertIsInstance(page.el_match_box, NoWheelComboBox)
        self.assertIsInstance(page.el_threshold_spin, ThresholdSpinBox)
        self.assertIsInstance(page.ocr_score_spin, ThresholdSpinBox)
        self.assertIsInstance(page.img_symbol_check, LineSwitch)
        self.assertIsInstance(page.ocr_symbol_check, LineSwitch)
        for widget in (page.el_name_edit, page.el_type_box, page.el_match_box,
                       page.el_threshold_spin, page.ocr_score_spin,
                       page.scene_name_edit):
            self.assertEqual(widget.height(), self._height(),
                             f"{type(widget).__name__} 高度应与 compact 按钮一致")
            self.assertEqual(widget.font().pixelSize(),
                             page.el_name_edit.font().pixelSize())
        self.assertEqual(page.img_symbol_check.height(), self._switch_height())
        page.deleteLater()

    def test_line_switch_default_size(self):
        from ui.resources.theme import px
        from ui.widgets.switch import LineSwitch

        switch = LineSwitch()
        self.assertEqual(switch.height(), px(14),
                         "拨杆默认高度应接近字体、比原来的 18px 更矮")
        self.assertEqual(switch.width(), px(30))

    def test_global_ordinary_controls_are_compact(self):
        from ui.app import build_app

        app = build_app(["test"])
        widgets = [QPushButton("普通按钮"), QLineEdit(), QComboBox(),
                   QDateTimeEdit(), QTimeEdit()]
        try:
            for widget in widgets:
                widget.show()
                app.processEvents()
                expected = self._height()
                if isinstance(widget, (QDateTimeEdit, QTimeEdit)):
                    # 日期/时间框带内部按钮，QSS 基准高度可能差 1px；页面会再 dense 到 26
                    self.assertIn(widget.height(), (expected, expected - 1),
                                  f"{type(widget).__name__} 高度应接近 26px")
                else:
                    self.assertEqual(widget.height(), expected,
                                     f"{type(widget).__name__} 应统一 26px")
        finally:
            for widget in widgets:
                widget.deleteLater()

    def test_tooltip_is_compact(self):
        from ui.app import build_app

        app = build_app(["test"])
        qss = app.styleSheet()
        self.assertIn("QToolTip", qss)
        self.assertNotIn("padding: 5px 10px", qss)
        self.assertIn("font-size", qss)

    def test_config_page_dense(self):
        from ui.views.config_page import ConfigSettingsPage

        page = ConfigSettingsPage("cfg-1", {})
        page.show()
        self.app.processEvents()
        for widget in (page.serial, page.screen_mode, page.password,
                       page.ld_index, page.mumu_index, page.scan_interval):
            self.assertEqual(widget.height(), self._height())
        self.assertEqual(page.save_btn.height(), self._height())
        page.deleteLater()

    def test_settings_page_dense(self):
        from ui.views.settings import SettingsPage

        page = SettingsPage()
        page.set_values({"助手设置": {
            "每日截图上限": "100",
            "截图模式": "LD",
            "安装路径": "C:/Xuan",
        }})
        page.show()
        self.app.processEvents()
        for widget in self._collect(page):
            self.assertEqual(widget.height(), self._height(),
                             f"{type(widget).__name__} 高度应统一")
        self.assertEqual(page.save_btn.height(), self._height())
        self.assertEqual(page.reload_btn.height(), self._height())
        page.deleteLater()

    def test_task_params_dense(self):
        from ui.views.task_page import TaskParamsPage
        from ui.widgets.controls import NoWheelComboBox

        schema = {
            "扫描间隔": {"类型": "INT", "当前值": 500},
            "截图模式": {"类型": "COMBOX", "枚举列表": ["LD", "MuMu"],
                         "当前值": 1},
            "自动启动": {"类型": "BOOL", "当前值": True},
        }
        page = TaskParamsPage("cfg-1", "示例任务", schema, {})
        page.show()
        self.app.processEvents()
        combos = page.findChildren(QComboBox)
        self.assertTrue(combos)
        for combo in combos:
            self.assertIsInstance(combo, NoWheelComboBox)
            self.assertEqual(combo.height(), self._height())
        for widget in page.findChildren(QSpinBox):
            self.assertEqual(widget.height(), self._height())
        self.assertEqual(page.save_btn.height(), self._height())
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QFormLayout

        forms = page.findChildren(QFormLayout)
        self.assertTrue(forms)
        for form in forms:
            if form.rowCount():
                self.assertTrue(
                    form.labelAlignment() & Qt.AlignmentFlag.AlignLeft,
                    "任务参数页参数名必须左对齐（用户反馈 2）")
        page.deleteLater()

    def test_schedule_dialog_dense(self):
        from ui.dialogs.schedule import ScheduleStartDialog

        dialog = ScheduleStartDialog(_FakeHttp(), "cfg-1", "示例配置")
        dialog.show()
        self.app.processEvents()
        for widget in (dialog.mode_box, dialog.time_edit):
            self.assertEqual(widget.height(), self._height())
        self.assertEqual(dialog.submit_btn.height(), self._height())
        dialog.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
