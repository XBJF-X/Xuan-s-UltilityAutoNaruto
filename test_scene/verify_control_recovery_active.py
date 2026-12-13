# -*- coding: utf-8 -*-
"""回归：CONTROL_LOST 不能只被动等 10 分钟预算；必须主动重建控制。

现场（2026-12-12 20:07）：MiniTouch 点击收到 WinError 10054 后进入恢复，
但旧恢复流程只轮询健康总线，没有任何调用 recover_control 的入口，
一直等到 20:17 的 10 分钟预算耗尽才停调度器。
"""
from __future__ import annotations

import logging
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.control_health import control_health  # noqa: E402
from backend.services.scheduler.recovery import RecoveryController  # noqa: E402


class _Logger(logging.Logger):
    def __init__(self):
        super().__init__("test-recovery-active")
        self.records = []

    def handle(self, record):
        self.records.append(record.getMessage())


class _Manager:
    def __init__(self):
        self.ready = False
        self.recover_calls = 0

    def get_current_control(self):
        return types.SimpleNamespace(serial="emulator-5560")

    def recover_control(self):
        self.recover_calls += 1
        self.ready = True
        control_health.report_ok("rebuild-handshake", serial="emulator-5560")
        return True


class _Service:
    def __init__(self):
        self.logger = _Logger()
        self.stopped = []
        self.running = True
        self.recovery_in_progress = False
        self.device = types.SimpleNamespace(
            serial="emulator-5560", control_manager=_Manager())

    def _notify_user(self, *args):
        pass

    def _push_snapshot(self):
        pass

    def request_stop(self, reason=""):
        self.stopped.append(reason)


class ActiveControlRecoveryTest(unittest.TestCase):
    def setUp(self):
        control_health.reset()
        self.addCleanup(control_health.reset)

    def test_recover_control_calls_recover_control_actively(self):
        service = _Service()
        controller = RecoveryController(service)
        control_health.report_fail("连接已断开（10053/10054）", "click",
                                   serial="emulator-5560")
        event = types.SimpleNamespace(
            level=__import__(
                "backend.services.watchdog_service", fromlist=["FreezeLevel"]
            ).FreezeLevel.CONTROL_LOST,
            task_name="要塞争夺战", scene_name="决斗场-结算", detail="10054")
        self.assertTrue(controller._recover_control(event))
        self.assertEqual(service.device.control_manager.recover_calls, 1)
        self.assertEqual(service.stopped, [])
        self.assertTrue(any("主动重建输入通道" in r for r in service.logger.records))


if __name__ == "__main__":
    unittest.main(verbosity=2)
