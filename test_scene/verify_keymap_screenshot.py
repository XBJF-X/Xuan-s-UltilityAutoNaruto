# -*- coding: utf-8 -*-
"""键位配置截图解码回归。

真机事故：`GET /api/device/{id}/screenshot` 返回的是 **JSON** `{"image": "<base64 PNG>"}`，
旧实现用 `get_bytes()` 把 JSON 文本喂给 `QPixmap.loadFromData` → 必然"截图解码失败"
（跟模拟器是否启动无关）。这里钉住 base64 解码路径与失败提示。
"""
import base64
import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

try:
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QColor, QPixmap
    _HAS_QT = True
except ImportError:      # pragma: no cover
    _HAS_QT = False


def _png_base64(width: int = 640, height: int = 360) -> str:
    """生成一张真实的 PNG 并 base64 编码（模拟后端返回）。"""
    pixmap = QPixmap(width, height)
    pixmap.fill(QColor("#123456"))
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    pixmap.save(buffer, "PNG")
    raw = bytes(buffer.data())
    buffer.close()
    return base64.b64encode(raw).decode("ascii")


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过键位截图回归")
class KeymapScreenshotTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _dialog(self):
        from ui.dialogs.keymap import KeymapDialog
        return KeymapDialog("Config_1", [], None)

    def test_decodes_base64_png(self):
        dialog = self._dialog()
        try:
            dialog._on_screenshot({"image": _png_base64()})
            self.assertIsNotNone(dialog._board, "合法 base64 PNG 应该建出画布")
            self.assertTrue(dialog.save_btn.isEnabled())
            self.assertIn("拖动", dialog.hint.text())
            self.assertEqual(len(dialog._board.keys), 10)
        finally:
            dialog.deleteLater()

    def test_decodes_data_url_png(self):
        """真机契约：接口返回 data URL（``data:image/png;base64,...``），不是裸 base64。

        整串 b64decode 会报"base64 非法"——用户第 1 条反馈就卡在这里。
        """
        dialog = self._dialog()
        try:
            dialog._on_screenshot({"image": "data:image/png;base64," + _png_base64()})
            self.assertIsNotNone(dialog._board, "data URL 也要能解码")
            self.assertTrue(dialog.save_btn.isEnabled())
        finally:
            dialog.deleteLater()

    def test_invalid_base64_is_refused(self):
        dialog = self._dialog()
        try:
            dialog._on_screenshot({"image": "!!!not-base64!!!"})
            self.assertIsNone(dialog._board)
            self.assertFalse(dialog.save_btn.isEnabled())
            self.assertIn("解码失败", dialog.hint.text())
        finally:
            dialog.deleteLater()

    def test_missing_image_is_refused(self):
        dialog = self._dialog()
        try:
            dialog._on_screenshot({})
            self.assertIsNone(dialog._board)
            self.assertIn("未返回图像", dialog.hint.text())
        finally:
            dialog.deleteLater()

    def test_refuse_points_to_training_ground(self):
        dialog = self._dialog()
        try:
            dialog._refuse("截图失败")
            self.assertIn("训练场", dialog.hint.text())
            self.assertFalse(dialog.save_btn.isEnabled())
        finally:
            dialog.deleteLater()

    def test_without_backend_cannot_open(self):
        dialog = self._dialog()
        try:
            self.assertFalse(dialog.save_btn.isEnabled())
            self.assertIn("未连接后端", dialog.hint.text())
        finally:
            dialog.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
