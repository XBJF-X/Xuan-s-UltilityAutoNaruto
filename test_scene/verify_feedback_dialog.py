# -*- coding: utf-8 -*-
"""回归：反馈打包对话框（统一待办 U1）。

二级页「反馈」按钮以前只会打开日志目录；现在走后端已有的三步接口：
`feedback/options` → `feedback/package` → `feedback/package-status`。

这里锁住行为：
* 打开即拉选项，日期/截图任务填充，`System.log` 默认不勾；
* 没选保存目录 / 日期 → 不发起打包，状态栏说清原因；
* 打包请求体字段与后端契约一致（config_id/date/task_names/save_path/include_system_log）；
* 勾 System.log → 请求里为 True，且给出隐私提示；
* 轮询进度 → 完成后显示 zip 路径、停止轮询、可以打开目录；
* 后端报错 → 恢复按钮、停止轮询。
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QApplication

    _HAS_QT = True
except Exception:                                   # pragma: no cover
    _HAS_QT = False

OPTIONS = {
    "ok": True,
    "username": "玄不救非",
    "dates": [
        {"date": "2026-12-07", "label": "2026-12-07（今天）",
         "tasks": ["任务集会所", "忍界指引"]},
        {"date": "2026-12-06", "label": "2026-12-06", "tasks": []},
    ],
    "screenshots": {},
    "log_dir": "D:/Xuan/log/玄不救非",
    "date_dirs": {"2026-12-07": "D:/Xuan/log/玄不救非/2026-12-07"},
}


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class FeedbackDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    class _FakeHttp(QObject):
        json_ready = Signal(str, object)
        failed = Signal(str, str)

        def __init__(self):
            super().__init__()
            self.calls = []

        def get(self, path, timeout=None):
            self.calls.append(("GET", path))

        def post(self, path, payload=None, timeout=None):
            self.calls.append(("POST", path, payload))

    def _dialog(self):
        from ui.dialogs.feedback import FeedbackDialog

        http = self._FakeHttp()
        dialog = FeedbackDialog(http, "Config_1", "玄不救非")
        self.addCleanup(dialog.deleteLater)
        return dialog, http

    def _opened(self):
        dialog, http = self._dialog()
        dialog._on_json("/api/utils/feedback/options?config_id=Config_1", OPTIONS)
        return dialog, http

    # ---- 选项 ----
    def test_loads_options_on_open(self):
        dialog, http = self._dialog()
        self.assertTrue(any("feedback/options" in path for _method, path in http.calls),
                        http.calls)
        self.assertIn("玄不救非", dialog.title.text())

    def test_options_fill_dates_and_tasks(self):
        dialog, _ = self._opened()
        self.assertEqual(dialog.date_box.count(), 2)
        self.assertEqual(dialog.selected_date(), "2026-12-07")
        self.assertEqual(dialog.selected_tasks(), ["任务集会所", "忍界指引"],
                         "默认全选该日期下的截图任务")

    def test_options_without_tasks_falls_back_to_screenshots(self):
        dialog, _ = self._dialog()
        dialog._on_json("/api/utils/feedback/options?config_id=Config_1", {
            **OPTIONS,
            "dates": [{"date": "2026-12-07", "label": "2026-12-07"}],
            "screenshots": {"2026-12-07": ["任务A"]},
        })
        self.assertEqual(dialog.selected_tasks(), ["任务A"],
                         "旧后端/字段缺失时也必须显示当天截图任务")

    def test_switching_date_updates_tasks(self):
        dialog, _ = self._opened()
        dialog.date_box.setCurrentIndex(1)
        self.assertEqual(dialog.selected_date(), "2026-12-06")
        self.assertEqual(dialog.selected_tasks(), [], "没有截图的日期返回空列表")

    def test_system_log_defaults_off(self):
        dialog, _ = self._opened()
        self.assertFalse(dialog.system_log.isChecked(),
                         "v0.18 约定：System.log 默认不打包")

    def test_system_log_tip_and_payload(self):
        dialog, _ = self._opened()
        dialog.save_path.setText("D:\\tmp")
        dialog.system_log.setChecked(True)
        self.assertIn("进程", dialog.status.text(), "勾选后要给出隐私提示")
        self.assertTrue(dialog.payload()["include_system_log"])

    # ---- 打包请求 ----
    def test_start_requires_save_path(self):
        dialog, http = self._opened()
        before = len(http.calls)
        dialog._on_start()
        self.assertEqual(len(http.calls), before, "没选保存目录不能打包")
        self.assertIn("保存", dialog.status.text())

    def test_start_posts_contract_payload(self):
        dialog, http = self._opened()
        dialog.save_path.setText("D:\\tmp")
        dialog._on_start()
        posts = [c for c in http.calls if c[0] == "POST"]
        self.assertEqual(len(posts), 1, http.calls)
        _method, path, payload = posts[0]
        self.assertTrue(path.endswith("/feedback/package"))
        self.assertEqual(payload["config_id"], "Config_1")
        self.assertEqual(payload["date"], "2026-12-07")
        self.assertEqual(payload["task_names"], ["任务集会所", "忍界指引"])
        self.assertEqual(payload["save_path"], "D:\\tmp")
        self.assertFalse(payload["include_system_log"])

    def test_second_start_blocked_while_running(self):
        dialog, http = self._opened()
        dialog.save_path.setText("D:\\tmp")
        dialog._on_start()
        dialog._on_start()                     # 连点：按钮已禁用
        self.assertEqual(len([c for c in http.calls if c[0] == "POST"]), 1)

    # ---- 日志打包模式（卡片右键）----
    def test_log_mode_title_and_browse(self):
        from unittest.mock import patch

        from ui.dialogs.feedback import FeedbackDialog

        http = self._FakeHttp()
        dialog = FeedbackDialog(http, "Config_1", "玄不救非", mode="log")
        self.addCleanup(dialog.deleteLater)
        self.assertIn("日志打包", dialog.title.text())
        dialog._on_json("/api/utils/feedback/options?config_id=Config_1", OPTIONS)
        self.assertTrue(dialog.browse_logs_btn.isEnabled())
        opened = []
        with patch("ui.dialogs.feedback.QDesktopServices.openUrl",
                   side_effect=lambda url: opened.append(url.toLocalFile())):
            dialog._browse_logs()
        self.assertEqual(opened, ["D:/Xuan/log/玄不救非/2026-12-07"])

    def test_log_mode_without_dates_uses_config_dir(self):
        from unittest.mock import patch

        from ui.dialogs.feedback import FeedbackDialog

        http = self._FakeHttp()
        dialog = FeedbackDialog(http, "Config_1", "玄不救非", mode="log")
        self.addCleanup(dialog.deleteLater)
        dialog._on_json("/api/utils/feedback/options?config_id=Config_1", {
            "ok": True, "username": "玄不救非", "dates": [],
            "screenshots": {}, "log_dir": "D:/Xuan/log/玄不救非", "date_dirs": {},
        })
        opened = []
        with patch("ui.dialogs.feedback.QDesktopServices.openUrl",
                   side_effect=lambda url: opened.append(url.toLocalFile())):
            dialog._browse_logs()
        self.assertEqual(opened, ["D:/Xuan/log/玄不救非"])

    # ---- 进度 / 结果 ----
    def test_status_progress_updates(self):
        dialog, _ = self._opened()
        dialog._apply_status({"running": True, "percent": 42, "current": "打包截图"})
        self.assertEqual(dialog.progress.value(), 42)
        self.assertIn("42", dialog.status.text())

    def test_completion_shows_output_and_stops_polling(self):
        dialog, _ = self._opened()
        dialog.save_path.setText("D:\\tmp")
        dialog._on_start()
        dialog._apply_status({"running": False, "percent": 100,
                              "output": "D:\\tmp\\XuanFeedBook_玄不救非_20261207.zip"})
        self.assertIn("XuanFeedBook", dialog.status.text())
        self.assertTrue(dialog.open_dir_btn.isVisibleTo(dialog))
        self.assertFalse(dialog._running, "完成后必须停止轮询")
        self.assertTrue(dialog.start_btn.isEnabled(), "完成后可以再打一次")

    def test_error_recovers_button(self):
        dialog, _ = self._opened()
        dialog.save_path.setText("D:\\tmp")
        dialog._on_start()
        dialog._apply_status({"running": False, "error": "磁盘空间不足"})
        self.assertIn("磁盘空间不足", dialog.status.text())
        self.assertFalse(dialog._running)
        self.assertTrue(dialog.start_btn.isEnabled())

    def test_failed_request_recovers_button(self):
        dialog, _ = self._opened()
        dialog._on_failed("/api/utils/feedback/package", "连接超时")
        self.assertIn("连接超时", dialog.status.text())
        self.assertTrue(dialog.start_btn.isEnabled())


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class FeedbackEntryTest(unittest.TestCase):
    """二级页「反馈」按钮接到对话框（没有后端时退回打开目录）。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_entry_opens_dialog(self):
        from unittest.mock import patch

        from PySide6.QtCore import QObject, Signal

        from ui.app import MainWindow

        class _FakeHttp(QObject):
            json_ready = Signal(str, object)
            failed = Signal(str, str)

            def __init__(self):
                super().__init__()
                self.calls = []

            def get(self, path, timeout=None):
                self.calls.append(path)

        created = []

        class _FakeDialog:
            def __init__(self, *args, **kwargs):
                self.args = args
                self.exec_called = False
                created.append(self)

            def exec(self):
                self.exec_called = True

        window = MainWindow(demo=True)
        try:
            window._http = _FakeHttp()
            cid = window._all_cards[0].id
            window._detail_cid = cid
            with patch("ui.dialogs.feedback.FeedbackDialog", _FakeDialog):
                window._open_feedback_dialog(cid)
            self.assertEqual(len(created), 1, "应该弹出反馈对话框")
            self.assertEqual(created[0].args[1], cid, "对话框应拿到当前配置 id")
            self.assertTrue(created[0].exec_called)
        finally:
            window.deleteLater()

    def test_entry_without_backend_falls_back_to_log_dir(self):
        from unittest.mock import patch

        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            window._http = None
            called = []
            with patch.object(MainWindow, "_open_log_dir", lambda *a, **k: called.append(a)):
                window._open_feedback_dialog("Config_1")
            self.assertTrue(called, "没后端时退回打开日志目录")
        finally:
            window.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
