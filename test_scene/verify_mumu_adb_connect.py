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
import time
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

    def test_already_connected_offline_transport_is_disconnected_and_retried(self):
        calls = []
        state = {"fresh": False}

        class _FakeAdb:
            def connect(self, addr, timeout=None):
                calls.append(("connect", addr, timeout))
                if state["fresh"]:
                    return "connected to " + addr
                return "already connected to " + addr

            def disconnect(self, addr):
                calls.append(("disconnect", addr, None))
                state["fresh"] = True
                return "disconnected " + addr

        fake_mod = types.SimpleNamespace(adb=_FakeAdb())
        old = sys.modules.get("adbutils")
        sys.modules["adbutils"] = fake_mod
        try:
            with mock.patch("backend.runtime.adb_env.ensure_bundled_adb",
                            lambda: None):
                got = adb_bootstrap.connect_adb_candidates(
                    ["127.0.0.2:5561"],
                    logger=logging.getLogger("test.mumu.stale"), timeout=0.2)
        finally:
            if old is not None:
                sys.modules["adbutils"] = old
            else:
                sys.modules.pop("adbutils", None)
        self.assertEqual(got, ["127.0.0.2:5561"])
        self.assertEqual(calls, [
            ("connect", "127.0.0.2:5561", 0.2),
            ("disconnect", "127.0.0.2:5561", None),
            ("connect", "127.0.0.2:5561", 0.2),
        ])

    def test_foreign_owner_port_candidate_is_not_connected(self):
        from backend.api import device as device_api
        bindings = [
            EmulatorBinding(KIND_MUMU, 2, "emulator-5558", pid=41860, port=5559,
                            source="process"),
            EmulatorBinding(KIND_MUMU, 3, "emulator-5558", pid=777, port=5559,
                            source="process"),
        ]
        cfg = _cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 2, "串口": ""})
        target = resolve_target_from_facts(cfg, bindings, {})
        self.assertTrue(target.conflict)
        self.assertEqual(device_api._target_adb_connect_candidates(target), [])

    def test_bound_target_generates_safe_port(self):
        from backend.api import device as device_api
        _cfg_obj, target = _target(True, {})
        self.assertTrue(target.running)
        self.assertFalse(target.adb_online)
        self.assertEqual(device_api._target_adb_connect_candidates(target),
                         ["127.0.0.1:5559"])

    def test_confirmed_loopback_endpoints_use_exact_transport_only(self):
        self.assertEqual(
            adb_bootstrap.adb_local_connect_candidates("127.0.0.2:5561", port=5561),
            ["127.0.0.2:5561"],
            "LD wildcard 独立端点不能被改成 127.0.0.1（会被 MuMu legacy 抢占）")
        self.assertEqual(
            adb_bootstrap.adb_local_connect_candidates("127.0.0.1:16480", port=16480),
            ["127.0.0.1:16480"])
        self.assertEqual(
            adb_bootstrap.adb_local_connect_candidates("127.0.0.2:5561", port=5562),
            [], "端点与确认端口不一致时不主动连接")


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
                      "MuMu实例索引": 2, "串口": ""})
        target = resolve_target_from_facts(cfg, [
            EmulatorBinding(KIND_MUMU, 2, "emulator-5558", pid=7428, port=5559,
                            source="process"),
            EmulatorBinding(KIND_MUMU, 2, "emulator-5560", pid=7429, port=5561,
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


class LaunchGameBootReadinessTest(unittest.TestCase):
    """刚拉起 MuMu 后 Android 包管理器未就绪：启动链在总 deadline 内等待火影出现。"""

    def setUp(self):
        from backend.api import device as device_api
        self.api = device_api
        self.api._LAUNCH_STATE.clear()
        self.api._LAUNCH_THREADS.clear()

    def tearDown(self):
        self.api._LAUNCH_STATE.clear()
        self.api._LAUNCH_THREADS.clear()

    def test_launch_game_waits_transient_package_readiness(self):
        target = SimpleNamespace(
            conflict="", family_label="MuMu", index=2,
            usable_serial="emulator-5558")
        cfg = _cfg(**{"串口": ""})
        with mock.patch.object(self.api, "_resolved_target",
                               return_value=target), \
                mock.patch.object(self.api, "_serial_has_game",
                                  side_effect=[False, False, True]) as has, \
                mock.patch("backend.runtime.app_launcher.launch_app",
                           return_value=(True, "已启动")) as launch, \
                mock.patch.object(self.api.time, "sleep") as sleep:
            ok, message = self.api._launch_game(
                cfg, wait_deadline=time.time() + 5.0)
        self.assertTrue(ok, message)
        self.assertEqual(has.call_count, 3, "包管理器暂不可用应轮询而非立即判缺失")
        self.assertGreaterEqual(sleep.call_count, 2)
        launch.assert_called_once_with(
            "emulator-5558", "com.tencent.KiHan", timeout=25.0)

    def test_launch_game_missing_package_reports_after_deadline(self):
        target = SimpleNamespace(
            conflict="", family_label="MuMu", index=2,
            usable_serial="emulator-5558")
        cfg = _cfg(**{"串口": ""})
        with mock.patch.object(self.api, "_resolved_target",
                               return_value=target), \
                mock.patch.object(self.api, "_serial_has_game",
                                  return_value=False) as has, \
                mock.patch("backend.runtime.app_launcher.launch_app") as launch:
            ok, message = self.api._launch_game(
                cfg, wait_deadline=time.time() - 1.0)
        self.assertFalse(ok)
        self.assertIn("没有检测到火影", message)
        has.assert_called_once()
        launch.assert_not_called()

    def test_launch_chain_real_game_step_uses_deadline_and_boot_retry(self):
        cfg, target = _target(True, {"127.0.0.1:5559": "device"})
        self.assertTrue(target.adb_online)
        launched = []

        def fake_launch(serial, package, *, timeout=25.0):
            launched.append((serial, package, timeout))
            return True, "已启动 com.tencent.KiHan"

        class _Controller:
            def describe(self):
                return "mumu 实例 2"

            def start(self):
                raise AssertionError("在线实例不应重复启动")

        with mock.patch.object(self.api.config_service, "get_config",
                               return_value=cfg), \
                mock.patch.object(self.api, "_resolved_target",
                                  return_value=target), \
                mock.patch.object(self.api, "_serial_has_game",
                                  side_effect=[False, True]) as has, \
                mock.patch("backend.runtime.app_launcher.launch_app",
                           side_effect=fake_launch), \
                mock.patch("backend.services.emulator_control."
                           "EmulatorController.from_config",
                           return_value=_Controller()), \
                mock.patch.object(self.api.time, "sleep"), \
                mock.patch.object(self.api, "LAUNCH_WAIT_DEVICE_SECONDS", 5.0):
            self.api._run_launch_chain("Config_4")
        snap = self.api._launch_snapshot("Config_4")
        self.assertEqual(snap["phase"], "done")
        self.assertTrue(snap["ok"])
        self.assertEqual(has.call_count, 2)
        self.assertEqual(launched,
                         [("127.0.0.1:5559", "com.tencent.KiHan", 25.0)])


class LaunchChainActualListenerTest(unittest.TestCase):
    def setUp(self):
        from backend.api import device as device_api
        self.api = device_api
        self.api._LAUNCH_STATE.clear()
        self.api._LAUNCH_THREADS.clear()

    def tearDown(self):
        self.api._LAUNCH_STATE.clear()
        self.api._LAUNCH_THREADS.clear()

    def test_stopped_target_starts_before_actual_listener_is_resolved(self):
        """启动阶段不检查预期串口：LD3 占着 5560 时仍先启动 MuMu3，按实际 +1 端口解析。"""
        from backend.core.emulator_env import KIND_LD

        cfg = _cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 3, "串口": "emulator-5560"})
        ld_binding = EmulatorBinding(KIND_LD, 3, "emulator-5560", pid=100, port=5561)
        before = resolve_target_from_facts(
            cfg, [ld_binding], {"emulator-5560": "device"})
        self.assertEqual(before.conflict, "")
        self.assertFalse(before.running)
        after = resolve_target_from_facts(
            cfg,
            [ld_binding, EmulatorBinding(KIND_MUMU, 3, "emulator-5561",
                                         pid=200, port=5562)],
            {"emulator-5561": "offline", "127.0.0.1:5562": "device"})
        self.assertEqual(after.conflict, "")
        self.assertEqual(after.actual_serial, "emulator-5561")

        state = {"started": False}
        launched = []

        class _Controller:
            def describe(self):
                return "mumu 实例 3"

            def start(self):
                state["started"] = True
                return True, "已启动"

        def fake_game(_c, serial=""):
            launched.append(serial)
            return True, "已启动火影"

        with mock.patch.object(self.api.config_service, "get_config",
                               return_value=cfg), \
                mock.patch.object(self.api, "_resolved_target",
                                  side_effect=lambda _c: (
                                      after if state["started"] else before)), \
                mock.patch.object(self.api, "_launch_game", side_effect=fake_game), \
                mock.patch("backend.services.emulator_control."
                           "EmulatorController.from_config",
                           return_value=_Controller()), \
                mock.patch.object(self.api, "_invalidate_authority"), \
                mock.patch.object(self.api, "LAUNCH_WAIT_DEVICE_SECONDS", 1.0):
            self.api._run_launch_chain("Config_4")
        snap = self.api._launch_snapshot("Config_4")
        self.assertEqual(snap["phase"], "done", snap)
        self.assertTrue(snap["ok"])
        self.assertEqual(launched, ["127.0.0.1:5562"],
                         "启动火影应使用实际监听端口对应的在线 ADB 别名")

    def test_real_same_port_conflict_after_start_blocks_game(self):
        """两实例真实同时监听 5561（0.0.0.0 与 127.0.0.1 重叠）才在启动后阻断。"""
        from backend.core.emulator_env import KIND_LD

        cfg = _cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 3, "串口": ""})
        ld_binding = EmulatorBinding(KIND_LD, 3, "emulator-5560", pid=100, port=5561)
        before = resolve_target_from_facts(cfg, [ld_binding], {})
        after = resolve_target_from_facts(
            cfg,
            [ld_binding, EmulatorBinding(KIND_MUMU, 3, "emulator-5560",
                                         pid=200, port=5561)],
            {"emulator-5560": "device"})
        self.assertTrue(after.conflict)
        state = {"started": False}
        launched = []

        class _Controller:
            def describe(self):
                return "mumu 实例 3"

            def start(self):
                state["started"] = True
                return True, "已启动"

        with mock.patch.object(self.api.config_service, "get_config",
                               return_value=cfg), \
                mock.patch.object(self.api, "_resolved_target",
                                  side_effect=lambda _c: (
                                      after if state["started"] else before)), \
                mock.patch.object(self.api, "_launch_game",
                                  side_effect=lambda *a, **k: (
                                      launched.append(a) or (True, "ok"))), \
                mock.patch("backend.services.emulator_control."
                           "EmulatorController.from_config",
                           return_value=_Controller()), \
                mock.patch.object(self.api, "_invalidate_authority"), \
                mock.patch.object(self.api, "LAUNCH_WAIT_DEVICE_SECONDS", 1.0):
            self.api._run_launch_chain("Config_4")
        snap = self.api._launch_snapshot("Config_4")
        self.assertEqual(snap["phase"], "error")
        self.assertIn("同时被", snap["message"])
        self.assertEqual(launched, [], "真实监听端口冲突后不得启动游戏/发送控制")

    def test_same_index_ld_and_mumu_dynamic_endpoints_coexist(self):
        """LD3 已在运行，再启动同索引 MuMu3：LD 127.0.0.2:5561，
        MuMu 127.0.0.1:16480；即使 ADB 自动出现 emulator-5560 也不得串线。"""
        from backend.core.emulator_env import KIND_LD

        cfg = _cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 3, "串口": ""})
        ld_binding = EmulatorBinding(KIND_LD, 3, "127.0.0.2:5561",
                                     pid=100, port=5561)
        mumu_binding = EmulatorBinding(KIND_MUMU, 3, "127.0.0.1:16480",
                                       pid=200, port=16480)
        before = resolve_target_from_facts(
            cfg, [ld_binding],
            {"127.0.0.2:5561": "device", "emulator-5560": "offline"})
        self.assertEqual(before.conflict, "")
        self.assertFalse(before.running)
        states = {
            "127.0.0.2:5561": "device",
            "127.0.0.1:16480": "device",
            "emulator-5560": "device",  # ADB 可能把 MuMu legacy 识别为此别名
        }
        after = resolve_target_from_facts(cfg, [ld_binding, mumu_binding], states)
        self.assertEqual(after.conflict, "")
        self.assertEqual(after.actual_serial, "127.0.0.1:16480")
        self.assertEqual(after.online_serial, "127.0.0.1:16480")
        self.assertTrue(after.adb_online)
        # LD 目标仍只解析到自己的稳定端点，不会误用同名 emulator-5560
        ld_target = resolve_target_from_facts(
            _cfg(**{"模拟器类型": 1, "截图模式": 4, "雷电实例索引": 3, "串口": ""}),
            [ld_binding, mumu_binding], states)
        self.assertEqual(ld_target.actual_serial, "127.0.0.2:5561")
        self.assertEqual(ld_target.online_serial, "127.0.0.2:5561")
        self.assertEqual(ld_target.conflict, "")

        state = {"started": False}
        launched = []

        class _Controller:
            def describe(self):
                return "mumu 实例 3"

            def start(self):
                state["started"] = True
                return True, "已启动"

        def fake_game(_c, serial=""):
            launched.append(serial)
            return True, "已启动火影"

        with mock.patch.object(self.api.config_service, "get_config",
                               return_value=cfg), \
                mock.patch.object(self.api, "_resolved_target",
                                  side_effect=lambda _c: (
                                      after if state["started"] else before)), \
                mock.patch.object(self.api, "_launch_game", side_effect=fake_game), \
                mock.patch("backend.services.emulator_control."
                           "EmulatorController.from_config",
                           return_value=_Controller()), \
                mock.patch.object(self.api, "_invalidate_authority"), \
                mock.patch.object(self.api, "LAUNCH_WAIT_DEVICE_SECONDS", 1.0):
            self.api._run_launch_chain("Config_4")
        snap = self.api._launch_snapshot("Config_4")
        self.assertEqual(snap["phase"], "done", snap)
        self.assertEqual(launched, ["127.0.0.1:16480"],
                         "同索引运行时火影必须通过 MuMu 自己的动态 ADB 端点启动")


if __name__ == "__main__":
    unittest.main(verbosity=2)
