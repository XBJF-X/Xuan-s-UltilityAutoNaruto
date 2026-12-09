# -*- coding: utf-8 -*-
"""v0.19 状态枚举/会话对象回归：设备健康、连点、OCR 租约、预览会话。"""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.legacy.Clicker import Clicker, ClickerState  # noqa: E402
from backend.core.legacy.Device import Device, DeviceHealth  # noqa: E402
from backend.runtime import ocr_runtime as rt  # noqa: E402


class DeviceHealthTest(unittest.TestCase):
    def test_health_is_derived_from_single_ready_check(self):
        device = object.__new__(Device)
        device.init_error = ""
        device.control_manager = type("C", (), {"ready": True})()
        device.screen_manager = type("S", (), {"ready": True})()
        self.assertIs(device.health, DeviceHealth.READY)
        device.screen_manager.ready = False
        self.assertIs(device.health, DeviceHealth.DEGRADED)
        device.init_error = "截图实例初始化异常"
        self.assertIs(device.health, DeviceHealth.LOST)


class ClickerStateTest(unittest.TestCase):
    def test_state_follows_running_and_session(self):
        clicker = object.__new__(Clicker)
        clicker.running = False
        clicker._session = None
        clicker._state_lock = threading.Lock()
        self.assertIs(clicker.state, ClickerState.IDLE)
        clicker.running = True
        self.assertIs(clicker.state, ClickerState.RUNNING)
        clicker.running = False
        clicker._session = type("Session", (), {"running": True})()
        self.assertIs(clicker.state, ClickerState.RUNNING)


class OcrLeaseTest(unittest.TestCase):
    def setUp(self):
        rt.reset_for_tests()

    def tearDown(self):
        rt.reset_for_tests()

    def test_lease_marks_busy_and_always_releases(self):
        self.assertIs(rt.runtime_status(), rt.OcrRuntimeStatus.IDLE)
        with rt.scheduler_lease("Config_1"):
            self.assertIs(rt.runtime_status(), rt.OcrRuntimeStatus.BUSY)
        self.assertIs(rt.runtime_status(), rt.OcrRuntimeStatus.IDLE)

    def test_lease_releases_on_exception(self):
        try:
            with rt.scheduler_lease("Config_1"):
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        self.assertIs(rt.runtime_status(), rt.OcrRuntimeStatus.IDLE)


class PreviewSessionTest(unittest.TestCase):
    def test_session_is_single_source(self):
        from backend.api.preview import PreviewSession, PreviewStream

        stream = PreviewStream()
        session = stream._session("Config_1")
        self.assertIsInstance(session, PreviewSession)
        self.assertIs(stream._session("Config_1"), session)
        session.failures = 5
        self.assertEqual(stream._failures["Config_1"], 5)
        stream._give_up("Config_1", None, "取不到画面")
        self.assertTrue(session.gave_up)
        self.assertEqual(session.failures, 0)
        self.assertNotIn("Config_1", stream._failures)
        self.assertGreater(session.retry_after, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
