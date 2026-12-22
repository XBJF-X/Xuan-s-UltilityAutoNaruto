# -*- coding: utf-8 -*-
"""MuMu 12 实机回归：实例已监听 ADB 端口但 adb server 未登记时的主动连接。

真实现场：MuMu 12 实例 2（Config_4）进程监听 127.0.0.1:5559、预期串口
emulator-5558，但 adb devices 只有其它实例；旧实现只轮询等待 45s 超时。
修复：仅对强运行归属目标的本地 ADB TCP 候选做一次有界 connect，再走
SerialAuthority 重解析；全部测试 fake 不触碰真实 adb/模拟器。
"""
from __future__ import annotations

import logging
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.emulator_env import KIND_MUMU  # noqa: E402
from backend.core.emulator_ports import EmulatorBinding, resolve_target_from_facts  # noqa: E402
from backend.core.legacy.Control import adb_bootstrap  # noqa: E402

logging.basicConfig(level=logging.CRITICAL)


def _cfg(**values):
    class _Cfg:
        def get_config(self, key, default=None):
            return values.get(key, default)

    return _Cfg()


def _target(bindings=True, states=None):
    cfg = _cfg(**{"模拟器类型": 2, "截图模式": 3,
                  "MuMu实例索引": 2, "串口": ""})
    items = ([EmulatorBinding(KIND_MUMU, 2, "emulator-5558", pid=41860,
                              port=5559, source="process")]
             if bindings is True else (bindings or []))
    return cfg, resolve_target_from_facts(cfg, items, states or {})


class AdbCandidateTest(unittest.TestCase):
    def test_emulator_serial_uses_tcp_plus_one_only(self):
        self.assertEqual(
            adb_bootstrap.adb_local_connect_candidates("emulator-5558"),
            ["127.0.0.1:5559"])
        self.assertNotIn("127.0.0.1:5558",
                         adb_bootstrap.adb_local_connect_candidates("emulator-5558"))

    def test_bound_port_preferred_and_loopback_normalized(self):
        self.assertEqual(
            adb_bootstrap.adb_local_connect_candidates("emulator-5558", port=5561),
            ["127.0.0.1:5561"])
        self.assertEqual(
            adb_bootstrap.adb_local_connect_candidates("localhost:5559"),
            ["127.0.0.1:5559"])
        self.assertEqual(
            adb_bootstrap.adb_local_connect_candidates("127.0.0.1:5559"),
            ["127.0.0.1:5559"])

    def test_connect_helper_returns_only_successful_candidates(self):
        calls = []

        class _FakeAdb:
            def connect(self, addr, timeout=None):
                calls.append((addr, timeout))
                return ("connected to " + addr) if addr.endswith(":5559") \
                    else ("failed to connect to " + addr)

        fake_mod = types.SimpleNamespace(adb=_FakeAdb())
        old = sys.modules.get("adbutils")
        sys.modules["adbutils"] = fake_mod
        try:
            with mock.patch("backend.runtime.adb_env.ensure_bundled_adb",
                            lambda: None):
                got = adb_bootstrap.connect_adb_candidates(
                    ["127.0.0.1:5559", "not-an-address", "127.0.0.1:5560"],
                    logger=logging.getLogger("test.mumu.connect"), timeout=0.2)
        finally:
            if old is not None:
                sys.modules["adbutils"] = old
            else:
                sys.modules.pop("adbutils", None)
        self.assertEqual(got, ["127.0.0.1:5559"])
        self.assertEqual([c[0] for c in calls],
                         ["127.0.0.1:5559", "127.0.0.1:5560"])
        self.assertEqual(calls[0][1], 0.2)

    def test_foreign_owner_port_candidate_is_not_connected(self):
        from backend.api import device as device_api
        bindings = [
            EmulatorBinding(KIND_MUMU, 2, "emulator-5558", pid=0, port=0,
                            source="manager"),
            EmulatorBinding(KIND_MUMU, 3, "emulator-5560", pid=777, port=5559,
                            source="process"),
        ]
        cfg = _cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 2, "串口": ""})
        target = resolve_target_from_facts(cfg, bindings, {})
        self.assertTrue(target.running)
        self.assertEqual(device_api._target_adb_connect_candidates(target), [])

    def test_bound_target_generates_safe_port(self):
        from backend.api import device as device_api
        _cfg_obj, target = _target(True, {})
        self.assertTrue(target.running)
        self.assertFalse(target.adb_online)
        self.assertEqual(device_api._target_adb_connect_candidates(target),
                         ["127.0.0.1:5559"])


class RuntimeStateActiveConnectTest(unittest.TestCase):
    def setUp(self):
        from backend.api import device as device_api
        self.api = device_api

    def test_running_unregistered_mumu_connects_then_reports_ready(self):
        cfg, before = _target(True, {})
        _cfg2, after = _target(True, {"127.0.0.1:5559": "device"})
        self.assertFalse(before.adb_online)
        self.assertTrue(after.adb_online)
        run_mock = mock.Mock(return_value=SimpleNamespace(
            returncode=0, stdout="4321\n", stderr=""))
        with mock.patch.object(self.api.config_service, "get_config",
                               return_value=cfg), \
                mock.patch.object(self.api, "_resolved_target",
                                  side_effect=[before, after]), \
                mock.patch("backend.core.legacy.Control.adb_bootstrap."
                           "connect_adb_candidates",
                           return_value=["127.0.0.1:5559"]) as connect, \
                mock.patch.object(self.api, "_invalidate_authority") as invalid, \
                mock.patch.object(self.api.subprocess, "run", run_mock):
            data = self.api.get_runtime_state("Config_4")
        self.assertTrue(data["emulator"])
        self.assertTrue(data["game"])
        self.assertTrue(data["instance_running"])
        self.assertEqual(data["serial"], "127.0.0.1:5559")
        self.assertEqual(data["online_serial"], "127.0.0.1:5559")
        connect.assert_called_once()
        self.assertEqual(connect.call_args.args[0], ["127.0.0.1:5559"])
        invalid.assert_called_once()
        self.assertEqual(run_mock.call_args.args[0][-3:],
                         ["shell", "pidof", "com.tencent.KiHan"])

    def test_connect_failure_keeps_offline_message(self):
        cfg, before = _target(True, {})
        run_mock = mock.Mock()
        with mock.patch.object(self.api.config_service, "get_config",
                               return_value=cfg), \
                mock.patch.object(self.api, "_resolved_target",
                                  return_value=before), \
                mock.patch("backend.core.legacy.Control.adb_bootstrap."
                           "connect_adb_candidates",
                           return_value=[]) as connect, \
                mock.patch.object(self.api.subprocess, "run", run_mock):
            data = self.api.get_runtime_state("Config_4")
        self.assertFalse(data["emulator"])
        self.assertFalse(data["game"])
        self.assertTrue(data["instance_running"])
        self.assertIn("尚未在 ADB 在线", data["detail"])
        connect.assert_called_once()
        run_mock.assert_not_called()

    def test_conflict_never_connects(self):
        cfg = _cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 2, "串口": "emulator-5560"})
        target = resolve_target_from_facts(cfg, [
            EmulatorBinding(KIND_MUMU, 2, "emulator-5558", pid=7428, port=5559,
                            source="process"),
        ], {"127.0.0.1:5559": "device"})
        self.assertTrue(target.conflict)
        with mock.patch.object(self.api.config_service, "get_config",
                               return_value=cfg), \
                mock.patch.object(self.api, "_resolved_target",
                                  return_value=target), \
                mock.patch("backend.core.legacy.Control.adb_bootstrap."
                           "connect_adb_candidates") as connect:
            data = self.api.get_runtime_state("Config_4")
        self.assertFalse(data["emulator"])
        self.assertTrue(data["conflict"])
        connect.assert_not_called()


class LaunchChainActiveConnectTest(unittest.TestCase):
    def setUp(self):
        from backend.api import device as device_api
        self.api = device_api
        self.api._LAUNCH_STATE.clear()
        self.api._LAUNCH_THREADS.clear()

    def tearDown(self):
        self.api._LAUNCH_STATE.clear()
        self.api._LAUNCH_THREADS.clear()

    def test_launch_chain_connects_unregistered_mumu_instead_of_timeout(self):
        cfg, before = _target(True, {})
        _cfg2, after = _target(True, {"127.0.0.1:5559": "device"})
        state = {"connected": False}

        def resolve(_c):
            return after if state["connected"] else before

        def connect(candidates, **kwargs):
            state["connected"] = True
            return list(candidates)

        launched = []

        def fake_game(_cfg, serial=""):
            launched.append(serial)
            return True, "已启动 com.tencent.KiHan"

        class _Controller:
            def describe(self):
                return "mumu 实例 2"

            def start(self):
                raise AssertionError("实例进程已运行，不应再次启动")

        with mock.patch.object(self.api.config_service, "get_config",
                               return_value=cfg), \
                mock.patch.object(self.api, "_resolved_target",
                                  side_effect=resolve), \
                mock.patch.object(self.api, "_launch_game",
                                  side_effect=fake_game), \
                mock.patch("backend.core.legacy.Control.adb_bootstrap."
                           "connect_adb_candidates", side_effect=connect) as conn, \
                mock.patch("backend.services.emulator_control."
                           "EmulatorController.from_config",
                           return_value=_Controller()), \
                mock.patch.object(self.api, "_invalidate_authority"), \
                mock.patch.object(self.api, "LAUNCH_WAIT_DEVICE_SECONDS", 1.0):
            self.api._run_launch_chain("Config_4")
        snap = self.api._launch_snapshot("Config_4")
        self.assertEqual(snap["phase"], "done")
        self.assertTrue(snap["ok"])
        self.assertEqual(conn.call_args.args[0], ["127.0.0.1:5559"])
        self.assertEqual(launched, ["127.0.0.1:5559"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
