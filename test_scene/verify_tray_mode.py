# -*- coding: utf-8 -*-
"""托盘模式（默认最小化到托盘 + 任务计划唤醒托盘启动）回归（offscreen Qt，不依赖真实系统托盘）。

覆盖：
* UI `--tray` 参数；
* 普通启动默认创建托盘：最小化收起到托盘、托盘/菜单恢复、托盘不可用回退任务栏；
* 普通启动关闭按钮仍正常退出；`--tray` 唤醒启动继续隐藏启动并关闭收起；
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

    def test_normal_startup_enables_minimize_to_tray_and_keeps_close_exit(self):
        from types import SimpleNamespace
        from PySide6.QtGui import QCloseEvent
        from ui import main as ui_main

        win = self._window()
        try:
            with mock.patch("PySide6.QtWidgets.QSystemTrayIcon.isSystemTrayAvailable",
                            return_value=True):
                hidden = ui_main._present_startup_window(
                    win, self.app, SimpleNamespace(screenshot=False, tray=False))
            self.app.processEvents()
            self.assertFalse(hidden, "普通启动不应隐藏窗口，只显示界面并创建托盘")
            self.assertTrue(win.isVisible())
            self.assertTrue(win._tray_enabled)
            self.assertTrue(win._minimize_to_tray)
            self.assertFalse(win._tray_close_on_close,
                             "普通启动只拦截最小化，关闭按钮仍按原行为退出")
            self.assertIsNotNone(win._tray_icon)

            # 点击最小化（任务栏最小化按钮/快捷键最终都会进入 WindowMinimized）→ 收起托盘
            win.showMinimized()
            self.app.processEvents()
            self.app.processEvents()
            self.assertTrue(win.isHidden(), "默认最小化应收起到托盘，不再留在任务栏")
            self.assertFalse(win.isVisible())
            self.assertTrue(win._minimized_to_tray)

            # 单击托盘/单实例 raise → 恢复为正常可见窗口
            win.show_from_tray()
            self.app.processEvents()
            self.assertFalse(win.isHidden())
            self.assertTrue(win.isVisible())
            self.assertFalse(win.isMinimized())
            self.assertFalse(win._minimized_to_tray)

            # 托盘菜单「显示主窗口」走同一恢复入口
            win.showMinimized()
            self.app.processEvents()
            self.app.processEvents()
            self.assertTrue(win.isHidden())
            win._tray_menu.actions()[0].trigger()
            self.app.processEvents()
            self.assertTrue(win.isVisible())
            self.assertFalse(win.isMinimized())

            # 普通启动关闭窗口：不收起、不拦截，正常退出（与 --tray 唤醒模式区别）
            ev = QCloseEvent()
            win.closeEvent(ev)
            self.assertTrue(ev.isAccepted(), "普通启动点关闭应正常退出，不悄悄改成关到托盘")
        finally:
            win._allow_close = True
            win.close()
            if win._tray_icon is not None:
                win._tray_icon.hide()

    def test_restore_before_queued_tray_hide_keeps_window_visible(self):
        win = self._window()
        try:
            with mock.patch("PySide6.QtWidgets.QSystemTrayIcon.isSystemTrayAvailable",
                            return_value=True):
                win.setup_tray(start_hidden=False, close_to_tray=False)
            win.show()
            self.app.processEvents()
            win.showMinimized()
            # 隐藏由 next-tick QTimer 执行；在它执行前用户已从托盘恢复
            win.show_from_tray()
            self.app.processEvents()
            self.app.processEvents()
            self.assertFalse(win.isHidden(), "恢复后延迟隐藏任务不得再把窗口藏起来")
            self.assertFalse(win.isMinimized())
            self.assertFalse(win._minimized_to_tray)
        finally:
            win._allow_close = True
            win.close()
            if win._tray_icon is not None:
                win._tray_icon.hide()

    def test_minimize_without_tray_falls_back_to_taskbar(self):
        win = self._window()
        try:
            win.show()
            self.app.processEvents()
            self.assertFalse(win._tray_enabled)
            win.showMinimized()
            self.app.processEvents()
            self.app.processEvents()
            self.assertFalse(win.isHidden(),
                             "托盘不可用/未启用时必须保持任务栏最小化，不能隐藏到找不到")
            self.assertTrue(win.isMinimized())
            win.showNormal()
            self.app.processEvents()
            self.assertTrue(win.isVisible())
        finally:
            win._allow_close = True
            win.close()

    def test_scheduled_tray_startup_still_hidden_and_close_to_tray(self):
        from types import SimpleNamespace
        from PySide6.QtGui import QCloseEvent
        from ui import main as ui_main

        win = self._window()
        old_quit = self.app.quitOnLastWindowClosed()
        try:
            with mock.patch("PySide6.QtWidgets.QSystemTrayIcon.isSystemTrayAvailable",
                            return_value=True):
                hidden = ui_main._present_startup_window(
                    win, self.app, SimpleNamespace(screenshot=False, tray=True))
            self.app.processEvents()
            self.assertTrue(hidden, "预约唤醒启动仍只显示托盘、不弹主窗口")
            self.assertTrue(win.isHidden())
            self.assertTrue(win._tray_enabled)
            self.assertTrue(win._tray_close_on_close)
            self.assertFalse(self.app.quitOnLastWindowClosed(),
                             "隐藏托盘启动不能因最后窗口关闭而自动退出")
            ev = QCloseEvent()
            win.closeEvent(ev)
            self.assertFalse(ev.isAccepted(), "唤醒托盘模式下关闭窗口继续收起到托盘")
            self.assertTrue(win.isHidden())
        finally:
            self.app.setQuitOnLastWindowClosed(old_quit)
            win._allow_close = True
            win.close()
            if win._tray_icon is not None:
                win._tray_icon.hide()

    def test_screenshot_startup_does_not_create_tray(self):
        from types import SimpleNamespace
        from ui import main as ui_main

        win = self._window()
        try:
            with mock.patch.object(win, "setup_tray") as setup_mock:
                hidden = ui_main._present_startup_window(
                    win, self.app, SimpleNamespace(screenshot=True, tray=False))
            self.assertFalse(hidden)
            setup_mock.assert_not_called()
        finally:
            win._allow_close = True
            win.close()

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
