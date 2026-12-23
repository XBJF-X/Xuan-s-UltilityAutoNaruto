# -*- coding: utf-8 -*-
"""回归：ADB 串口列表稳定等待 + UI 手动输入/格式校验。

现场：雷电多开两个实例，adb server 冷启动后第一轮 `adb devices` 只返回前两个，
其余实例 0.5~3s 后才从 offline 变 device；旧实现只查一次，导致串口列表少设备。
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from PySide6.QtWidgets import QApplication  # noqa: F401
    _HAS_QT = True
except ImportError:      # pragma: no cover
    _HAS_QT = False


class StableSerialWaitTest(unittest.TestCase):
    def test_waits_until_all_devices_are_online(self):
        from backend.api.device import _wait_adb_serials

        seq = iter([
            [("emulator-5554", "device"), ("emulator-5560", "offline")],
            [("emulator-5554", "device"), ("emulator-5560", "offline")],
            [("emulator-5554", "device"), ("emulator-5560", "device")],
            [("emulator-5554", "device"), ("emulator-5560", "device")],
            [("emulator-5554", "device"), ("emulator-5560", "device")],
            [("emulator-5554", "device"), ("emulator-5560", "device")],
            [("emulator-5554", "device"), ("emulator-5560", "device")],
            [("emulator-5554", "device"), ("emulator-5560", "device")],
            [("emulator-5554", "device"), ("emulator-5560", "device")],
        ])
        got = _wait_adb_serials(lambda: next(seq), 1.0, 0.01,
                                settle_seconds=0.05)
        self.assertEqual(got, ["emulator-5554", "emulator-5560"])

    def test_empty_list_waits_until_timeout(self):
        from backend.api.device import _wait_adb_serials

        start = time.monotonic()
        got = _wait_adb_serials(lambda: [], 0.12, 0.02)
        self.assertEqual(got, [])
        self.assertGreaterEqual(time.monotonic() - start, 0.1)

    def test_transient_exception_does_not_abort_wait(self):
        from backend.api.device import _wait_adb_serials

        state = {"calls": 0}

        def fetch():
            state["calls"] += 1
            if state["calls"] == 1:
                raise RuntimeError("adb server cold start")
            return [("emulator-5560", "device")]

        got = _wait_adb_serials(fetch, 1.0, 0.01, settle_seconds=0.05)
        self.assertEqual(got, ["emulator-5560"])
        self.assertGreaterEqual(state["calls"], 2)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 UI 串口输入回归")
class ConfigSerialManualInputTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _page(self, **overrides):
        from ui.views.config_page import ConfigSettingsPage
        fields = {"串口": "emulator-5560", "截图模式": 4, "模拟器类型": 3}
        fields.update(overrides)
        payload = {
            "id": "Config_1",
            "username": "测试",
            "config_type": "持久",
            "tasks": {},
            "setting_dics": fields,
        }
        return ConfigSettingsPage("Config_1", payload, None)

    def test_fullwidth_colon_is_auto_normalized(self):
        page = self._page()
        try:
            page.serial.setEditText("127.0.0.1：16384")
            self.assertEqual(page.serial.currentText(), "127.0.0.1:16384")
            self.assertEqual(page.serial_error.text(), "")
        finally:
            page.deleteLater()

    def test_invalid_prefix_shows_inline_error(self):
        page = self._page()
        try:
            page.serial.setEditText("192.168.1.5:5555")
            page._validate_serial_inline()
            self.assertTrue(page.serial_error.text())
            self.assertIn("emulator-", page.serial_error.text())
            self.assertIn("127.0.0.1", page.serial_error.text())
            self.assertTrue(page.serial_error.isVisibleTo(page))
        finally:
            page.deleteLater()

    def test_manual_serial_is_saved_as_dirty_change(self):
        page = self._page()
        try:
            page.serial.setEditText("127.0.0.1:16384")
            self.assertEqual(dict(page.changes())["串口"], "127.0.0.1:16384")
            self.assertEqual(page.validate([("串口", "emulator-abc")]),
                             "emulator 串口格式不正确：应为 emulator-数字（如 emulator-5560）")
            self.assertEqual(page.validate([("串口", "127.0.0.1:16384")]), "")
        finally:
            page.deleteLater()

    def test_ld_serial_hidden_and_legacy_value_ignored(self):
        page = self._page(模拟器类型=1)
        try:
            self.assertFalse(page.serial.isEnabled(), "雷电由实例监听端口解析，不手填串口")
            self.assertFalse(page.serial_row.isVisibleTo(page))
            self.assertFalse(page.serial_pick.isVisibleTo(page))
            page.serial.setEditText("127.0.0.1:5557")
            self.assertNotIn("串口", dict(page.changes()))
        finally:
            page.deleteLater()

    def test_mumu_serial_hidden_and_legacy_value_ignored(self):
        page = self._page(模拟器类型=2, 截图模式=3, 串口="")
        try:
            self.assertFalse(page.serial.isEnabled(),
                             "MuMu 仅按实例索引对应的实际监听端口解析")
            self.assertFalse(page.serial_row.isVisibleTo(page))
            self.assertFalse(page.serial_pick.isVisibleTo(page))
            page.serial.setEditText("emulator-5599")
            self.assertNotIn("串口", dict(page.changes()))
        finally:
            page.deleteLater()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过串口弹窗回归")
class SerialDialogManualInputTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _dialog(self):
        from ui.dialogs.serial_list import SerialListDialog
        return SerialListDialog("Config_1", [], None)

    def test_manual_input_is_selected_when_list_empty(self):
        dialog = self._dialog()
        try:
            self.assertEqual(dialog.manual.placeholderText(),
                             "接受emulator-xxxx 或 127.0.0.1:xxxxx格式")
            dialog.manual.setText("127.0.0.1：16384")
            self.assertEqual(dialog.selected(), "127.0.0.1:16384")
            self.assertTrue(dialog.ok_btn.isEnabled())
        finally:
            dialog.deleteLater()

    def test_invalid_manual_input_blocks_confirm(self):
        dialog = self._dialog()
        chosen = []
        dialog.chosen.connect(chosen.append)
        try:
            dialog.manual.setText("192.168.1.5:5555")
            dialog._confirm()
            self.assertEqual(chosen, [])
            self.assertTrue(dialog.manual_error.text())
        finally:
            dialog.deleteLater()

    def test_loading_state_before_serial_list_response(self):
        dialog = self._dialog()
        try:
            dialog.set_loading("正在获取串口列表…")
            self.assertEqual(dialog.list.count(), 1)
            self.assertIn("获取", dialog.list.item(0).text())
            self.assertFalse(dialog.ok_btn.isEnabled())
            self.assertEqual(dialog.selected(), "",
                             "获取中不能把占位项当串口")
        finally:
            dialog.deleteLater()

    def test_serial_list_response_refreshes_dialog(self):
        dialog = self._dialog()
        try:
            dialog.set_loading()
            dialog._on_json("/api/device/Config_1/serial-list",
                            {"serials": ["emulator-5554", "emulator-5560"]})
            self.assertEqual(dialog.list.count(), 2)
            self.assertEqual(dialog.list.item(1).text(), "emulator-5560")
            self.assertIn("2 个串口", dialog.status.text())
            self.assertTrue(dialog.ok_btn.isEnabled())
        finally:
            dialog.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
