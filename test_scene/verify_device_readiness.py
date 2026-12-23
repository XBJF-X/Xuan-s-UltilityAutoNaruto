# -*- coding: utf-8 -*-
"""验证 DeviceReadiness 状态机（批次 2）。

覆盖：成功进入 READY、阶段快照、失败重试/释放、控制未就绪、截图失败、
依赖模块缺失不重试。全部离线，不碰设备。
"""
from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

from backend.services.scheduler.device_readiness import (  # noqa: E402
    DeviceReadiness,
    DeviceReadinessState,
)


class _Logger:
    def __init__(self):
        self.records = []

    def _add(self, level, msg, *args):
        try:
            text = msg % args if args else msg
        except Exception:
            text = str(msg)
        self.records.append((level, text))

    def info(self, msg, *args):
        self._add("INFO", msg, *args)

    def warning(self, msg, *args):
        self._add("WARNING", msg, *args)

    def error(self, msg, *args):
        self._add("ERROR", msg, *args)

    def debug(self, msg, *args):
        self._add("DEBUG", msg, *args)


class _Device:
    def __init__(self, *, ready=True, control_ready=True, frame=object(),
                 init_error=""):
        self.device_ready = ready
        self.init_error = init_error
        self.control_manager = SimpleNamespace(ready=control_ready)
        self._frame = frame

    def screen_cap(self, allow_reuse=True):
        self.last_allow_reuse = allow_reuse
        return self._frame


class _Config:
    def __init__(self, serial="emulator-5560"):
        self.serial = serial

    def get_config(self, key, default=None):
        return self.serial if key == "串口" else default


class _AutoLdConfig:
    """雷电自动串口：串口留空 + 显式雷电类型。"""

    def get_config(self, key, default=None):
        return {"串口": "", "模拟器类型": 1, "截图模式": 4}.get(key, default)


class _Service:
    def __init__(self, device=None, *, init_raises=None, serial="emulator-5560",
                 config=None):
        self.logger = _Logger()
        self.config = config if config is not None else _Config(serial)
        self.device = device
        self.init_raises = init_raises
        self.lazy_calls = 0
        self.release_calls = 0
        self.modules = ("TASK_TYPE_MAP", "BaseTask", "TaskType")

    def _lazy_init(self):
        self.lazy_calls += 1
        if self.init_raises is not None:
            raise self.init_raises
        return self.modules

    def _release_device(self):
        self.release_calls += 1
        self.device = None


class DeviceReadinessTest(unittest.TestCase):
    def test_success_reaches_ready(self):
        device = _Device()
        service = _Service(device)
        readiness = DeviceReadiness(service)
        self.assertEqual(readiness.ensure_ready(), service.modules)
        self.assertIs(readiness.state, DeviceReadinessState.READY)
        snap = readiness.snapshot()
        self.assertEqual(snap["state"], "ready")
        self.assertEqual(snap["stage"], "ready")
        self.assertEqual(snap["attempt"], 1)
        self.assertEqual(snap["error"], "")
        self.assertEqual(service.lazy_calls, 1)
        self.assertIs(device.last_allow_reuse, False,
                      "启动截图校验必须用新帧")

    def test_control_not_ready_fails_single_attempt_and_releases(self):
        device = _Device(control_ready=False)
        service = _Service(device)
        readiness = DeviceReadiness(service)
        self.assertIsNone(readiness.ensure_ready())
        self.assertIs(readiness.state, DeviceReadinessState.FAILED)
        self.assertEqual(service.lazy_calls, 1,
                         "就绪阶段只做一次完整初始化，物理重试由 MiniTouch 内部负责")
        self.assertGreaterEqual(service.release_calls, 1)
        self.assertIn("控制实例未就绪", readiness.snapshot()["error"])

    def test_screen_empty_fails(self):
        device = _Device(frame=None)
        service = _Service(device)
        readiness = DeviceReadiness(service)
        self.assertIsNone(readiness.ensure_ready())
        self.assertEqual(service.lazy_calls, 1)
        self.assertIn("截图为空", readiness.snapshot()["error"])

    def test_dependency_missing_fails_fast_without_retry(self):
        service = _Service(init_raises=ModuleNotFoundError("minidevice"))
        readiness = DeviceReadiness(service)
        self.assertIsNone(readiness.ensure_ready())
        self.assertEqual(service.lazy_calls, 1, "依赖缺失属永久错误，不应重试")
        self.assertIs(readiness.state, DeviceReadinessState.FAILED)
        self.assertIn("依赖模块缺失", readiness.snapshot()["error"])

    def test_empty_serial_fails_fast_with_actionable_message(self):
        service = _Service(_Device(), serial="")
        readiness = DeviceReadiness(service)
        self.assertIsNone(readiness.ensure_ready())
        self.assertIs(readiness.state, DeviceReadinessState.FAILED)
        self.assertEqual(service.lazy_calls, 0, "串口为空不应尝试连设备")
        self.assertIn("未填写串口", readiness.snapshot()["error"])

    def test_invalid_serial_format_fails_fast(self):
        service = _Service(_Device(), serial="emulator-abc")
        readiness = DeviceReadiness(service)
        self.assertIsNone(readiness.ensure_ready())
        self.assertIs(readiness.state, DeviceReadinessState.FAILED)
        self.assertEqual(service.lazy_calls, 0)
        self.assertIn("格式不正确", readiness.snapshot()["error"])

    def test_auto_ld_empty_serial_resolves_before_validation(self):
        """雷电留空=自动：先解析出实际串口，不能被“未填写串口”误拦截。"""
        from unittest import mock

        service = _Service(_Device(), config=_AutoLdConfig())
        target = SimpleNamespace(conflict="", actual_serial="emulator-5560", note="")
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        return_value=target):
            readiness = DeviceReadiness(service)
            self.assertIs(readiness.ensure_ready(), service.modules)
        self.assertIs(readiness.state, DeviceReadinessState.READY)
        self.assertEqual(service.lazy_calls, 1)
        self.assertEqual(readiness.snapshot()["error"], "")

    def test_auto_ld_unresolved_serial_fails_with_note(self):
        from unittest import mock

        service = _Service(_Device(), config=_AutoLdConfig())
        target = SimpleNamespace(
            conflict="", actual_serial="", family="ld", running=False,
            note="尚未发现雷电实例 1000 的进程 ADB 监听端口（实例可能未运行或仍在启动）")
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        return_value=target):
            readiness = DeviceReadiness(service)
            self.assertIsNone(readiness.ensure_ready())
        self.assertIs(readiness.state, DeviceReadinessState.FAILED)
        self.assertEqual(service.lazy_calls, 0)
        self.assertIn("尚未发现雷电实例 1000", readiness.snapshot()["error"])

    def test_auto_ld_conflict_fails_before_device_init(self):
        from unittest import mock

        service = _Service(_Device(), config=_AutoLdConfig())
        target = SimpleNamespace(conflict="自动解析冲突", actual_serial="",
                                 note="")
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        return_value=target):
            readiness = DeviceReadiness(service)
            self.assertIsNone(readiness.ensure_ready())
        self.assertIs(readiness.state, DeviceReadinessState.FAILED)
        self.assertEqual(service.lazy_calls, 0)
        self.assertIn("自动解析冲突", readiness.snapshot()["error"])

    def test_reset_returns_idle(self):
        readiness = DeviceReadiness(_Service(_Device()))
        self.assertIs(readiness.ensure_ready(), readiness._modules)
        readiness.reset()
        self.assertIs(readiness.state, DeviceReadinessState.IDLE)
        self.assertEqual(readiness.snapshot()["stage"], "")


class RetryOwnershipGuardTest(unittest.TestCase):
    def test_readiness_is_single_attempt_physical_retry_belongs_to_minitouch(self):
        from backend.services.scheduler import device_readiness as readiness_mod
        from backend.core.legacy.Control import MiniTouch as mt_mod
        self.assertEqual(readiness_mod.DEVICE_READY_MAX_ATTEMPTS, 1,
                         "就绪阶段只允许一次完整初始化")
        self.assertFalse(hasattr(readiness_mod, "DEVICE_READY_RETRY_INTERVAL"),
                         "外层不得再保留就绪重试间隔")
        self.assertGreater(mt_mod._INIT_ATTEMPTS, 1,
                           "物理连接重试应由 MiniTouch 内部单层负责")


if __name__ == "__main__":
    unittest.main(verbosity=2)
