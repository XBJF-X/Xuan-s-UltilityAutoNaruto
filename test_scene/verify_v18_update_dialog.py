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

    def test_small_vertical_layout_and_buttons(self):
        """小窗口：当前版本 → 检查更新 → 结果 → 更新/取消。"""
        from ui.dialogs.update_v18 import UpdateDialogV18
        from ui.resources.theme import px
        dialog = UpdateDialogV18(None, "0.18.4")
        try:
            self.assertIn("当前版本", dialog.version_label.text())
            self.assertIn("0.18.4", dialog.version_label.text())
            self.assertEqual(dialog.check_btn.text(), "检查更新")
            self.assertEqual(dialog.cancel_btn.text(), "取消")
            self.assertLessEqual(dialog.width(), px(420),
                                 "检查更新窗口应明显小于旧 640px 逻辑宽度")
            self.assertLessEqual(dialog.height(), px(320))
            self.assertTrue(dialog.install_btn.isHidden(),
                            "尚未发现更新时不显示更新按钮")
            self.assertTrue(dialog.progress.isHidden())
            # 更新按钮文案按需求为「更新」；下载失败后才变成「重试更新」
            dialog._on_check({
                "ok": True,
                "latest": {"version": "0.18.5"},
                "plan": {"mode": "app", "noop": False,
                         "artifacts": [{"kind": "app"}]},
            })
            self.assertEqual(dialog.install_btn.text(), "更新")
            self.assertFalse(dialog.install_btn.isHidden())
            self.assertIn("最新版本", dialog.status.text())
            self.assertIn("0.18.5", dialog.status.text())
        finally:
            dialog.deleteLater()

    def test_initial_auto_check_result_is_shown_without_extra_click(self):
        """自动更新设置已拿到 check 回执时，弹窗直接显示最新版本。"""
        from ui.dialogs.update_v18 import UpdateDialogV18
        http = mock.Mock()
        dialog = UpdateDialogV18(
            http, "0.18.4",
            initial_check={
                "ok": True,
                "latest": {"version": "0.18.5"},
                "plan": {"mode": "app", "noop": False,
                         "artifacts": [{"kind": "app"}]},
            })
        try:
            self.app.processEvents()
            self.assertIn("最新版本", dialog.status.text())
            self.assertIn("0.18.5", dialog.status.text())
            self.assertFalse(dialog.install_btn.isHidden())
            self.assertEqual(dialog.install_btn.text(), "更新")
        finally:
            dialog.deleteLater()

    def test_check_network_error_gives_github_guidance(self):
        from ui.dialogs.update_v18 import NETWORK_GUIDANCE, UpdateDialogV18
        raw = ("manifest 源不可用: https://github.com/.../latest.json: "
               "HTTPSConnectionPool(host='github.com', port=443): "
               "Read timed out. (read timeout=15.0)")
        dialog = UpdateDialogV18(None, "0.18.4")
        try:
            dialog._on_check({"ok": False, "message": raw})
            text = dialog.status.text()
            self.assertIn("检查更新失败", text)
            self.assertIn("无法连接 GitHub", text)
            self.assertIn("请检查网络", text)
            self.assertIn("科学上网", text)
            self.assertIn("GitHub", NETWORK_GUIDANCE)
            self.assertTrue(dialog.install_btn.isHidden(),
                            "检查失败时不应显示更新按钮")
            self.assertEqual(dialog.status.toolTip(), raw)
        finally:
            dialog.deleteLater()

    def test_check_non_network_error_is_shown_verbatim(self):
        from ui.dialogs.update_v18 import UpdateDialogV18
        dialog = UpdateDialogV18(None, "0.18.4")
        try:
            dialog._on_check({"ok": False, "message": "签名校验失败"})
            self.assertIn("签名校验失败", dialog.status.text())
            self.assertNotIn("无法连接 GitHub", dialog.status.text())
            self.assertNotIn("科学上网", dialog.status.text())
        finally:
            dialog.deleteLater()

    def test_download_network_error_gives_guidance_and_retry(self):
        from ui.dialogs.update_v18 import UpdateDialogV18
        dialog = UpdateDialogV18(None, "0.18.4")
        try:
            dialog._on_check({
                "ok": True,
                "latest": {"version": "0.18.5"},
                "plan": {"mode": "app", "noop": False,
                         "artifacts": [{"kind": "app"}]},
            })
            raw = ("暂存失败：manifest 源不可用: "
                   "HTTPSConnectionPool(host='release-assets.githubusercontent.com', "
                   "port=443): Read timed out. (read timeout=15.0)")
            dialog._on_status({"phase": "error", "error": raw, "message": "暂存失败"})
            text = dialog.status.text()
            self.assertIn("下载更新失败", text)
            self.assertIn("无法连接 GitHub", text)
            self.assertIn("请检查网络", text)
            self.assertIn("科学上网", text)
            self.assertFalse(dialog.install_btn.isHidden(),
                             "下载失败后应保留重试入口")
            self.assertTrue(dialog.install_btn.isEnabled())
            self.assertEqual(dialog.install_btn.text(), "重试更新")
        finally:
            dialog.deleteLater()

    def test_installer_download_progress_drives_bar_and_staged_restart(self):
        from ui.dialogs.update_v18 import UpdateDialogV18

        http = mock.Mock()
        dialog = UpdateDialogV18(http, "0.18.4")
        try:
            self.assertEqual(dialog._timer.interval(), 250)
            dialog._on_check({
                "ok": True,
                "latest": {"version": "18.0.5"},
                "plan": {"mode": "installer", "noop": False,
                         "artifacts": [], "installer": {"size": 142_274_408}},
            })
            dialog._on_install()
            http.post.assert_called_once_with(
                "/api/update/stage", {"channel": "stable"}, timeout=30.0)
            self.assertFalse(dialog.progress.isHidden())
            self.assertEqual(dialog.progress.value(), 0)
            self.assertEqual((dialog.progress.minimum(),
                              dialog.progress.maximum()), (0, 100))
            self.assertEqual(dialog.status.text(), "正在准备下载更新…")
            self.assertTrue(dialog._timer.isActive())
            self.assertFalse(dialog.install_btn.isEnabled())

            dialog._on_status({
                "phase": "downloading-installer", "percent": 37,
                "downloaded": 52_641_730, "total": 142_274_408,
                "message": "正在下载完整安装包… 52.6 / 142.3 MB",
            })
            self.assertFalse(dialog.progress.isHidden())
            self.assertEqual(dialog.progress.value(), 37)
            self.assertEqual((dialog.progress.minimum(),
                              dialog.progress.maximum()), (0, 100))
            self.assertEqual(dialog.progress.format(), "%p%")
            self.assertTrue(dialog.progress.isTextVisible())
            self.assertEqual(dialog.status.text(),
                             "正在下载完整安装包… 52.6 / 142.3 MB")
            self.assertTrue(dialog._timer.isActive())

            dialog._on_status({
                "phase": "downloading-installer", "percent": 98,
                "downloaded": 142_274_408, "total": 142_274_408,
                "message": "完整安装包下载完成，正在校验安装包完整性…",
            })
            self.assertEqual(dialog.progress.value(), 98)
            self.assertIn("正在校验安装包完整性", dialog.status.text())

            dialog._on_status({
                "phase": "staged-installer", "percent": 100,
                "downloaded": 142_274_408, "total": 142_274_408,
                "message": "安装包已暂存，等待 launcher 应用",
            })
            self.assertEqual(dialog.progress.value(), 100)
            self.assertEqual((dialog.progress.minimum(),
                              dialog.progress.maximum()), (0, 100))
            self.assertFalse(dialog._timer.isActive())
            self.assertFalse(dialog.install_btn.isHidden())
            self.assertTrue(dialog.install_btn.isEnabled())
            self.assertEqual(dialog.install_btn.text(), "立即重启并安装")
        finally:
            dialog._timer.stop()
            dialog.deleteLater()

    def test_unknown_total_uses_busy_bar_and_error_resets_progress(self):
        from ui.dialogs.update_v18 import UpdateDialogV18

        http = mock.Mock()
        dialog = UpdateDialogV18(http, "0.18.4")
        try:
            dialog._on_check({
                "ok": True,
                "latest": {"version": "18.0.5"},
                "plan": {"mode": "installer", "noop": False,
                         "artifacts": [], "installer": {}},
            })
            dialog._on_install()
            dialog._on_status({
                "phase": "downloading-installer", "percent": 0,
                "downloaded": 5_000_000, "total": 0,
                "message": "正在下载完整安装包… 已下载 5.0 MB",
            })
            self.assertFalse(dialog.progress.isHidden())
            self.assertEqual((dialog.progress.minimum(),
                              dialog.progress.maximum()), (0, 0))
            self.assertFalse(dialog.progress.isTextVisible(),
                             "大小未知时不能显示假的 0%")
            self.assertIn("已下载 5.0 MB", dialog.status.text())

            dialog._on_status({
                "phase": "downloading-installer", "percent": 4,
                "downloaded": 5_699_000, "total": 142_274_408,
                "message": "正在下载完整安装包… 5.7 / 142.3 MB",
            })
            self.assertEqual((dialog.progress.minimum(),
                              dialog.progress.maximum()), (0, 100))
            self.assertEqual(dialog.progress.value(), 4)
            self.assertTrue(dialog.progress.isTextVisible())
            self.assertEqual(dialog.progress.format(), "%p%")

            dialog._on_status({
                "phase": "downloading-installer", "percent": 50,
                "downloaded": 71_137_204, "total": 142_274_408,
                "message": "正在下载完整安装包… 71.1 / 142.3 MB",
            })
            self.assertEqual(dialog.progress.value(), 50)

            dialog._on_status({
                "phase": "error", "error": "Read timed out",
                "message": "暂存失败",
            })
            self.assertTrue(dialog.progress.isHidden())
            self.assertEqual((dialog.progress.minimum(),
                              dialog.progress.maximum()), (0, 100))
            self.assertEqual(dialog.progress.value(), 0)
            self.assertTrue(dialog.progress.isTextVisible())
            self.assertIn("下载更新失败", dialog.status.text())
            self.assertIn("无法连接 GitHub", dialog.status.text())
            self.assertFalse(dialog.install_btn.isHidden())
            self.assertTrue(dialog.install_btn.isEnabled())
            self.assertEqual(dialog.install_btn.text(), "重试更新")
            self.assertFalse(dialog._timer.isActive())
        finally:
            dialog._timer.stop()
            dialog.deleteLater()

    def test_app_download_and_extracting_progress_updates_bar(self):
        from ui.dialogs.update_v18 import UpdateDialogV18

        http = mock.Mock()
        dialog = UpdateDialogV18(http, "0.18.4")
        try:
            dialog._on_check({
                "ok": True,
                "latest": {"version": "18.0.5"},
                "plan": {"mode": "app", "noop": False,
                         "artifacts": [{"kind": "app"}, {"kind": "deps"}]},
            })
            dialog._on_install()
            dialog._on_status({
                "phase": "checking", "message": "正在检查更新…",
            })
            self.assertFalse(dialog.progress.isHidden())
            self.assertEqual((dialog.progress.minimum(),
                              dialog.progress.maximum()), (0, 0))
            dialog._on_status({
                "phase": "downloading", "percent": 73,
                "downloaded": 100_000_000, "total": 120_000_000,
                "message": "正在下载程序（1/2）… 100.0 / 120.0 MB",
            })
            self.assertEqual(dialog.progress.value(), 73)
            self.assertEqual((dialog.progress.minimum(),
                              dialog.progress.maximum()), (0, 100))
            dialog._on_status({
                "phase": "extracting", "percent": 77,
                "downloaded": 100_000_000, "total": 120_000_000,
                "message": "正在解压更新程序（1/2）…",
            })
            self.assertEqual(dialog.progress.value(), 77)
            self.assertIn("正在解压更新程序", dialog.status.text())
            dialog._on_status({
                "phase": "staged", "percent": 100,
                "downloaded": 120_000_000, "total": 120_000_000,
                "message": "更新已暂存，等待 launcher 应用",
            })
            self.assertEqual(dialog.progress.value(), 100)
            self.assertEqual(dialog.install_btn.text(), "立即重启并安装")
            self.assertFalse(dialog._timer.isActive())
        finally:
            dialog._timer.stop()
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
