# -*- coding: utf-8 -*-
"""回归：调度器启动/运行期间，截图 API 不得创建临时 Device（会杀 minitouch）。

2026-12-09 现场：预约启动 Config_2 时卡片预览/缩略图轮询走 `/thumb`，
`_capture_frame` 看到 `sched.running=True` 但 `sched.device` 还没建好，于是新建
临时 Device（含 ControlManager→MiniTouch）；临时实例 release 时把设备端 minitouch
杀掉 → 调度器 socket 10053 → “MiniTouch 重建失败 → 启动就绪门禁 90s 超时”。
这里锁住：调度器 active 时只能复用它自己的 device，取不到帧就返回 None。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class _FakeScheduler:
    def __init__(self, status, device=None):
        self._status = status
        self.device = device
        self.running = bool(status.get("running"))

    def get_status(self):
        return dict(self._status)


class _FakeDevice:
    def __init__(self, frame=object()):
        self.frame = frame
        self.caps = 0

    def screen_cap(self, **kwargs):
        self.caps += 1
        return self.frame


class CaptureFrameGuardTest(unittest.TestCase):
    def _call(self, sched):
        from backend.api import device as device_api
        from backend.services.scheduler_manager import get_scheduler_manager

        with patch.object(get_scheduler_manager(), "peek", return_value=sched):
            with patch("backend.core.legacy.Device.Device") as temp_cls:
                frame = device_api._capture_frame("Config_1", object())
                return frame, temp_cls

    def test_starting_scheduler_never_creates_temp_device(self):
        sched = _FakeScheduler({"starting": True, "running": False}, device=None)
        frame, temp_cls = self._call(sched)
        self.assertIsNone(frame)
        temp_cls.assert_not_called()

    def test_stopping_scheduler_never_creates_temp_device(self):
        sched = _FakeScheduler({"stopping": True, "running": False}, device=None)
        frame, temp_cls = self._call(sched)
        self.assertIsNone(frame)
        temp_cls.assert_not_called()

    def test_active_scheduler_reuses_own_device(self):
        device = _FakeDevice()
        sched = _FakeScheduler({"running": True, "starting": False,
                                "stopping": False}, device=device)
        frame, temp_cls = self._call(sched)
        self.assertIs(frame, device.frame)
        self.assertEqual(device.caps, 1)
        temp_cls.assert_not_called()

    def test_idle_scheduler_can_fallback_to_temp_device(self):
        sched = _FakeScheduler({"running": False, "starting": False,
                                "stopping": False}, device=None)

        class _Temp:
            def __init__(self, *args, **kwargs):
                from types import SimpleNamespace
                self.screen_manager = SimpleNamespace(
                    screencap=lambda: "temp-frame",
                    release=lambda: None)
                self.control_manager = SimpleNamespace(release=lambda: None)

        with patch.object(self, "_call", wraps=self._call):
            pass
        from backend.api import device as device_api
        from backend.services.scheduler_manager import get_scheduler_manager
        with patch.object(get_scheduler_manager(), "peek", return_value=sched), \
                patch("backend.core.legacy.Device.Device", _Temp):
            frame = device_api._capture_frame("Config_1", object())
        self.assertEqual(frame, "temp-frame")


if __name__ == "__main__":
    unittest.main(verbosity=2)
