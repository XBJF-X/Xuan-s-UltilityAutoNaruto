# -*- coding: utf-8 -*-
"""实时画面面板（二级页任务队列上方）回归。"""
import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

try:
    from PySide6.QtGui import QColor, QPixmap
    _HAS_QT = True
except ImportError:      # pragma: no cover
    _HAS_QT = False


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过画面面板回归")
class VideoPanelTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _panel(self):
        from ui.widgets.video_panel import VideoPanel
        return VideoPanel()

    def test_height_is_16_by_9(self):
        from ui.widgets.video_panel import height_for_width

        panel = self._panel()
        try:
            panel.set_width(320)
            self.assertEqual(panel.width(), 320)
            self.assertEqual(panel.height(), height_for_width(320))
            ratio = panel.width() / panel.height()
            self.assertAlmostEqual(ratio, 16 / 9, places=2)
        finally:
            panel.deleteLater()

    def test_frame_and_placeholder(self):
        from PySide6.QtTest import QTest

        panel = self._panel()
        try:
            panel.set_width(272)
            self.assertIsNone(panel._pixmap)
            self.assertEqual(panel._placeholder, "等待画面…")
            panel.set_placeholder("未启动")
            self.assertEqual(panel._placeholder, "未启动")

            pix = QPixmap(160, 90)
            pix.fill(QColor("#336699"))
            panel.set_frame(pix)
            QTest.qWait(30)
            self.assertIsNotNone(panel._pixmap)
            self.assertFalse(panel.grab().isNull(), "有帧时必须能画出内容")

            panel.set_frame(QPixmap())          # 空 pixmap 视为无帧
            self.assertIsNone(panel._pixmap)
            panel.clear_frame()
        finally:
            panel.deleteLater()

    def test_detail_page_has_panel_above_queue(self):
        from ui.views.detail import DetailPage

        page = DetailPage()
        try:
            self.assertIsNotNone(getattr(page, "preview", None))
            layout = page.preview.parentWidget().layout()
            index = layout.indexOf(page.preview)
            self.assertEqual(index, 0, "画面必须在最上面（任务队列上方）")
            # 队列标题应在画面之后
            self.assertGreater(layout.count(), index + 1)
            self.assertAlmostEqual(page.preview.width() / page.preview.height(),
                                   16 / 9, places=1)
        finally:
            page.deleteLater()

    def test_detail_switches_placeholder_by_state(self):
        from ui.widgets.cards import CardData
        from ui.views.detail import DetailPage

        page = DetailPage()
        try:
            page.set_card(CardData("Config_1", "玄不救非", "account", "running"))
            self.assertEqual(page.preview._placeholder, "等待画面…")
            page.set_card(CardData("Config_1", "玄不救非", "account", "idle"))
            self.assertEqual(page.preview._placeholder, "未启动")
            self.assertIsNone(page.preview._pixmap, "未启动时不该留着上一帧")
        finally:
            page.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
