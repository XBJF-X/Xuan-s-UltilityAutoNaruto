# -*- coding: utf-8 -*-
"""串口填写校验回归：空 / 格式错误 / 格式正确但设备不存在要能区分。"""
from __future__ import annotations

import logging
import os
import sys
import unittest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

from backend.core.legacy.Control.adb_bootstrap import (  # noqa: E402
    describe_serial_problem,
    ensure_adb_device,
    validate_serial_format,
)


class SerialFormatTest(unittest.TestCase):
    def test_empty_is_not_format_error(self):
        ok, hint = validate_serial_format("")
        self.assertFalse(ok)
        self.assertIn("未填写串口", hint)

    def test_invalid_forms(self):
        for serial in ("emulator-abc", "127.0.0.1", "串口:5555",
                       "127.0.0.1:port", "  "):
            ok, hint = validate_serial_format(serial)
            self.assertFalse(ok, serial)
            self.assertTrue(hint, serial)

    def test_valid_forms(self):
        for serial in ("emulator-5560", "127.0.0.1:5555",
                       "192.168.1.2:7555", "R58M123ABC"):
            ok, hint = validate_serial_format(serial)
            self.assertTrue(ok, (serial, hint))


class SerialProblemTest(unittest.TestCase):
    def test_format_valid_but_device_missing(self):
        problem = describe_serial_problem("emulator-5560", {})
        self.assertIn("设备不存在", problem)
        self.assertNotIn("格式不正确", problem)

    def test_offline_device_is_distinguished(self):
        problem = describe_serial_problem(
            "emulator-5560", {"emulator-5560": "offline"})
        self.assertIn("offline", problem)
        self.assertIn("状态", problem)

    def test_online_device_has_no_problem(self):
        self.assertEqual(describe_serial_problem(
            "emulator-5560", {"emulator-5560": "device"}), "")

    def test_invalid_format_wins(self):
        problem = describe_serial_problem("emulator-abc", {})
        self.assertIn("格式不正确", problem)

    def test_ensure_adb_device_rejects_invalid_without_waiting(self):
        logger = logging.getLogger("verify.serial")
        logger.handlers.clear()
        logger.addHandler(logging.NullHandler())
        logger.propagate = False
        self.assertFalse(ensure_adb_device("emulator-abc", logger, timeout=5.0))
        self.assertFalse(ensure_adb_device("", logger, timeout=5.0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
