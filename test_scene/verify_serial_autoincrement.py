# -*- coding: utf-8 -*-
"""回归：MuMu 端口自增的自动 +1 重试（Todo「偶数端口连接失败自动+1」，统一待办 T5）。

现象：MuMu 多开实例的 adb 端口被占时会自动 +1，但用户配置里留的仍是旧端口，
于是 `adb devices` 里只有奇数端口 → 启动/门禁一律判定"串口不在线"。

规则：
* 只有**本机回环 + 偶数端口**才尝试 ``port+1``（MuMu 的自增方向）；
* 原端口在线 → 什么都不改；
* 都不在线 → 保持原值，交既有"等待就绪/报错"路径；
* 自动修正只发生在进程内（不改用户配置），并打一条明确警告建议改配置。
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
    def test_even_loopback_port_gets_plus_one(self):
        self.assertEqual(serial_candidates("127.0.0.1:16384"),
                         ["127.0.0.1:16384", "127.0.0.1:16385"])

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
                         ["127.0.0.1:16384", "127.0.0.1:16385"])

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

    def test_shifted_serial_is_used(self):
        resolved, note = resolve_serial("127.0.0.1:16384",
                                        {"127.0.0.1:16385": "device"})
        self.assertEqual(resolved, "127.0.0.1:16385")
        self.assertIn("16385", note)
        self.assertIn("MuMu", note)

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


class PrecheckWarningTest(unittest.TestCase):
    """预检：检测到 +1 在线时给**警告**（放行启动）而不是错误。"""

    def _precheck(self, serial_in_config, serials):
        from unittest.mock import patch
        from backend.core.serial_authority import (
            SerialAuthority, reset_serial_authority,
        )

        from backend.api import scheduler as sched_api

        cfg = _FakeConfig(serial_in_config)
        authority = SerialAuthority(
            process_probe=lambda: [], manager_probe=lambda: [],
            adb_probe=lambda: {s: "device" for s in serials})
        reset_serial_authority(authority)
        self.addCleanup(reset_serial_authority)
        try:
            with patch.object(sched_api.scheduler_manager, "_instances", {}), \
                    patch("backend.core.legacy.Control.adb_bootstrap.ensure_adb_device",
                          return_value=False):
                return sched_api._precheck_serial(cfg)
        finally:
            reset_serial_authority()

    def test_shifted_serial_is_warning_not_error(self):
        errors, warnings = self._precheck("127.0.0.1:16384", ["127.0.0.1:16385"])
        self.assertEqual(errors, [], "自动+1 可用时不能拦启动")
        joined = "；".join(warnings)
        self.assertIn("16385", joined)
        self.assertIn("自动", joined)

    def test_no_shift_candidate_keeps_original_behaviour(self):
        errors, warnings = self._precheck("127.0.0.1:16384",
                                          ["emulator-5560"])
        self.assertTrue(errors or warnings, "既没+1候选也不在线，必须给用户提示")


class _FakeConfig:
    class _Path:
        stem = "Config_1"

    def __init__(self, serial):
        self._d = {"串口": serial, "截图模式": 2}
        self.config_path = self._Path()

    def get_config(self, key, default=None):
        return self._d.get(key, default)


if __name__ == "__main__":
    unittest.main(verbosity=2)
