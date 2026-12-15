# -*- coding: utf-8 -*-
"""托盘模式（任务计划唤醒最小化到托盘）回归（offscreen Qt，不依赖真实系统托盘）。

覆盖：
* UI `--tray` 参数；
* setup_tray 隐藏主窗口/托盘菜单/不可用回退；
* 关闭窗口收起到托盘、托盘退出/运行结束真正退出；
* 唤醒模式跳过自动更新检查/启动引导；
* 单实例 raise 恢复被托盘隐藏的窗口。
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtGui import QCloseEvent
    from PySide6.QtWidgets import QSystemTrayIcon

    _HAS_QT = True
except Exception:                                       # pragma: no cover
    _HAS_QT = False


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过托盘测试")
class TrayModeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _window(self):
        from ui.app import MainWindow

        win = MainWindow(demo=True)
        self.addCleanup(win.deleteLater)
        return win

    def test_parse_tray_flag(self):
        from ui import main as ui_main

        self.assertTrue(ui_main._parse(["--tray"]).tray)
        self.assertFalse(ui_main._parse([]).tray)
        both = ui_main._parse(["--tray", "--demo"])
        self.assertTrue(both.tray)
        self.assertTrue(both.demo)

    def test_setup_tray_hides_window_and_menu(self):
        win = self._window()
        try:
            with mock.patch("PySide6.QtWidgets.QSystemTrayIcon.isSystemTrayAvailable",
                            return_value=True):
                ok = win.setup_tray(start_hidden=True)
            self.assertTrue(ok)
            self.assertTrue(win.isHidden(), "唤醒启动应只显示托盘，不弹主窗口")
            self.assertIsNotNone(win._tray_icon)
            actions = [a.text() for a in win._tray_menu.actions()]
            self.assertEqual(actions, ["显示主窗口", "退出"])
            self.assertTrue(win._tray_enabled)
            win.show_from_tray()
            self.app.processEvents()
            self.assertFalse(win.isHidden(), "show_from_tray 应恢复主窗口")
            win._allow_close = True
            win.close()
        finally:
            if win._tray_icon is not None:
                win._tray_icon.hide()

    def test_setup_tray_falls_back_when_unavailable(self):
        win = self._window()
        try:
            win.show()
            self.app.processEvents()
            with mock.patch("PySide6.QtWidgets.QSystemTrayIcon.isSystemTrayAvailable",
                            return_value=False):
                self.assertFalse(win.setup_tray(start_hidden=True))
            self.assertFalse(win._tray_enabled)
            self.assertFalse(win.isHidden(), "托盘不可用时应保持主窗口可见，不能隐藏")
        finally:
            win._allow_close = True
            win.close()

    def test_close_hides_to_tray_and_allow_close_really_exits(self):
        win = self._window()
        fake_tray = mock.Mock()
        win._tray_enabled = True
        win._tray_icon = fake_tray
        try:
            win.show()
            self.app.processEvents()
            ev = QCloseEvent()
            win.closeEvent(ev)
            self.assertFalse(ev.isAccepted(), "托盘模式下关闭窗口不应真的关闭")
            self.assertTrue(win.isHidden(), "应最小化到托盘")
            fake_tray.hide.assert_not_called()

            ev2 = QCloseEvent()
            win._allow_close = True
            win.closeEvent(ev2)
            self.assertTrue(ev2.isAccepted())
            fake_tray.hide.assert_called_once()
        finally:
            win._allow_close = True
            win.close()

    def test_quit_after_run_finished_sets_allow_close(self):
        from PySide6.QtWidgets import QApplication

        win = self._window()
        win._tray_enabled = True
        win._tray_icon = mock.Mock()
        try:
            win.show()
            self.app.processEvents()
            with mock.patch.object(QApplication, "quit") as quit_mock:
                win._quit_after_run_finished()
            self.assertTrue(win._allow_close)
            quit_mock.assert_called_once()
            self.assertTrue(win.isHidden())
        finally:
            win._allow_close = True
            win.close()

    def test_tray_mode_skips_auto_update_and_startup_notice(self):
        win = self._window()
        try:
            win._tray_enabled = True
            win._http = mock.Mock()
            win._maybe_auto_check_update({"助手设置": {"自动更新": "True"}})
            win._http.get.assert_not_called()
            self.assertTrue(win._auto_update_checked)
            win._maybe_show_startup_notice({"助手设置": {"启动提示": "True"}})
            self.assertTrue(win._startup_shown)
        finally:
            win._allow_close = True
            win.close()

    def test_wire_raise_calls_show_from_tray(self):
        from ui import main as ui_main

        class _FakeConn:
            def waitForReadyRead(self, _ms):
                return True

            def readAll(self):
                return b"raise"

            def disconnectFromServer(self):
                pass

        class _FakeServer(QObject):
            newConnection = Signal()

            def __init__(self):
                super().__init__()
                self.conn = _FakeConn()
                self.conns = 1

            def hasPendingConnections(self):
                return self.conns > 0

            def nextPendingConnection(self):
                self.conns -= 1
                return self.conn

        server = _FakeServer()
        window = mock.Mock()
        ui_main._wire_raise(server, window)
        server.newConnection.emit()
        window.show_from_tray.assert_called_once()

    def test_tray_icon_module_imported(self):
        # 防止只靠 mock 跑通、真实代码走入旧接口
        self.assertTrue(hasattr(QSystemTrayIcon, "isSystemTrayAvailable"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
