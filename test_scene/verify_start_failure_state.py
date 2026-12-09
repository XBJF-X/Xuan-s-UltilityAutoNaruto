# -*- coding: utf-8 -*-
"""回归：启动失败时 running 属性与快照必须同时收敛（2026-12-10 现场）。

现象：火影更新界面不可识别 → 就绪门禁失败；卡片显示“空闲”（running=True
且无当前任务），点暂停后停止中又回到空闲。根因是失败路径只置
``self.running=False``，没有清 ``TaskStateStore`` 的 running 快照。
"""
from __future__ import annotations

import logging
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.scheduler.state import SchedulerState  # noqa: E402
from backend.services.scheduler_service import (  # noqa: E402
    START_CODE_GAME_NOT_READY, SchedulerService, StartOutcome,
)


class _Store:
    def __init__(self):
        self.state = SchedulerState()
        self.marked = []
        self.reset = 0

    def set_lifecycle(self, *a, **k):
        self.state.set_lifecycle(*a, **k)

    def push_snapshot(self):
        pass

    def get_status(self):
        return self.state.get_status()

    def mark_running(self, running, task_count=0, mode="persistent"):
        self.marked.append(bool(running))
        self.state.set_running(bool(running), task_count=task_count, mode=mode)

    def reset_tasks(self):
        self.reset += 1
        self.state.reset_tasks()


def _service(store, outcome):
    svc = object.__new__(SchedulerService)
    svc._life_lock = threading.Lock()
    svc._start_thread = None
    svc._stop_thread = None
    svc.running = True
    svc.logger = logging.getLogger("verify_start_failure_state")
    svc._task_state_store_instance = store
    svc._push_snapshot = lambda: None
    svc.start_with_outcome = lambda: outcome
    svc._mark_start_failed = SchedulerService._mark_start_failed.__get__(svc)
    svc._finish_lifecycle = SchedulerService._finish_lifecycle.__get__(svc)
    svc._run_start = SchedulerService._run_start.__get__(svc)
    svc._set_phase = SchedulerService._set_phase.__get__(svc)
    return svc


class StartFailureStateTest(unittest.TestCase):
    def test_gate_failure_clears_snapshot_running_and_sets_error(self):
        store = _Store()
        svc = _service(store, StartOutcome(
            ok=False, code=START_CODE_GAME_NOT_READY,
            detail="火影未进入可识别画面（更新界面）"))
        svc._set_phase("start", "start:prepare", "正在准备启动…")
        svc._run_start()
        status = store.get_status()
        self.assertFalse(status["running"], "快照 running 必须随 self.running 一起清掉")
        self.assertFalse(status["starting"])
        self.assertIn("更新界面", status["start_error"])
        self.assertIn(False, store.marked)
        self.assertGreaterEqual(store.reset, 1)

    def test_direct_start_failure_also_converges(self):
        store = _Store()
        svc = _service(store, StartOutcome(
            ok=False, code=START_CODE_GAME_NOT_READY, detail="设备未就绪"))
        self.assertFalse(svc.start())
        status = store.get_status()
        self.assertFalse(status["running"])
        self.assertIn("设备未就绪", status["start_error"])


class UiErrorPrecedenceTest(unittest.TestCase):
    def test_start_error_wins_over_running(self):
        try:
            from PySide6.QtWidgets import QApplication  # noqa: F401
        except Exception:
            self.skipTest("未安装 PySide6")
        from ui.app import MainWindow, build_app

        build_app(["test"])
        win = MainWindow(demo=True)
        try:
            card = win._all_cards[0]
            win._apply_snapshot({
                "config_id": card.id, "running": True, "starting": False,
                "stopping": False, "tasks": [],
                "start_error": "火影未进入可识别画面",
            })
            self.assertEqual(card.state, "error",
                             "start_error 必须优先于 running，不能显示成空闲")
        finally:
            win.close()
            win.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
