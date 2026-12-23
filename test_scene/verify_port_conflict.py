# -*- coding: utf-8 -*-
"""实际监听端口冲突回归（2026-12-23 取代旧 port_inspector 归属模型）。

只以真实进程 LISTEN 端口为准：
- 不同实际端口（如 LD3:5561 / MuMu3:5562）绝不因实例索引/旧串口互判冲突；
- 两个真实实例同时监听同一 ADB 端口（含 127.0.0.1 与 0.0.0.0 重叠）才阻断；
- 目标实例未启动/未发现监听端口时不能被“该索引的预期端口属于别的实例”拦截，
  只在调度器启动时提示尚未确认实际监听端口。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.emulator_env import KIND_LD, KIND_MUMU  # noqa: E402
from backend.core.emulator_ports import (  # noqa: E402
    EmulatorBinding, resolve_target_from_facts,
)


class _Cfg:
    def __init__(self, **values):
        self.values = values

    def get_config(self, key, default=None):
        return self.values.get(key, default)


def _ld3(**extra):
    return _Cfg(**{"模拟器类型": 1, "截图模式": 4, "雷电实例索引": 3, **extra})


def _mumu3(**extra):
    return _Cfg(**{"模拟器类型": 2, "截图模式": 3, "MuMu实例索引": 3, **extra})


class ActualListenerConflictTest(unittest.TestCase):
    def test_distinct_actual_listeners_never_conflict_even_with_legacy_serials(self):
        bindings = [
            EmulatorBinding(KIND_LD, 3, "emulator-5560", pid=100, port=5561),
            EmulatorBinding(KIND_MUMU, 3, "emulator-5561", pid=200, port=5562),
        ]
        ld = resolve_target_from_facts(
            _ld3(串口="emulator-5556"), bindings, {"emulator-5560": "device"})
        mumu = resolve_target_from_facts(
            _mumu3(串口="emulator-5560"), bindings, {"emulator-5561": "device"})
        self.assertEqual((ld.actual_serial, ld.conflict), ("emulator-5560", ""))
        self.assertEqual((mumu.actual_serial, mumu.conflict), ("emulator-5561", ""))
        self.assertIn("已忽略", mumu.note)

    def test_same_index_ld_wildcard_and_mumu_dynamic_endpoints_do_not_conflict(self):
        """实机方案：LD `0.0.0.0:5561` 走独立 127.0.0.2:5561；同索引 MuMu
        `127.0.0.1:16480` 走自身动态 ADB 端口，两配置可同时工作。"""
        bindings = [
            EmulatorBinding(KIND_LD, 3, "127.0.0.2:5561", pid=100, port=5561),
            EmulatorBinding(KIND_MUMU, 3, "127.0.0.1:16480", pid=200, port=16480),
        ]
        states = {"127.0.0.2:5561": "device",
                  "127.0.0.1:16480": "device",
                  "emulator-5560": "device"}
        ld = resolve_target_from_facts(_ld3(), bindings, states)
        mumu = resolve_target_from_facts(_mumu3(), bindings, states)
        self.assertEqual((ld.conflict, ld.actual_serial, ld.online_serial),
                         ("", "127.0.0.2:5561", "127.0.0.2:5561"))
        self.assertEqual((mumu.conflict, mumu.actual_serial, mumu.online_serial),
                         ("", "127.0.0.1:16480", "127.0.0.1:16480"))

    def test_same_real_port_with_loopback_wildcard_overlap_is_conflict(self):
        # 实机观察：LD 绑 0.0.0.0:5561，MuMu绑 127.0.0.1:5561，二者可同时 LISTEN，
        # ADB serial 无法唯一归属，必须作为真实端口冲突阻断。
        bindings = [
            EmulatorBinding(KIND_LD, 3, "emulator-5560", pid=100, port=5561),
            EmulatorBinding(KIND_MUMU, 3, "emulator-5560", pid=200, port=5561),
        ]
        for cfg in (_ld3(), _mumu3()):
            target = resolve_target_from_facts(
                cfg, bindings, {"emulator-5560": "device"})
            self.assertIn("同时被", target.conflict)
            self.assertEqual(target.usable_serial, "")

    def test_unstarted_target_expected_port_owned_elsewhere_is_not_conflict(self):
        # 只有 LD3 在跑（端口 5561），MuMu3 未启动：不能因为实例索引的“预期”串口
        # 同为 5560 就提前判 MuMu3 冲突；它启动后可能自动 +1。
        bindings = [EmulatorBinding(KIND_LD, 3, "emulator-5560", pid=100, port=5561)]
        target = resolve_target_from_facts(
            _mumu3(串口="emulator-5560"), bindings, {"emulator-5560": "device"})
        self.assertEqual(target.actual_serial, "")
        self.assertEqual(target.conflict, "")
        self.assertFalse(target.running)
        self.assertIn("尚未发现", target.note)

    def test_same_instance_multiple_real_ports_is_ambiguous(self):
        bindings = [
            EmulatorBinding(KIND_MUMU, 3, "emulator-5558", pid=199, port=5559),
            EmulatorBinding(KIND_MUMU, 3, "emulator-5561", pid=200, port=5562),
        ]
        target = resolve_target_from_facts(_mumu3(), bindings, {})
        self.assertIn("多个实际监听端口", target.conflict)

    def test_old_port_inspector_module_removed(self):
        with self.assertRaises(ModuleNotFoundError):
            __import__("backend.services.port_inspector")


class PrecheckActualListenerTest(unittest.TestCase):
    def _precheck(self, cfg, bindings, states):
        from unittest.mock import patch
        from backend.core.serial_authority import (
            SerialAuthority, reset_serial_authority,
        )
        from backend.api import scheduler as sched_api

        authority = SerialAuthority(
            process_probe=lambda: list(bindings),
            adb_probe=lambda: dict(states))
        reset_serial_authority(authority)
        self.addCleanup(reset_serial_authority)
        try:
            with patch.object(sched_api.scheduler_manager, "_instances", {}), \
                    patch("backend.core.legacy.Control.adb_bootstrap.ensure_adb_device",
                          return_value=False):
                return sched_api._precheck_serial(cfg)
        finally:
            reset_serial_authority()

    def test_precheck_blocks_real_same_port_conflict(self):
        bindings = [
            EmulatorBinding(KIND_LD, 3, "emulator-5560", pid=100, port=5561),
            EmulatorBinding(KIND_MUMU, 3, "emulator-5560", pid=200, port=5561),
        ]
        errors, warnings = self._precheck(_mumu3(), bindings, {"emulator-5560": "device"})
        self.assertTrue(errors)
        self.assertIn("同时被", errors[0])
        self.assertNotIn("预期", errors[0])

    def test_precheck_missing_target_listener_is_not_foreign_ownership(self):
        bindings = [EmulatorBinding(KIND_LD, 3, "emulator-5560", pid=100, port=5561)]
        errors, warnings = self._precheck(
            _mumu3(串口="emulator-5560"), bindings, {"emulator-5560": "device"})
        self.assertTrue(errors)
        self.assertIn("尚未发现", errors[0])
        self.assertNotIn("属于", errors[0])

    def test_precheck_accepts_shifted_actual_listener(self):
        bindings = [
            EmulatorBinding(KIND_LD, 3, "emulator-5560", pid=100, port=5561),
            EmulatorBinding(KIND_MUMU, 3, "emulator-5561", pid=200, port=5562),
        ]
        errors, warnings = self._precheck(
            _mumu3(), bindings, {"emulator-5561": "device"})
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
