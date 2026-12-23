# -*- coding: utf-8 -*-
"""回归：不再按偶数端口/索引猜测 +1（2026-12-23 实际监听端口重构）。

旧实现把“配置回环偶数端口 → 自动尝试 port+1”当作 MuMu 自增兜底；新模型
只信任 SerialAuthority 从目标实例进程真实 LISTEN 端口解析出的实际串口。
保留本文件验证：
* 串口候选/别名只包含同设备写法，不再猜相邻端口；
* 预检在目标实际监听端口缺失/在线/别名在线时的行为；
* 健康总线按实际控制串口分桶。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.legacy.Control.adb_bootstrap import (  # noqa: E402
    normalize_serial, resolve_serial, serial_aliases, serial_candidates,
)


class SerialCandidatesTest(unittest.TestCase):
    def test_even_loopback_port_does_not_guess_plus_one(self):
        self.assertEqual(serial_candidates("127.0.0.1:16384"),
                         ["127.0.0.1:16384"])

    def test_odd_port_has_no_candidate(self):
        self.assertEqual(serial_candidates("127.0.0.1:16385"), ["127.0.0.1:16385"])

    def test_emulator_serial_gets_adb_connect_candidate(self):
        # ADB TCP 端口 = console 端口 +1；连 5560 会连到模拟器控制台
        # 并触发 10054（2026-12-14 Config_2 现场）。
        self.assertEqual(serial_candidates("emulator-5560"),
                         ["emulator-5560", "127.0.0.1:5561"])

    def test_emulator_and_loopback_aliases(self):
        self.assertEqual(serial_aliases("emulator-5560"),
                         {"emulator-5560", "127.0.0.1:5561"})
        self.assertEqual(serial_aliases("127.0.0.1:5561"),
                         {"127.0.0.1:5561", "emulator-5560"})

    def test_fullwidth_colon_normalized(self):
        self.assertEqual(normalize_serial("127.0.0.1：16384"), "127.0.0.1:16384")
        self.assertEqual(serial_candidates("127.0.0.1：16384"),
                         ["127.0.0.1:16384"])

    def test_lan_ip_is_not_shifted(self):
        """局域网真机端口不该被"自增"猜走（只有本机回环才适用）。"""
        self.assertEqual(serial_candidates("192.168.1.5:16384"),
                         ["192.168.1.5:16384"])

    def test_empty_serial(self):
        self.assertEqual(serial_candidates(""), [])


class ResolveSerialTest(unittest.TestCase):
    def test_online_serial_untouched(self):
        resolved, note = resolve_serial("127.0.0.1:16384",
                                        {"127.0.0.1:16384": "device"})
        self.assertEqual(resolved, "127.0.0.1:16384")
        self.assertEqual(note, "")

    def test_shifted_serial_is_not_guessed(self):
        resolved, note = resolve_serial("127.0.0.1:16384",
                                        {"127.0.0.1:16385": "device"})
        self.assertEqual(resolved, "127.0.0.1:16384")
        self.assertEqual(note, "")

    def test_offline_state_is_not_usable(self):
        """offline/unauthorized 不算在线（不能把设备接到坏连接上）。"""
        resolved, _ = resolve_serial("127.0.0.1:16384",
                                     {"127.0.0.1:16385": "offline"})
        self.assertEqual(resolved, "127.0.0.1:16384")

    def test_neither_online_keeps_original(self):
        resolved, note = resolve_serial("127.0.0.1:16384", {})
        self.assertEqual(resolved, "127.0.0.1:16384")
        self.assertEqual(note, "")

    def test_empty_serial_returns_empty(self):
        self.assertEqual(resolve_serial("", {}), ("", ""))


class WatchdogSerialBucketTest(unittest.TestCase):
    """健康总线按串口分桶：必须用**控制实例**的串口（自动+1 后的实际值）。"""

    def _watchdog(self, device):
        from backend.services.watchdog_service import TimeoutWatchdog

        class _Cfg:
            def get_config(self, key, default=None):
                return default

        return TimeoutWatchdog(_Cfg(), device=device, operationer=None,
                               logger=__import__("logging").getLogger("t"))

    def test_prefers_control_instance_serial(self):
        class _Control:
            serial = "127.0.0.1:16385"
            ready = True

        class _Manager:
            def get_current_control(self):
                return _Control()

        class _Device:
            serial = "127.0.0.1:16384"          # 配置里的旧端口
            control_manager = _Manager()

        wd = self._watchdog(_Device())
        self.assertEqual(wd._control_serial(), "127.0.0.1:16385",
                         "要用自动修正后的实际串口查健康状态")

    def test_falls_back_to_device_serial(self):
        class _Manager:
            def get_current_control(self):
                return None

        class _Device:
            serial = "emulator-5560"
            control_manager = _Manager()

        wd = self._watchdog(_Device())
        self.assertEqual(wd._control_serial(), "emulator-5560")


class PrecheckActualListenerTest(unittest.TestCase):
    """预检只看目标实例真实监听端口；旧串口/ADB 弱在线/expected 不再兜底。"""

    def _precheck(self, cfg, *, bindings=None, states=None):
        from unittest.mock import patch
        from backend.core.serial_authority import (
            SerialAuthority, reset_serial_authority,
        )

        from backend.api import scheduler as sched_api

        authority = SerialAuthority(
            process_probe=lambda: list(bindings or []),
            adb_probe=lambda: dict(states or {}))
        reset_serial_authority(authority)
        self.addCleanup(reset_serial_authority)
        try:
            with patch.object(sched_api.scheduler_manager, "_instances", {}), \
                    patch("backend.core.legacy.Control.adb_bootstrap.ensure_adb_device",
                          return_value=False):
                return sched_api._precheck_serial(cfg)
        finally:
            reset_serial_authority()

    def test_actual_listener_plus_online_alias_passes_without_warning(self):
        from backend.core.emulator_ports import EmulatorBinding
        from backend.core.emulator_env import KIND_MUMU

        cfg = _FakeConfig("", {"模拟器类型": 2, "截图模式": 3, "MuMu实例索引": 3})
        errors, warnings = self._precheck(
            cfg,
            bindings=[EmulatorBinding(KIND_MUMU, 3, "emulator-5561",
                                      pid=200, port=5562)],
            states={"127.0.0.1:5562": "device"})
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_actual_listener_without_adb_online_is_coldstart_warning_not_conflict(self):
        from backend.core.emulator_ports import EmulatorBinding
        from backend.core.emulator_env import KIND_LD

        cfg = _FakeConfig("emulator-5556", {"模拟器类型": 1, "截图模式": 4,
                                            "雷电实例索引": 3})
        errors, warnings = self._precheck(
            cfg,
            bindings=[EmulatorBinding(KIND_LD, 3, "emulator-5560",
                                      pid=100, port=5561)],
            states={"emulator-5556": "device"})
        self.assertEqual(errors, [])
        joined = "；".join(warnings)
        self.assertIn("emulator-5560", joined)
        self.assertIn("实际监听端口", joined)
        self.assertNotIn("属于", joined)

    def test_missing_actual_listener_is_error_even_if_old_serial_is_online(self):
        cfg = _FakeConfig("emulator-5556", {"模拟器类型": 1, "截图模式": 4,
                                            "雷电实例索引": 3})
        errors, warnings = self._precheck(
            cfg, bindings=[], states={"emulator-5556": "device"})
        self.assertTrue(errors)
        joined = "；".join(errors)
        self.assertIn("尚未发现", joined)
        self.assertIn("已忽略", joined)
        self.assertNotIn("属于", joined)

    def test_other_manual_mode_still_checks_configured_serial_online(self):
        cfg = _FakeConfig("127.0.0.1:16384", {"模拟器类型": 3, "截图模式": 0})
        errors, warnings = self._precheck(
            cfg, bindings=[], states={"127.0.0.1:16384": "device"})
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])


class _FakeConfig:
    class _Path:
        stem = "Config_1"

    def __init__(self, serial, extra=None):
        self._d = {"串口": serial, "截图模式": 2}
        self._d.update(extra or {})
        self.config_path = self._Path()

    def get_config(self, key, default=None):
        return self._d.get(key, default)


if __name__ == "__main__":
    unittest.main(verbosity=2)
