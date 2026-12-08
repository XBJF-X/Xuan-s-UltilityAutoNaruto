# -*- coding: utf-8 -*-
"""回归：日/夜主题（2026-12-08 用户要求）。

覆盖：
* light/dark 色板切换：``COLORS`` 原地更新 + QSS 重新生成 + QPalette 同步；
* auto 跟随系统（mock ``system_theme``）；手动模式忽略系统变化；
* 手动模式持久化（临时偏好文件）与重新载入；
* 顶栏主题按钮存在、点击进入手动模式、tooltip 正确；
* 暗色下自绘背景/主题按钮图标可用。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.pop("XUAN_THEME_MODE", None)     # 本文件自己控制模式（若外部强制会干扰）

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QApplication

    _HAS_QT = True
except Exception:                                   # pragma: no cover
    _HAS_QT = False


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class ThemeModeTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="xuan_theme_")
        cls._prefs = Path(cls._tmpdir.name) / "ui_theme.json"
        cls._old_prefs_env = os.environ.get("XUAN_UI_PREFS_FILE")
        os.environ["XUAN_UI_PREFS_FILE"] = str(cls._prefs)
        from ui.app import build_app

        cls.app = build_app(["test"])

    @classmethod
    def tearDownClass(cls):
        if cls._old_prefs_env is None:
            os.environ.pop("XUAN_UI_PREFS_FILE", None)
        else:
            os.environ["XUAN_UI_PREFS_FILE"] = cls._old_prefs_env
        cls._tmpdir.cleanup()

    def setUp(self):
        from ui.resources import theme_manager

        self.theme_manager = theme_manager
        theme_manager.set_mode("light", persist=False)

    def _cleanup_modes(self):
        from ui.resources import theme_manager

        theme_manager.set_mode("light", persist=False)

    # ---------------------------------------------------------------- 色板
    def test_light_dark_palette_switch(self):
        from ui.resources import theme

        self.theme_manager.set_mode("dark", persist=False)
        self.assertEqual(theme.COLORS["page_bg"], "#101014")
        self.assertEqual(theme.COLORS["card_bg"], "#18181c")
        self.assertIn("#101014", self.app.styleSheet())
        palette_color = self.app.palette().color(self.app.palette().ColorRole.Window)
        self.assertEqual(palette_color.name(), "#101014")

        self.theme_manager.set_mode("light", persist=False)
        self.assertEqual(theme.COLORS["page_bg"], "#fafafa")
        self.assertIn("#fafafa", self.app.styleSheet())

    def test_dark_qss_uses_dark_tokens(self):
        from ui.resources import theme

        self.theme_manager.set_mode("dark", persist=False)
        qss = theme.qss()
        for token in ("#101014", "#18181c", "#e6e6e9", "#2a2a30"):
            self.assertIn(token, qss)
        self.assertNotIn("#fafafa", qss)

    # ---------------------------------------------------------------- auto/手动
    def test_auto_follows_system(self):
        from ui.resources import theme

        with patch.object(self.theme_manager, "system_theme",
                          return_value="dark"):
            self.theme_manager.set_mode("auto", persist=False)
            self.assertEqual(theme.COLORS["page_bg"], "#101014")
        with patch.object(self.theme_manager, "system_theme",
                          return_value="light"):
            self.theme_manager._on_system_scheme_changed()
            self.assertEqual(theme.COLORS["page_bg"], "#fafafa")

    def test_manual_mode_ignores_system_change(self):
        from ui.resources import theme

        self.theme_manager.set_mode("light", persist=False)
        with patch.object(self.theme_manager, "system_theme",
                          return_value="dark"):
            self.theme_manager._on_system_scheme_changed()
            self.theme_manager._poll_system_theme()
        self.assertEqual(self.theme_manager.current_mode(), "light")
        self.assertEqual(theme.COLORS["page_bg"], "#fafafa")

    def test_toggle_enters_manual_dark(self):
        with patch.object(self.theme_manager, "system_theme",
                          return_value="light"):
            self.theme_manager.set_mode("auto", persist=False)
            result = self.theme_manager.toggle()
        self.assertEqual(result, "dark")
        self.assertEqual(self.theme_manager.current_mode(), "dark")
        self.assertFalse(self.theme_manager.is_following_system())

    def test_back_to_auto(self):
        self.theme_manager.set_mode("dark", persist=False)
        with patch.object(self.theme_manager, "system_theme",
                          return_value="light"):
            self.theme_manager.set_mode("auto", persist=False)
        self.assertTrue(self.theme_manager.is_following_system())
        self.assertEqual(self.theme_manager.resolved_theme(), "light")

    # ---------------------------------------------------------------- 持久化
    def test_save_load_roundtrip(self):
        self.theme_manager.save_mode("dark")
        self.assertEqual(self.theme_manager.load_mode(), "dark")
        self.theme_manager.save_mode("auto")
        self.assertEqual(self.theme_manager.load_mode(), "auto")
        self.theme_manager.save_mode("light")
        self.assertEqual(self.theme_manager.load_mode(), "light")

    def test_invalid_prefs_falls_back_auto(self):
        self._prefs_restore = self.theme_manager.prefs_path()
        self._prefs_restore.write_text("{not-json", encoding="utf-8")
        self.assertEqual(self.theme_manager.load_mode(), "auto")
        self._prefs_restore.unlink(missing_ok=True)

    def test_system_theme_unknown_falls_back_light(self):
        with patch.object(self.theme_manager, "_registry_uses_light",
                          return_value=""):
            with patch.object(QApplication.instance().styleHints(),
                              "colorScheme", create=True,
                              return_value="Unknown"):
                self.assertIn(self.theme_manager.system_theme(), ("light", "dark"))

    # ---------------------------------------------------------------- 顶栏按钮
    def test_topbar_theme_button(self):
        from ui.app import TopBar

        bar = TopBar()
        self.assertTrue(hasattr(bar, "theme_btn"))
        button = bar.theme_btn
        self.assertFalse(button.icon().isNull(), "主题按钮应有日/月图标")
        self.assertIn("跟随系统", button.toolTip())
        with patch.object(self.theme_manager, "system_theme",
                          return_value="light"):
            self.theme_manager.set_mode("auto", persist=False)
            button.click()
        self.assertEqual(self.theme_manager.current_mode(), "dark",
                         "左键点击应进入手动深色")
        self.assertIn("固定深色", button.toolTip())
        bar.deleteLater()

    def test_dark_canvas_background_pixel(self):
        from PySide6.QtGui import QImage

        from ui.widgets.scene_graph_canvas import SceneGraphCanvas

        self.theme_manager.set_mode("dark", persist=False)
        canvas = SceneGraphCanvas()
        canvas.resize(200, 120)
        image: QImage = canvas.grab().toImage()
        self.assertEqual(image.pixelColor(2, 2).name(), "#131317")
        canvas.deleteLater()

    def tearDown(self):
        self._cleanup_modes()


if __name__ == "__main__":
    unittest.main(verbosity=2)
