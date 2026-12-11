# -*- coding: utf-8 -*-
"""模拟器运行时状态 API 回归（LD sysboot / 基类回退）。"""
from __future__ import annotations
from _factories import bare_new

import logging
import os
import sys
import unittest
from types import SimpleNamespace

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

from backend.core.legacy.Screen.emulator_state import EmulatorRuntimeState  # noqa: E402
from backend.core.legacy.Screen.LD import LD  # noqa: E402


class _Config:
    def __init__(self, values=None):
        self._d = dict(values or {})

    def get_config(self, key, default=None):
        return self._d.get(key, default)


class EmulatorStateTest(unittest.TestCase):
    def test_ready_property(self):
        state = EmulatorRuntimeState(
            supported=True, present=True, booted=True, window_ready=True)
        self.assertTrue(state.ready)
        self.assertFalse(EmulatorRuntimeState(
            supported=True, present=True, booted=False, window_ready=True).ready)

    def test_ld_uses_sysboot_and_pid(self):
        ld = bare_new(LD)
        ld.config = _Config({"雷电实例索引": 3})
        ld.logger = logging.getLogger("verify.emulator_state")
        ld._get_emu_list = lambda: [
            SimpleNamespace(index=3, playerpid=1234, sysboot=1, topWnd=99),
        ]
        state = ld.emulator_state()
        self.assertTrue(state.supported)
        self.assertTrue(state.present)
        self.assertTrue(state.booted)
        self.assertTrue(state.window_ready)

        ld._get_emu_list = lambda: [
            SimpleNamespace(index=3, playerpid=0, sysboot=0, topWnd=0),
        ]
        state = ld.emulator_state()
        self.assertFalse(state.present)
        self.assertFalse(state.booted)

        # 雷电停止后可能保留 0xFFFFFFFF 的无效 PID，不能被当成“仍在运行”
        ld._get_emu_list = lambda: [
            SimpleNamespace(index=3, playerpid=0xFFFFFFFF, sysboot=0, topWnd=0),
        ]
        state = ld.emulator_state()
        self.assertFalse(state.present, "无效 PID 必须报告 present=False")

        ld._get_emu_list = lambda: []
        state = ld.emulator_state()
        self.assertFalse(state.present, "实例不在列表时必须报告 present=False")


if __name__ == "__main__":
    unittest.main(verbosity=2)
