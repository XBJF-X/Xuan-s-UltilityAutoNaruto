# -*- coding: utf-8 -*-
"""调度器状态机回归（v0.19 状态一致性重构）。

钉住：
1. 唯一状态源 SchedulerStatus 的合法转移与派生 running；
2. 失败/取消/停止/运行期异常都能收敛到 ERROR/IDLE，running 不会残留 True；
3. 扫描循环死亡时同时清 running 快照、释放 OCR 登记；
4. 兼容旧 set_running/set_lifecycle 不会重新引入双源。
"""
from __future__ import annotations

import logging
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.scheduler.state import SchedulerState, SchedulerStatus  # noqa: E402
from backend.services.scheduler.scan_loop import ScanLoop  # noqa: E402


class StateMachineTest(unittest.TestCase):
    def test_happy_path_transitions(self):
        state = SchedulerState()
        self.assertIs(state.status, SchedulerStatus.IDLE)
        self.assertFalse(state.get_status()["running"])

        state.begin_start("start:prepare", "准备")
        self.assertIs(state.status, SchedulerStatus.STARTING)
        self.assertFalse(state.get_status()["running"], "启动中不算 running")
        self.assertTrue(state.get_status()["starting"])

        state.start_succeeded(39, mode="persistent")
        self.assertIs(state.status, SchedulerStatus.RUNNING)
        self.assertTrue(state.get_status()["running"])
        self.assertEqual(state.get_status()["task_count"], 39)
        self.assertFalse(state.get_status()["starting"])

        state.begin_stop("stop:release", "释放")
        self.assertIs(state.status, SchedulerStatus.STOPPING)
        self.assertFalse(state.get_status()["running"])
        self.assertTrue(state.get_status()["stopping"])

        state.stop_finished()
        self.assertIs(state.status, SchedulerStatus.IDLE)
        self.assertFalse(state.get_status()["running"])
        self.assertFalse(state.get_status()["stopping"])

    def test_failure_paths_are_terminal_error(self):
        for make in (
            lambda s: s.fail_start("门禁超时"),
            lambda s: s.fail_stop("停止超时"),
            lambda s: s.fail_runtime("扫描循环死亡"),
        ):
            state = SchedulerState()
            make(state)
            status = state.get_status()
            self.assertIs(state.status, SchedulerStatus.ERROR)
            self.assertFalse(status["running"], "ERROR 不能残留 running=True")
            self.assertTrue(status["error"], "ERROR 必须带 error")
            self.assertFalse(status["starting"] or status["stopping"])

    def test_start_cancel_is_idle_not_error(self):
        state = SchedulerState()
        state.begin_start()
        state.cancel_start()
        status = state.get_status()
        self.assertIs(state.status, SchedulerStatus.IDLE)
        self.assertEqual(status["start_error"], "")
        self.assertFalse(status["running"])

    def test_lifecycle_is_owned_by_scheduler_lifecycle(self):
        from backend.core.scheduler.lifecycle import SchedulerLifecycle
        state = SchedulerState()
        self.assertIsInstance(state.lifecycle, SchedulerLifecycle)
        for name in ("_status", "_phase", "_start_error", "_stop_error",
                     "_last_kind", "_message", "_error"):
            self.assertFalse(hasattr(state, name),
                             f"SchedulerState 不应再持有生命周期字段 {name}")
        state.begin_start("start:device", "连接设备")
        self.assertIs(state.status, SchedulerStatus.STARTING)
        self.assertEqual(state.get_status(), state.lifecycle.get_status())
        self.assertEqual(state.snapshot().phase, "start:device")

    def test_legacy_set_lifecycle_still_converges(self):
        state = SchedulerState()
        state.set_lifecycle("start", "start:device", "连接设备")
        self.assertTrue(state.get_status()["starting"])
        state.set_lifecycle("", "start:done", "", "")
        self.assertIs(state.status, SchedulerStatus.RUNNING)
        state.set_lifecycle("stop", "stop:release", "释放设备")
        self.assertTrue(state.get_status()["stopping"])
        state.set_lifecycle("", "stop:done", "", "")
        self.assertIs(state.status, SchedulerStatus.IDLE)

    def test_legacy_set_running_does_not_clear_error(self):
        state = SchedulerState()
        state.fail_start("设备未就绪")
        state.set_running(False)
        self.assertIs(state.status, SchedulerStatus.ERROR)
        self.assertEqual(state.get_status()["start_error"], "设备未就绪")

    def test_snapshot_shape_and_status(self):
        state = SchedulerState()
        state.start_succeeded(3)
        snap = state.get_snapshot()
        self.assertEqual(snap["status"], "running")
        for key in ("running", "starting", "stopping", "start_error", "stop_error"):
            self.assertIn(key, snap)

    def test_late_stop_done_does_not_swallow_error(self):
        state = SchedulerState()
        state.begin_stop()
        state.fail_stop("停止超时")
        state.set_lifecycle("", "stop:done", "", "")
        self.assertIs(state.status, SchedulerStatus.ERROR)
        self.assertIn("停止超时", state.get_status()["stop_error"])


class StopSequenceGuardTest(unittest.TestCase):
    def test_stop_sequence_has_no_duplicate_runtime_reset(self):
        import inspect
        from backend.services.scheduler.stop_sequence import StopSequence
        src = inspect.getsource(StopSequence)
        self.assertEqual(src.count("task_queue = service.task_queue.__class__()"), 1)
        self.assertIn("_finish_lifecycle(\"stop\")", src)
        self.assertNotIn("service.device = None\n        service.device = None", src)

    def test_service_stop_delegates(self):
        import inspect
        from backend.services.scheduler_service import SchedulerService
        src = inspect.getsource(SchedulerService.stop)
        self.assertIn("stop_sequence.run", src)


class SourceGuardTest(unittest.TestCase):
    def test_service_has_no_direct_running_writes(self):
        src = (ROOT / "backend" / "services" / "scheduler_service.py").read_text(
            encoding="utf-8")
        direct = re.findall(r"^\s*self\.running\s*=", src, re.MULTILINE)
        self.assertEqual(direct, [], "生产代码不得直接写 self.running（必须走状态机）")


class _LoopDeathService:
    def __init__(self):
        self.state = SchedulerState()
        self.state.start_succeeded(2)
        self.task_queue = type("Q", (), {"heap": [1, 2]})()
        self.logger = logging.getLogger("verify_scheduler_state_machine")
        self.on_status_change = None
        self.ocr_notes = []
        self.pushes = 0
        self._pushed = []

    def _note_ocr_running(self, value):
        self.ocr_notes.append(bool(value))

    def _push_snapshot(self):
        self.pushes += 1
        self._pushed.append(self.state.get_snapshot())


class LoopDeathTest(unittest.TestCase):
    def test_loop_death_clears_running_and_ocr(self):
        svc = _LoopDeathService()
        events = []
        svc.on_status_change = lambda payload: events.append(payload)
        ScanLoop(svc).report_loop_death("扫描循环")
        status = svc.state.get_status()
        self.assertIs(svc.state.status, SchedulerStatus.ERROR)
        self.assertFalse(status["running"])
        self.assertIn(False, svc.ocr_notes, "循环死亡必须释放 OCR 活跃登记")
        self.assertGreaterEqual(svc.pushes, 1)
        self.assertEqual(events[-1]["running"], False)
        self.assertEqual(events[-1]["status"], "error")


if __name__ == "__main__":
    unittest.main(verbosity=2)
