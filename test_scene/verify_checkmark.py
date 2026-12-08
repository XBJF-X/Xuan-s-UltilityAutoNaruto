# -*- coding: utf-8 -*-
"""回归：方形 + 初音色对勾（用户 2026-12-09 反馈 7）。"""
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
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QCheckBox

    _HAS_QT = True
except Exception:  # pragma: no cover
    _HAS_QT = False


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class CheckMarkTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_default_size_and_text(self):
        from ui.resources.theme import px
        from ui.widgets.checkbox import CheckMark

        box = CheckMark()
        self.assertEqual(box.sizeHint().height(), px(18))
        self.assertTrue(box.isCheckable())
        self.assertFalse(box.text())
        self.app.processEvents()

    def test_checked_draws_miku_check(self):
        from ui.resources.theme import COLORS
        from ui.widgets.checkbox import CheckMark

        box = CheckMark()
        box.setChecked(True)
        box.resize(box.sizeHint())
        box.show()
        self.app.processEvents()
        image = box.grab().toImage()
        target = QColor(COLORS["miku"])
        found = 0
        for y in range(image.height()):
            for x in range(image.width()):
                c = QColor(image.pixel(x, y))
                if (abs(c.red() - target.red()) < 40
                        and abs(c.green() - target.green()) < 40
                        and abs(c.blue() - target.blue()) < 40):
                    found += 1
        self.assertGreater(found, 0, "选中时必须画出初音色对勾")

    def test_settings_bool_uses_checkmark_without_redundant_text(self):
        from ui.views.settings import SettingsPage
        from ui.widgets.checkbox import CheckMark

        page = SettingsPage()
        try:
            page.set_values({"助手设置": {}})
            for row in page._rows:
                if row.kind == "bool":
                    self.assertIsInstance(row.widget, CheckMark)
                    self.assertEqual(row.widget.text(), "",
                                     f"{row.key} 不应再附带开启/关闭文字")
        finally:
            page.deleteLater()

    def test_pages_have_no_qcheckbox(self):
        from ui.dialogs.feedback import FeedbackDialog
        from ui.dialogs.schedule import ScheduleStartDialog
        from ui.dialogs.startup_notice import StartupNoticeDialog

        from PySide6.QtCore import QObject, Signal

        class _Http(QObject):
            json_ready = Signal(str, object)
            failed = Signal(str, str)

            def get(self, *args, **kwargs):
                return None

        widgets = [FeedbackDialog(_Http(), "Config_1"), ScheduleStartDialog(None, "Config_1"),
                   StartupNoticeDialog()]
        try:
            for widget in widgets:
                self.assertFalse(widget.findChildren(QCheckBox),
                                 f"{type(widget).__name__} 仍有 QCheckBox")
        finally:
            for widget in widgets:
                widget.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
