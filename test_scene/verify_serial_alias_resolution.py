# -*- coding: utf-8 -*-
"""2026-12-15 串口别名翻转回归：emulator-N ↔ 127.0.0.1:(N+1)。

场景：设备掉线后 `adb connect 127.0.0.1:5557` 成功，`adb devices` 只显示
`127.0.0.1:5557`；实例索引仍返回 `emulator-5556`。解析时必须保留在线别名，
不能切回离线的 emulator-N；所有候选都离线时保持原值交给等待/报错路径。
"""
import logging
import os
import sys
import unittest

logging.basicConfig(level=logging.CRITICAL)
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from _factories import bare_new  # noqa: E402
from backend.core.legacy.Control import adb_bootstrap  # noqa: E402
from backend.core.legacy.Control import MiniTouch as mt_module  # noqa: E402


class ChooseOnlineSerialTest(unittest.TestCase):
    def test_alias_online_is_kept(self):
        chosen, note = adb_bootstrap.choose_online_serial(
            "emulator-5556", "emulator-5556", {"127.0.0.1:5557": "device"})
        self.assertEqual(chosen, "127.0.0.1:5557")
        self.assertIn("127.0.0.1:5557", note)

    def test_current_online_alias_is_not_flipped_to_offline_preferred(self):
        chosen, note = adb_bootstrap.choose_online_serial(
            "127.0.0.1:5557", "emulator-5556", {"127.0.0.1:5557": "device"})
        self.assertEqual(chosen, "127.0.0.1:5557")
        self.assertEqual(note, "")

    def test_current_online_emulator_is_kept(self):
        chosen, _ = adb_bootstrap.choose_online_serial(
            "emulator-5556", "127.0.0.1:5557", {"emulator-5556": "device"})
        self.assertEqual(chosen, "emulator-5556")

    def test_preferred_online_replaces_offline_current(self):
        chosen, note = adb_bootstrap.choose_online_serial(
            "127.0.0.1:5557", "emulator-5556", {"emulator-5556": "device"})
        self.assertEqual(chosen, "emulator-5556")
        self.assertIn("实例实际串口", note)

    def test_all_offline_keeps_current(self):
        chosen, note = adb_bootstrap.choose_online_serial(
            "emulator-5556", "emulator-5556",
            {"127.0.0.1:5557": "offline", "emulator-5556": "offline"})
        self.assertEqual(chosen, "emulator-5556")
        self.assertEqual(note, "")

    def test_console_port_is_never_used_as_adb_alias(self):
        chosen, _ = adb_bootstrap.choose_online_serial(
            "emulator-5556", "emulator-5556", {"127.0.0.1:5556": "device"})
        self.assertEqual(chosen, "emulator-5556", "console 端口 5556 不是 ADB 别名")


class MiniTouchResolveSerialTest(unittest.TestCase):
    """直接验证 `_resolve_serial_if_needed()` 的落点，而不是只测纯函数。"""

    def _resolve(self, serial, target_serial, states):
        from backend.core.emulator_env import KIND_LD
        from backend.core.emulator_ports import EmulatorBinding
        from backend.core.serial_authority import SerialAuthority

        class _Cfg:
            def get_config(self, key, default=None):
                return {"模拟器类型": 1, "截图模式": 4,
                        "雷电实例索引": 1}.get(key, default)

        port = int(target_serial.rsplit("-", 1)[1]) + 1
        authority = SerialAuthority(
            process_probe=lambda: [EmulatorBinding(
                KIND_LD, 1, target_serial, pid=10, port=port)],
            adb_probe=lambda: dict(states))
        mt = bare_new(mt_module.MiniTouch)
        mt.serial = serial
        mt.config = _Cfg()
        mt.logger = logging.getLogger("test.serial_alias")
        mt._authority = authority
        mt._resolve_serial_if_needed()
        return mt.serial

    def test_does_not_ping_pong_when_only_alias_online(self):
        self.assertEqual(
            self._resolve("127.0.0.1:5557", "emulator-5556",
                          {"127.0.0.1:5557": "device"}),
            "127.0.0.1:5557")

    def test_switches_offline_emulator_to_online_alias(self):
        self.assertEqual(
            self._resolve("emulator-5556", "emulator-5556",
                          {"127.0.0.1:5557": "device"}),
            "127.0.0.1:5557")

    def test_does_not_switch_when_preferred_offline(self):
        self.assertEqual(
            self._resolve("emulator-5556", "emulator-5556", {}),
            "emulator-5556")


if __name__ == "__main__":
    unittest.main(verbosity=2)
