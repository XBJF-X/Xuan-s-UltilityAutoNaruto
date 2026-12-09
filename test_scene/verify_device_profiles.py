# -*- coding: utf-8 -*-
"""验证设备档案数据资源（批次 2）：实际串口持久化、损坏容错。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

from backend.runtime import device_profiles as mod  # noqa: E402


class DeviceProfilesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "device_profiles.json"
        self._patcher = mock.patch.object(mod, "_profile_path", lambda: self.path)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def test_remember_and_get(self):
        self.assertTrue(mod.remember_serial("Config_1", "emulator-5561"))
        self.assertEqual(mod.get_profile("Config_1")["serial"], "emulator-5561")
        self.assertEqual(mod.get_profile("Config_2"), {})

    def test_remember_is_idempotent(self):
        self.assertTrue(mod.remember_serial("Config_1", "emulator-5561"))
        self.assertFalse(mod.remember_serial("Config_1", "emulator-5561"),
                         "相同串口不重复写盘")
        self.assertEqual(len(mod.load_profiles()), 1)

    def test_corrupt_file_is_tolerated(self):
        self.path.write_text("not-json", encoding="utf-8")
        self.assertEqual(mod.load_profiles(), {})
        self.assertTrue(mod.remember_serial("Config_1", "emulator-5560"))
        self.assertEqual(mod.get_profile("Config_1")["serial"], "emulator-5560")


if __name__ == "__main__":
    unittest.main(verbosity=2)
