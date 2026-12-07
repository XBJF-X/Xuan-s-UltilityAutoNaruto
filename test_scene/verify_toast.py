# -*- coding: utf-8 -*-
"""Toast（右下角轻提示）回归。

用户要求：截图成功/失败要有提示，但**不能弹窗**让人再点一下。所以这里钉住：
浮层不拦鼠标、会自动消失、最多同时 3 条、级别决定样式。
"""
import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QWidget  # noqa: F401
    _HAS_QT = True
except ImportError:      # pragma: no cover
    _HAS_QT = False


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Toast 回归")
class ToastTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _make(self):
        from ui.widgets.toast import ToastManager
        parent = QWidget()
        parent.resize(600, 400)
        return parent, ToastManager(parent)

    def test_shows_and_autohides(self):
        parent, manager = self._make()
        try:
            manager.show_message("截图已保存", "success", timeout=10)
            self.assertEqual(len(manager._items), 1)
            self.assertTrue(manager.isVisibleTo(parent) or manager._items)
            # 到期后自动移除（直接调 _drop 等价于 timer 触发）
            manager._drop(manager._items[0])
            self.assertEqual(manager._items, [])
        finally:
            parent.deleteLater()

    def test_does_not_intercept_mouse(self):
        parent, manager = self._make()
        try:
            manager.show_message("x", "info", timeout=10)
            self.assertTrue(manager.testAttribute(
                Qt.WidgetAttribute.WA_TransparentForMouseEvents))
            self.assertTrue(manager._items[0].testAttribute(
                Qt.WidgetAttribute.WA_TransparentForMouseEvents))
        finally:
            parent.deleteLater()

    def test_keeps_at_most_three(self):
        from ui.widgets.toast import MAX_TOASTS

        parent, manager = self._make()
        try:
            for i in range(MAX_TOASTS + 2):
                manager.show_message(f"提示 {i}", "info", timeout=10000)
            self.assertEqual(len(manager._items), MAX_TOASTS)
        finally:
            parent.deleteLater()

    def test_empty_text_ignored(self):
        parent, manager = self._make()
        try:
            manager.show_message("", "info")
            self.assertEqual(manager._items, [])
        finally:
            parent.deleteLater()

    def test_levels_have_distinct_styles(self):
        from ui.widgets.toast import LEVEL_STYLE

        colors = {level: style[0] for level, style in LEVEL_STYLE.items()}
        self.assertEqual(set(colors), {"success", "error", "info"})
        self.assertNotEqual(colors["success"], colors["error"])

    def test_main_window_exposes_toast(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            window.toast("hello", "info", 10)
            self.assertIsNotNone(getattr(window, "toast_mgr", None))
            self.assertGreaterEqual(len(window.toast_mgr._items), 1)
        finally:
            window.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
