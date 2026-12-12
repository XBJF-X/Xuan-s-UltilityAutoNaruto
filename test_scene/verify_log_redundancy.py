# -*- coding: utf-8 -*-
"""日志冗余回归：生命周期阶段与 UI 配置级状态不得按快照频率重复写。"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _factories import bare_new  # noqa: E402
from backend.core.scheduler.state import SchedulerState  # noqa: E402
from backend.services.scheduler_service import SchedulerService  # noqa: E402


class _Logger:
    def __init__(self):
        self.records = []

    def info(self, msg, *args):
        self.records.append(("INFO", msg % args if args else msg))

    def warning(self, msg, *args):
        self.records.append(("WARNING", msg % args if args else msg))

    def error(self, msg, *args):
        self.records.append(("ERROR", msg % args if args else msg))

    def debug(self, msg, *args):
        self.records.append(("DEBUG", msg % args if args else msg))


class _LogStore:
    def __init__(self):
        self.rows = []

    def append(self, level, text, ts=0.0, config_id=""):
        self.rows.append((level, text, config_id))


class BackendPhaseLogTest(unittest.TestCase):
    def test_same_phase_message_logged_once(self):
        svc = bare_new(SchedulerService)
        svc.state = SchedulerState()
        svc.logger = _Logger()
        svc._push_snapshot = lambda: None
        msg = "等待可操作画面（当前：未知场景）"
        for _ in range(5):
            svc._set_phase("start", "start:game", msg)
        info = [text for level, text in svc.logger.records if level == "INFO"]
        self.assertEqual(info, [msg], "同一阶段文案只能落盘一次")

    def test_changed_phase_message_logged(self):
        svc = bare_new(SchedulerService)
        svc.state = SchedulerState()
        svc.logger = _Logger()
        svc._push_snapshot = lambda: None
        svc._set_phase("start", "start:game", "等待可操作画面（当前：未知场景）")
        svc._set_phase("start", "start:game", "等待可操作画面（当前：主场景）")
        info = [text for level, text in svc.logger.records if level == "INFO"]
        self.assertEqual(len(info), 2, "场景变化时应记录新的阶段文案")


class UiConfigStatusDedupTest(unittest.TestCase):
    def test_same_config_status_not_repeated(self):
        try:
            from PySide6.QtWidgets import QApplication
            from ui.app import MainWindow
        except Exception:
            self.skipTest("未安装 PySide6")

        app = QApplication.instance() or QApplication([])
        win = MainWindow(demo=True)
        try:
            win._all_cards = []
            win.main_logs = _LogStore()
            win.detail.logs = _LogStore()
            win._detail_cid = "Config_1"
            win._last_config_status = {}
            text = "Config_1：等待可操作画面（当前：未知场景）"
            win._status(text)
            win._status(text)
            self.assertEqual(len(win.detail.logs.rows), 1,
                             "同一配置级状态连续重复时只写一次")
            self.assertEqual(win.main_logs.rows, [],
                             "配置级状态不能进主程序日志")
            win._status("Config_1：等待可操作画面（当前：主场景）")
            self.assertEqual(len(win.detail.logs.rows), 2,
                             "状态变化后应允许写新日志")
        finally:
            win.close()
            win.deleteLater()
            app.processEvents()


if __name__ == "__main__":
    unittest.main(verbosity=2)
