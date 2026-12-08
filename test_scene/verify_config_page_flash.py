# -*- coding: utf-8 -*-
"""回归：点击 ⚙ 配置设置时不能短暂弹出额外顶层小窗口（用户 2026-12-09 反馈 6）。"""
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
    from PySide6.QtWidgets import QApplication

    _HAS_QT = True
except Exception:  # pragma: no cover
    _HAS_QT = False


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class ConfigPageFlashTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_config_page_does_not_become_top_level_window(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        self.addCleanup(window.deleteLater)
        window.resize(1280, 820)
        window.show()
        self.app.processEvents()
        card = window._all_cards[0]
        window.open_detail(card.id)
        self.app.processEvents()
        window._config_detail[card.id] = {
            "username": card.name,
            "setting_dics": {
                "用户名": card.name, "串口": "emulator-5554",
                "截图模式": 4, "雷电实例索引": 0, "二级密码": "123456",
                "扫描间隔": 500,
            },
        }
        from PySide6.QtCore import QObject, Signal

        class _FakeHttp(QObject):
            json_ready = Signal(str, object)
            failed = Signal(str, str)

        window._http = _FakeHttp()
        before = {id(w) for w in QApplication.topLevelWidgets() if w.isVisible()}
        window._open_config_page(card.id)
        self.app.processEvents()
        after = {id(w) for w in QApplication.topLevelWidgets() if w.isVisible()}
        self.assertEqual(after - before, set(), "不能出现额外的可见顶层窗口")
        page = window.detail._config_page
        self.assertIsNotNone(page)
        self.assertFalse(page.isWindow(), "配置页不能是独立顶层窗口")
        self.assertIsNotNone(page.parent(), "配置页必须有父控件")


if __name__ == "__main__":
    unittest.main(verbosity=2)
