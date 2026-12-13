# -*- coding: utf-8 -*-
"""日志生产端单写回归：启动门禁阶段合并、Main.log 隔离、历史日志单源。"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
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

    def _add(self, level, msg, *args):
        try:
            text = msg % args if args else msg
        except Exception:
            text = str(msg)
        self.records.append((level, text))

    def info(self, m, *a, **k):
        self._add("INFO", m, *a)

    def warning(self, m, *a, **k):
        self._add("WARNING", m, *a)

    def error(self, m, *a, **k):
        self._add("ERROR", m, *a)

    def debug(self, m, *a, **k):
        self._add("DEBUG", m, *a)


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


class StartupGateLogTest(unittest.TestCase):
    def test_first_unknown_scene_logs_one_phase_without_duplicate(self):
        from backend.services.scheduler import game_ready_gate as gate_mod
        from backend.services.scheduler.game_ready_gate import (
            GameReadyGate, GameReadyHooks,
        )

        old_interval = gate_mod.GAME_READY_INTERVAL
        old_confirm = gate_mod.GAME_READY_CONFIRM
        gate_mod.GAME_READY_INTERVAL = 0.0
        gate_mod.GAME_READY_CONFIRM = 2
        phases = []
        logger = _Logger()
        reads = {"n": 0}

        def read_scene_name():
            reads["n"] += 1
            return "未知场景"

        def set_phase(message):
            phases.append(message)

        gate = GameReadyGate(GameReadyHooks(
            read_scene_name=read_scene_name,
            is_foreground=lambda: True,
            control_ready=lambda: True,
            recover_control=lambda: None,
            click_login_start=lambda: True,
            app_start=lambda: None,
            set_phase=set_phase,
            should_cancel=lambda: reads["n"] >= 3,
            sleep=lambda seconds: None,
            clock=lambda: 0.0,
        ), logger=logger)
        try:
            gate.ensure_ready()
        finally:
            gate_mod.GAME_READY_INTERVAL = old_interval
            gate_mod.GAME_READY_CONFIRM = old_confirm
        self.assertEqual(phases[0], "等待可操作画面（当前：未知场景）",
                         "首启第一个阶段就是实际场景，不再先写泛化等待文案")
        direct = [t for _, t in logger.records
                  if "等待火影进入可识别画面（当前" in t]
        self.assertEqual(direct, [], "门禁不再额外写一条相同语义的等待日志")


class MainLogIsolationTest(unittest.TestCase):
    def test_config_records_are_rejected_by_main_filter(self):
        from backend.log_setup import _DropConfigFromMainFilter

        f = _DropConfigFromMainFilter()

        def rec(name, **extra):
            r = logging.LogRecord(name, logging.INFO, __file__, 1, "x", (), None)
            for k, v in extra.items():
                setattr(r, k, v)
            return r

        self.assertFalse(f.filter(rec("SchedulerService_Config_1")),
                         "配置 logger 不得进入 Main.log")
        self.assertFalse(f.filter(rec("SchedulerService_Config_1.商城奖励")),
                         "配置子 logger 不得进入 Main.log")
        self.assertFalse(f.filter(rec("任意", config_id="Config_2")),
                         "显式 config_id 记录不得进入 Main.log")
        self.assertTrue(f.filter(rec("SchedulerManager")),
                        "主程序日志必须允许进入 Main.log")


class LogHistorySingleSourceTest(unittest.TestCase):
    def test_config_history_does_not_merge_main_log(self):
        from unittest import mock
        from backend.services import log_service

        line = ("2026-12-12 16:07:16 [INFO] SchedulerService_Config_1 | "
                "等待可操作画面（当前：未知场景）")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            date_root = root / "2026-12-12"
            date_dir = date_root / "VerifyUser"
            date_dir.mkdir(parents=True)
            (date_dir / "Xuan.log").write_text(line + "\n", encoding="utf-8")
            (date_root / "Main.log").write_text(line + "\n", encoding="utf-8")
            with mock.patch.object(log_service, "get_real_path",
                                   return_value=str(root)), \
                    mock.patch.object(log_service, "get_config_username",
                                      return_value="VerifyUser"):
                result = log_service.read_log_history("Config_1", limit=100)
        entries = result["entries"]
        self.assertEqual(len(entries), 1,
                         "已有 Xuan.log 时不得再从 Main.log 补一条相同日志")
        self.assertEqual(entries[0]["message"],
                         "等待可操作画面（当前：未知场景）")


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
