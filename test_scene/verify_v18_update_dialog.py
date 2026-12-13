# -*- coding: utf-8 -*-
"""V18 更新弹窗：manifest 检查 / 暂存 / launcher 重启提示。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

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

    def test_api_routes_registered(self):
        from backend.main import app
        paths = set(app.openapi().get("paths") or {})
        for path in ("/api/update/check", "/api/update/stage",
                     "/api/update/status", "/api/update/apply"):
            self.assertIn(path, paths)


if __name__ == "__main__":
    unittest.main(verbosity=2)
