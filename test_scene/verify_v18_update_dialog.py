# -*- coding: utf-8 -*-
"""V18 更新弹窗：manifest 检查 / 暂存 / launcher 重启提示。"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication  # noqa: F401
    HAS_QT = True
except ImportError:  # pragma: no cover
    HAS_QT = False


@unittest.skipUnless(HAS_QT, "未安装 PySide6，跳过 V18 更新弹窗")
class V18UpdateDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_without_backend(self):
        from ui.dialogs.update_v18 import UpdateDialogV18
        dialog = UpdateDialogV18(None, "0.18.2")
        try:
            self.assertIn("未连接后端", dialog.status.text())
            self.assertFalse(dialog.install_btn.isEnabled())
        finally:
            dialog.deleteLater()

    def test_noop_and_app_update(self):
        from ui.dialogs.update_v18 import UpdateDialogV18
        dialog = UpdateDialogV18(None, "0.18.2")
        try:
            dialog._on_check({
                "ok": True,
                "latest": {"version": "18.0.0"},
                "plan": {"noop": True},
            })
            self.assertIn("最新", dialog.status.text())
            self.assertFalse(dialog.install_btn.isEnabled())

            dialog._on_check({
                "ok": True,
                "latest": {"version": "18.0.1"},
                "plan": {"mode": "app", "noop": False,
                         "artifacts": [{"kind": "app"}]},
            })
            self.assertIn("18.0.1", dialog.status.text())
            self.assertTrue(dialog.install_btn.isEnabled())
        finally:
            dialog.deleteLater()

    def test_staged_shows_restart(self):
        from ui.dialogs.update_v18 import UpdateDialogV18
        dialog = UpdateDialogV18(None, "0.18.2")
        try:
            dialog._on_status({"phase": "staged", "message": "已暂存"})
            self.assertEqual(dialog.install_btn.text(), "立即重启并安装")
            self.assertTrue(dialog.install_btn.isEnabled())
        finally:
            dialog.deleteLater()

    def test_main_window_uses_v18_dialog(self):
        """顶栏检查更新必须打开 V18 manifest 弹窗，而不是旧分支弹窗。"""
        from ui.app import MainWindow
        win = MainWindow(demo=True)
        try:
            win._http = mock.Mock()
            win._current_version = "0.18.2"
            with mock.patch("ui.dialogs.update_v18.UpdateDialogV18") as dialog:
                win._open_update_dialog()
            dialog.assert_called_once()
            self.assertEqual(dialog.call_args.args[1], "0.18.2")
        finally:
            win.close()
            win.deleteLater()

    def test_auto_update_setting_triggers_stable_check(self):
        from ui.app import MainWindow
        win = MainWindow(demo=True)
        try:
            win._http = mock.Mock()
            win._maybe_auto_check_update(
                {"助手设置": {"自动更新": "True"}})
            win._http.get.assert_called_once_with(
                "/api/update/check?channel=stable")
        finally:
            win.close()
            win.deleteLater()

    def test_legacy_branch_dialog_removed(self):
        self.assertFalse((PROJECT_ROOT / "ui" / "dialogs" / "update.py").exists())
        app_src = (PROJECT_ROOT / "ui" / "app.py").read_text(encoding="utf-8")
        self.assertNotIn("from ui.dialogs.update import", app_src)
        self.assertIn("from ui.dialogs.update_v18 import UpdateDialogV18", app_src)

    def test_api_routes_registered(self):
        from backend.main import app
        paths = set(app.openapi().get("paths") or {})
        for path in ("/api/update/check", "/api/update/stage",
                     "/api/update/status", "/api/update/apply"):
            self.assertIn(path, paths)


if __name__ == "__main__":
    unittest.main(verbosity=2)
