# -*- coding: utf-8 -*-
"""验证 Device.reconnect() 的 3 次新帧校验与结构化结果（v0.19.1）。

旧实现：循环写 3 次，但第一次截图失败就 return False，实际只校验 1 次；
且默认 screen_cap() 可能复用 frame_hub 旧帧，重启后校验不一定是新帧。
本脚本全部离线，用 Mock 驱动。
"""
from __future__ import annotations
from _factories import bare_new

import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

from backend.core.legacy.Device import Device, ReconnectResult  # noqa: E402


def _logger():
    return SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
        debug=lambda *a, **k: None,
    )


class DeviceReconnectRegressionTest(unittest.TestCase):
    def _device(self, *, screen_ok=True, control_ok=True, caps=None):
        device = bare_new(Device)
        device.logger = _logger()
        device.screen_manager = mock.Mock()
        device.screen_manager.recreate.return_value = screen_ok
        device.control_manager = mock.Mock()
        device.control_manager.reconnect.return_value = control_ok
        device.control_manager.ready = True
        device.screen_cap = mock.Mock(return_value=object())
        if caps is not None:
            device.screen_cap.side_effect = caps
        return device

    def test_three_capture_attempts_and_fresh_frames(self):
        device = self._device(caps=[None, None, object()])
        with mock.patch("backend.core.legacy.Device.time.sleep") as sleep:
            self.assertTrue(device.reconnect())
        self.assertEqual(device.screen_cap.call_count, 3,
                         "前两次失败后必须继续校验，不能第一次就返回")
        for call in device.screen_cap.call_args_list:
            self.assertIs(call.kwargs.get("allow_reuse"), False,
                          "重连校验必须用新帧，不能复用旧帧")
        self.assertEqual(sleep.call_count, 2, "失败之间应有短退避")
        self.assertIsInstance(device.last_reconnect_result, ReconnectResult)
        self.assertTrue(device.last_reconnect_result.ok)
        self.assertEqual(device.last_reconnect_result.capture_attempts, 3)

    def test_all_capture_attempts_fail(self):
        device = self._device(caps=[None, None, None])
        with mock.patch("backend.core.legacy.Device.time.sleep"):
            self.assertFalse(device.reconnect())
        self.assertEqual(device.screen_cap.call_count, 3)
        self.assertFalse(device.last_reconnect_result.ok)
        self.assertEqual(device.last_reconnect_result.capture_attempts, 3)
        self.assertIn("截图校验", device.last_reconnect_result.error)

    def test_control_dead_does_not_verify_capture(self):
        device = self._device(control_ok=False)
        self.assertFalse(device.reconnect())
        device.screen_cap.assert_not_called()
        self.assertFalse(device.last_reconnect_result.control_reconnected)

    def test_screen_recreate_dead_does_not_verify_capture(self):
        device = self._device(screen_ok=False)
        self.assertFalse(device.reconnect())
        device.screen_cap.assert_not_called()
        self.assertFalse(device.last_reconnect_result.screen_recreated)


if __name__ == "__main__":
    unittest.main(verbosity=2)
