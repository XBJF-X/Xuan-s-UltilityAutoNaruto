# -*- coding: utf-8 -*-
"""MiniTouch 断开快照回归：首次 WARNING 采集一次 adb/minitouch 现场，不抛异常。"""
import os
import sys
import unittest
from unittest import mock

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from backend.core.legacy.Control.disconnect_evidence import (  # noqa: E402
    capture_disconnect_evidence,
)
from backend.core.legacy.Control.MiniTouch import MiniTouch  # noqa: E402


class _Logger:
    def __init__(self):
        self.texts = []

    def info(self, msg, *args):
        try:
            self.texts.append(msg % args if args else msg)
        except Exception:
            self.texts.append(str(msg))

    def warning(self, msg, *args):
        self.info(msg, *args)

    def debug(self, msg, *args):
        self.info(msg, *args)


class DisconnectEvidenceTest(unittest.TestCase):
    def test_capture_collects_all_fields(self):
        log = _Logger()
        evidence = capture_disconnect_evidence(
            "emulator-5556", "batch", RuntimeError("10054"),
            log,
            states_fn=lambda: {"127.0.0.1:5557": "device"},
            adb_pids_fn=lambda: [4321],
            minitouch_pids_fn=lambda serial: [777])
        self.assertEqual(evidence["serial"], "emulator-5556")
        self.assertEqual(evidence["action"], "batch")
        self.assertEqual(evidence["adb_devices"], {"127.0.0.1:5557": "device"})
        self.assertEqual(evidence["adb_server_pids"], [4321])
        self.assertEqual(evidence["minitouch_pids"], [777])
        self.assertEqual(evidence["errors"], [])
        self.assertTrue(any("MiniTouch 断开快照" in t for t in log.texts))

    def test_capture_never_raises_when_probes_fail(self):
        log = _Logger()

        def boom(*_args, **_kwargs):
            raise OSError("adb gone")

        evidence = capture_disconnect_evidence(
            "emulator-5556", "click", OSError(10054, "remote"),
            log, states_fn=boom, adb_pids_fn=boom, minitouch_pids_fn=boom)
        self.assertEqual(evidence["adb_devices"], {})
        self.assertEqual(evidence["adb_server_pids"], [])
        self.assertEqual(evidence["minitouch_pids"], [])
        self.assertEqual(len(evidence["errors"]), 3)

    def test_empty_serial_is_safe(self):
        evidence = capture_disconnect_evidence(
            "", "swipe", "", _Logger(),
            states_fn=lambda: {}, adb_pids_fn=lambda: [],
            minitouch_pids_fn=lambda serial: [])
        self.assertEqual(evidence["serial"], "")
        self.assertEqual(evidence["errors"], [])


class MiniTouchEvidenceTriggerTest(unittest.TestCase):
    def test_first_disconnect_captures_once_per_episode(self):
        mt = MiniTouch.__new__(MiniTouch)
        mt.logger = _Logger()
        mt.serial = "emulator-5556"
        mt._reconnect_streak = 0
        mt._capture_evidence_enabled = True
        mt.adb = object()  # 真实实例才有；实际调用被替换
        with mock.patch(
                "backend.core.legacy.Control.disconnect_evidence."
                "capture_disconnect_evidence") as capture:
            mt._log_disconnect("click", OSError(10054, "remote"))
            self.assertEqual(capture.call_count, 1)
            mt._reconnect_streak = 1
            mt._log_disconnect("click", OSError(10054, "remote"))
            self.assertEqual(capture.call_count, 1,
                             "连续重连失败期间不应重复抓快照")
            mt._reconnect_streak = 2
            mt._log_disconnect("batch", OSError(10054, "remote"))
            self.assertEqual(capture.call_count, 1)

    def test_bare_new_without_flag_skips_evidence(self):
        mt = MiniTouch.__new__(MiniTouch)
        mt.logger = _Logger()
        mt.serial = "emulator-5560"
        mt._reconnect_streak = 0
        with mock.patch(
                "backend.core.legacy.Control.disconnect_evidence."
                "capture_disconnect_evidence") as capture:
            mt._log_disconnect("click", OSError(10054, "remote"))
            capture.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
