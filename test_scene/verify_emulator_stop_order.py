# -*- coding: utf-8 -*-
"""回归：关闭模拟器必须先停止并收尾调度器，再关闭模拟器。"""
from __future__ import annotations

import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class _Mgr:
    def __init__(self, *, stopped=True, error=""):
        self.stopped = stopped
        self.error = error
        self.events: list[str] = []
        self.stop_calls: list[tuple] = []

    @contextmanager
    def config_lock(self, config_id):
        self.events.append(f"lock_enter:{config_id}")
        try:
            yield
        finally:
            self.events.append(f"lock_exit:{config_id}")

    def stop_instance_and_finalize(self, config_id, reason="", timeout=0.0):
        self.events.append(f"stop_scheduler:{config_id}")
        self.stop_calls.append((config_id, reason, timeout))
        return self.stopped, self.error


class _Controller:
    def __init__(self, mgr):
        self.mgr = mgr

    def stop(self):
        self.mgr.events.append("stop_emulator")
        return True, "已关闭模拟器"


class EmulatorStopOrderTest(unittest.TestCase):
    def _run(self, mgr, target=None, cfg=None):
        from backend.api import device as device_api

        result = {}
        target = target or SimpleNamespace(
            conflict="", family="ld", family_label="雷电", index=3,
            actual_serial="127.0.0.2:5561", adb_online=True)
        controller = _Controller(mgr)
        with mock.patch.object(device_api.config_service, "get_config",
                               return_value=cfg or SimpleNamespace()), \
                mock.patch.object(device_api, "_resolved_target",
                                  return_value=target), \
                mock.patch.object(device_api, "_emulator",
                                  return_value=controller), \
                mock.patch.object(device_api, "_invalidate_authority"), \
                mock.patch("backend.services.scheduler_manager.get_scheduler_manager",
                           return_value=mgr):
            try:
                result["response"] = device_api.stop_emulator("Config_1")
            except HTTPException as exc:
                result["error"] = exc
        return result

    def test_scheduler_stops_and_finalizes_before_emulator_close(self):
        mgr = _Mgr()
        result = self._run(mgr)
        self.assertNotIn("error", result)
        self.assertTrue(result["response"]["ok"])
        self.assertTrue(result["response"]["scheduler_stopped"])
        self.assertEqual(mgr.events, [
            "lock_enter:Config_1",
            "stop_scheduler:Config_1",
            "stop_emulator",
            "lock_exit:Config_1",
        ])
        self.assertEqual(mgr.stop_calls[0][0], "Config_1")
        self.assertIn("停止调度器", mgr.stop_calls[0][1])
        self.assertGreater(mgr.stop_calls[0][2], 0.0)

    def test_scheduler_stop_failure_cancels_emulator_close(self):
        mgr = _Mgr(stopped=False, error="停止超时")
        result = self._run(mgr)
        err = result.get("error")
        self.assertIsNotNone(err)
        self.assertEqual(err.status_code, 500)
        self.assertIn("停止调度器失败", err.detail)
        self.assertIn("已取消关闭模拟器", err.detail)
        self.assertEqual(mgr.events, [
            "lock_enter:Config_1",
            "stop_scheduler:Config_1",
            "lock_exit:Config_1",
        ])
        self.assertNotIn("stop_emulator", mgr.events)

    def test_no_scheduler_is_noop_then_closes_emulator(self):
        mgr = _Mgr()
        result = self._run(mgr)
        self.assertEqual(mgr.events,
                         ["lock_enter:Config_1", "stop_scheduler:Config_1",
                          "stop_emulator", "lock_exit:Config_1"])
        self.assertNotIn("error", result)


if __name__ == "__main__":
    unittest.main(verbosity=2)
