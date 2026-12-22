# -*- coding: utf-8 -*-
"""P3 回归：M-01 DroidCast、M-02 adb_keeper、M-04 +1 归属、M-05 稳定控制身份、
M-07 控制器缓存失效、M-06 受限回退、L-07 旧 MuMu 文本解析与 M-15 hidden helper。"""
from __future__ import annotations

import ast
import logging
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _factories import bare_new  # noqa: E402

from backend.core.emulator_env import KIND_LD, KIND_MUMU, MumuInstanceInfo  # noqa: E402
from backend.core.emulator_ports import EmulatorBinding, manager_instances  # noqa: E402
from backend.core.serial_authority import (  # noqa: E402
    SerialAuthority, reset_serial_authority,
)


class _Cfg:
    def __init__(self, **values):
        self._d = dict(values)

    def get_config(self, key, default=None):
        return self._d.get(key, default)


class RuntimePlusOneAuthorityTest(unittest.TestCase):
    def tearDown(self):
        reset_serial_authority()

    def _authority(self, states, bindings=None):
        return SerialAuthority(
            process_probe=lambda: list(bindings or []),
            manager_probe=lambda: [],
            adb_probe=lambda: dict(states),
        )

    def _mini_serial(self, authority, cfg, current):
        from backend.core.legacy.Control.MiniTouch import MiniTouch
        obj = bare_new(MiniTouch)
        obj.config = cfg
        obj.serial = current
        obj._authority = authority
        obj.logger = logging.getLogger("verify.p3.minitouch")
        return obj._current_online_serial()

    def test_plus_one_self_heal_shared_by_authority_minitouch_residue(self):
        from backend.core.legacy.Control import touch_residue
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3, "MuMu实例索引": 1,
                      "串口": "127.0.0.1:16384"})
        authority = self._authority({"127.0.0.1:16385": "device"})
        reset_serial_authority(authority)
        res = authority.resolve_runtime(cfg, "127.0.0.1:16384")
        self.assertEqual(res.serial, "127.0.0.1:16385")
        self.assertTrue(res.changed)
        self.assertIn("自动修正", res.note)
        self.assertIn("MuMu", res.note)
        self.assertEqual(
            touch_residue._resolve_active_serial("127.0.0.1:16384", config=cfg),
            "127.0.0.1:16385")
        self.assertEqual(
            self._mini_serial(authority, cfg, "127.0.0.1:16384"),
            "127.0.0.1:16385")

    def test_plus_one_candidate_owned_by_other_instance_is_rejected(self):
        from backend.core.legacy.Control import touch_residue
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3, "MuMu实例索引": 1,
                      "串口": "127.0.0.1:16384"})
        bindings = [EmulatorBinding(KIND_MUMU, 0, "127.0.0.1:16385",
                                    pid=1, port=16384, source="process")]
        authority = self._authority({"127.0.0.1:16385": "device"}, bindings)
        reset_serial_authority(authority)
        res = authority.resolve_runtime(cfg, "127.0.0.1:16384")
        self.assertEqual(res.serial, "127.0.0.1:16384",
                         "属于其他实例的 +1 候选绝不能采用")
        self.assertFalse(res.changed)
        self.assertIn("拒绝", res.note)
        self.assertEqual(
            touch_residue._resolve_active_serial("127.0.0.1:16384", config=cfg),
            "127.0.0.1:16384")
        self.assertEqual(
            self._mini_serial(authority, cfg, "127.0.0.1:16384"),
            "127.0.0.1:16384")

    def test_plus_one_candidate_must_match_target_binding_device(self):
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3, "MuMu实例索引": 1, "串口": ""})
        bindings = [EmulatorBinding(KIND_MUMU, 1, "emulator-5560",
                                    pid=2, port=5560, source="process")]
        authority = self._authority({"127.0.0.1:16385": "device"}, bindings)
        reset_serial_authority(authority)
        res = authority.resolve_runtime(cfg, "127.0.0.1:16384")
        self.assertNotEqual(res.serial, "127.0.0.1:16385",
                            "已有实例绑定时候选必须与绑定串口同设备")

    def test_current_online_kept_and_ld_note_does_not_claim_mumu(self):
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4, "雷电实例索引": 1,
                      "串口": "127.0.0.1:16384"})
        authority = self._authority({"127.0.0.1:16385": "device"})
        reset_serial_authority(authority)
        res = authority.resolve_runtime(cfg, "127.0.0.1:16385")
        self.assertEqual(res.serial, "127.0.0.1:16385", "当前在线不来回切换")
        self.assertFalse(res.changed)
        res2 = authority.resolve_runtime(cfg, "127.0.0.1:16384")
        self.assertEqual(res2.serial, "127.0.0.1:16385")
        self.assertNotIn("MuMu", res2.note, "雷电的自动修正文案不得误报 MuMu")


class StableControlIdentityTest(unittest.TestCase):
    def tearDown(self):
        from backend.core.legacy.Control.clicker_engine import shutdown_all_clickers
        shutdown_all_clickers()
        from backend.core.legacy.Control import touch_residue
        touch_residue._pending_serials.clear()
        touch_residue._last_pending_clean_at.clear()

    def test_engine_registry_stable_across_control_serial_alias_switch(self):
        from backend.core.legacy.Control.clicker_engine import (
            _engines, get_click_engine, shutdown_device_clickers,
        )
        cfg = _Cfg()
        cfg.config_path = SimpleNamespace(stem="Config_P3Stable")

        class _Control:
            def __init__(self, serial):
                self.serial = serial
                self.ready = True

        control = _Control("emulator-5556")
        manager = SimpleNamespace(get_current_control=lambda: control,
                                  replace_current_control=lambda c: None)
        device = SimpleNamespace(serial="emulator-5556", config=cfg,
                                 control_manager=manager)
        engine = get_click_engine(device, "emulator-5556", config=cfg)
        self.assertEqual(engine.identity_key, "config:Config_P3Stable")
        control.serial = "127.0.0.1:5557"
        device.serial = "127.0.0.1:5557"
        same = get_click_engine(device, "127.0.0.1:5557", config=cfg)
        self.assertIs(same, engine, "别名切换后仍命中原稳定引擎")
        self.assertEqual(engine.serial, "127.0.0.1:5557")
        from backend.core.legacy.Clicker import Clicker
        clicker = Clicker(SimpleNamespace(config=cfg, device=device), None)
        self.assertEqual(clicker.device_serial, "127.0.0.1:5557",
                         "Clicker 不再使用构造时缓存的旧串口")
        control.serial = "emulator-5556"
        self.assertEqual(clicker.device_serial, "emulator-5556")
        shutdown_device_clickers("127.0.0.1:5557", device=device, config=cfg)
        self.assertNotIn("config:Config_P3Stable", _engines)
        self.assertFalse(engine.alive)

    def test_pending_cleanup_uses_stable_config_and_alias_keys(self):
        from backend.core.legacy.Control import touch_residue
        cfg = _Cfg()
        cfg.config_path = SimpleNamespace(stem="Config_P3Pending")
        self.assertTrue(touch_residue.mark_pending_cleanup(
            "emulator-5560", config=cfg))
        self.assertIn("config:Config_P3Pending", touch_residue._pending_serials)
        self.assertTrue(touch_residue.has_pending_cleanup(
            "127.0.0.1:5561", config=cfg))
        self.assertFalse(touch_residue.mark_pending_cleanup(
            "127.0.0.1:5561", config=cfg))
        with mock.patch.object(touch_residue, "clean_stale_contacts",
                               return_value=True) as cleaner:
            self.assertTrue(touch_residue.flush_pending_cleanup(
                "127.0.0.1:5561", config=cfg))
        cleaner.assert_called_once()
        self.assertFalse(touch_residue.has_pending_cleanup(
            "emulator-5560", config=cfg))
        # 无 config 时按别名规范键合并同一设备
        self.assertTrue(touch_residue.mark_pending_cleanup("emulator-5560"))
        self.assertTrue(touch_residue.has_pending_cleanup("127.0.0.1:5561"))


class AdbKeeperHardeningTest(unittest.TestCase):
    def setUp(self):
        from backend.runtime import adb_keeper
        self.keeper = adb_keeper
        adb_keeper.reset_for_tests()
        self.addCleanup(adb_keeper.reset_for_tests)

    @staticmethod
    def _cp(args, rc=0, out="", err=""):
        return subprocess.CompletedProcess(list(args), rc, out, err)

    def test_offline_device_connect_then_online_and_all_offline_not_warmed(self):
        calls = []
        connected = {"on": False}

        def fake_run(*args, timeout):
            calls.append(args)
            if args[0] == "start-server":
                return self._cp(args)
            if args[0] == "devices":
                if connected["on"]:
                    return self._cp(args, 0,
                                    "List of devices attached\n"
                                    "emulator-5560\tdevice\n")
                return self._cp(args, 0,
                                "List of devices attached\n"
                                "emulator-5560\toffline\n")
            if args[0] == "connect":
                connected["on"] = True
                return self._cp(args, 0, "connected")
            return self._cp(args)

        with mock.patch.object(self.keeper, "_run_adb", side_effect=fake_run), \
                mock.patch.object(self.keeper, "adb_server_listening", return_value=False), \
                mock.patch.object(self.keeper, "collect_config_serials",
                                  return_value=["127.0.0.1:5555"]):
            self.assertTrue(self.keeper.warm_up(wait_first_device=1.0))
        self.assertIn(("connect", "127.0.0.1:5555"), calls)
        snap = self.keeper.snapshot()
        self.assertTrue(snap["warmed"])
        self.assertEqual(snap["devices"], ["emulator-5560"])
        self.assertEqual(snap["error"], "")

        self.keeper.reset_for_tests()

        def always_offline(*args, timeout):
            calls.append(args)
            if args[0] == "devices":
                return self._cp(args, 0,
                                "List of devices attached\n"
                                "emulator-5560\toffline\n")
            return self._cp(args)

        with mock.patch.object(self.keeper, "_run_adb", side_effect=always_offline), \
                mock.patch.object(self.keeper, "adb_server_listening", return_value=False), \
                mock.patch.object(self.keeper, "collect_config_serials", return_value=[]):
            self.assertFalse(self.keeper.warm_up(wait_first_device=0.1))
        snap2 = self.keeper.snapshot()
        self.assertFalse(snap2["warmed"], "全是 offline 不能把预热标记为成功")
        self.assertIn("device", snap2["error"].lower())

    def test_nonzero_return_codes_fail_start_and_devices(self):
        def fail_start(*args, timeout):
            return self._cp(args, 2, "", "start denied")

        with mock.patch.object(self.keeper, "_run_adb", side_effect=fail_start):
            self.assertFalse(self.keeper.warm_up(wait_first_device=0))
        snap = self.keeper.snapshot()
        self.assertFalse(snap["warmed"])
        self.assertIn("返回码", snap["error"])

        self.keeper.reset_for_tests()
        def fail_devices(*args, timeout):
            if args[0] == "start-server":
                return self._cp(args)
            return self._cp(args, 3, "", "devices denied")

        with mock.patch.object(self.keeper, "_run_adb", side_effect=fail_devices):
            self.assertFalse(self.keeper.warm_up(wait_first_device=0))
        snap2 = self.keeper.snapshot()
        self.assertFalse(snap2["warmed"])
        self.assertIn("返回码 3", snap2["error"])

    def test_collect_config_serials_uses_config_service(self):
        svc = SimpleNamespace(
            list_configs=lambda: [{"id": "Config_1"}, {"id": "Config_2"}],
            get_config=lambda cid: SimpleNamespace(
                get_config=lambda key, default=None: (
                    "127.0.0.1:5555" if cid == "Config_1" else "emulator-5556")),
        )
        with mock.patch("backend.services.config_service.get_config_service",
                        return_value=svc):
            self.assertEqual(self.keeper.collect_config_serials(),
                             ["127.0.0.1:5555"])
        src = (ROOT / "backend" / "runtime" / "adb_keeper.py").read_text(encoding="utf-8")
        self.assertNotIn('get_real_path("config")', src)


class DroidCastAndProcessHelperTest(unittest.TestCase):
    def _screen(self, serial="emulator-5560"):
        from backend.core.legacy.Screen.DroidCastRaw import DroidCastRaw
        screen = bare_new(DroidCastRaw)
        screen.serial = serial
        screen.adb_command = ["adb"]
        screen.device_port = 8080
        screen.pc_port = 53516
        screen._ready = False
        screen.init_error = ""
        screen.logger = logging.getLogger("verify.p3.droidcast")
        screen.STARTUP_DELAY_SECONDS = 0
        return screen

    def test_identify_uses_authority_not_adb_devices(self):
        from backend.core.legacy.Screen.DroidCastRaw import DroidCastRaw
        screen = self._screen(serial="")
        authority = SerialAuthority(
            process_probe=lambda: [], manager_probe=lambda: [],
            adb_probe=lambda: {"emulator-5560": "device"})
        reset_serial_authority(authority)
        self.addCleanup(reset_serial_authority)
        with mock.patch("backend.core.legacy.Screen.DroidCastRaw.xp.run_hidden") as runner:
            screen._identify_device()
            runner.assert_not_called()
        self.assertEqual(screen.serial, "emulator-5560")
        screen.serial = ""
        reset_serial_authority(SerialAuthority(
            process_probe=lambda: [], manager_probe=lambda: [],
            adb_probe=lambda: {"emulator-5560": "device", "emulator-5556": "device"}))
        with self.assertRaises(DroidCastRaw.DeviceConnect):
            screen._identify_device()
        reset_serial_authority(SerialAuthority(
            process_probe=lambda: [], manager_probe=lambda: [], adb_probe=lambda: {}))
        with self.assertRaises(DroidCastRaw.DeviceConnect):
            screen._identify_device()

    def test_init_state_only_ready_after_service_and_forward(self):
        from backend.core.legacy.Screen.DroidCastRaw import DroidCastRaw
        order = []
        screen = self._screen()
        screen._cleanup_ports = lambda: order.append("cleanup")
        screen._identify_device = lambda: order.append("identify")
        screen._push_apk = lambda: order.append("push")
        screen._start_droidcastraw_service = lambda: order.append("service")
        screen._forward_port = lambda: order.append("forward")
        screen.init()
        self.assertTrue(screen.ready)
        self.assertLess(order.index("service"), order.index("forward"))
        self.assertEqual(order, ["cleanup", "identify", "push", "service", "forward"])

        def fail_service():
            order.append("service-fail")
            raise DroidCastRaw.StartService("startup rc=1")

        screen2 = self._screen()
        screen2._cleanup_ports = lambda: None
        screen2._identify_device = lambda: None
        screen2._push_apk = lambda: None
        screen2._start_droidcastraw_service = fail_service
        screen2._forward_port = lambda: order.append("must-not-forward")
        screen2.init()
        self.assertFalse(screen2.ready)
        self.assertIn("startup rc=1", screen2.init_error)
        self.assertNotIn("must-not-forward", order)
        screen3 = self._screen()
        screen3._cleanup_ports = lambda: None
        screen3._identify_device = lambda: None
        screen3._push_apk = lambda: None
        screen3._start_droidcastraw_service = lambda: None

        def bad_forward():
            raise DroidCastRaw.ForwardPort("forward denied")

        screen3._forward_port = bad_forward
        screen3.init()
        self.assertFalse(screen3.ready)
        self.assertIn("forward denied", screen3.init_error)

    def test_start_service_hidden_helper_with_serial_and_returncode(self):
        from backend.core.legacy.Screen.DroidCastRaw import DroidCastRaw
        screen = self._screen()
        calls = []
        results = [
            SimpleNamespace(returncode=0, stdout="", stderr=""),
            SimpleNamespace(returncode=7, stdout="", stderr="service denied"),
        ]

        def fake_run(argv, **kwargs):
            calls.append((list(argv), kwargs))
            return results.pop(0)

        with mock.patch("backend.core.legacy.Screen.DroidCastRaw.xp.run_hidden",
                        side_effect=fake_run):
            with self.assertRaises(DroidCastRaw.StartService):
                screen._start_droidcastraw_service()
        self.assertEqual(len(calls), 2)
        argv = calls[1][0]
        self.assertEqual(argv[:3], ["adb", "-s", "emulator-5560"])
        self.assertIn("ink.mol.droidcast_raw.Main", argv)
        self.assertFalse(screen.ready)
        self.assertNotIn("creationflags", calls[0][1])

    def test_p3_process_modules_have_no_direct_subprocess_calls(self):
        rels = [
            "backend/core/legacy/Screen/DroidCastRaw.py",
            "backend/runtime/adb_keeper.py",
            "backend/core/legacy/Control/disconnect_evidence.py",
            "backend/core/legacy/Screen/__init__.py",
            "backend/core/legacy/Screen/MuMu.py",
            "backend/core/emulator_env.py",
            "backend/core/emulator_ports.py",
            "backend/services/emulator_control.py",
        ]
        bad = []
        for rel in rels:
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if (isinstance(func, ast.Attribute)
                        and isinstance(func.value, ast.Name)
                        and func.value.id == "subprocess"
                        and func.attr in ("run", "Popen", "call", "check_output",
                                          "check_call")):
                    bad.append((rel, node.lineno, func.attr))
        self.assertEqual(bad, [], f"P3 模块仍直接调用 subprocess: {bad}")


class ControllerRecoveryAndMumuParseTest(unittest.TestCase):
    def test_controller_success_invalidates_authority_and_idempotent_start(self):
        from backend.services.emulator_control import EmulatorController, EmulatorTarget
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "ldconsole.exe"
            exe.write_bytes(b"")
            ctl = EmulatorController(EmulatorTarget(KIND_LD, exe, 2, "emulator-5556", td))
            fake_authority = mock.Mock()
            with mock.patch("backend.core.serial_authority.get_serial_authority",
                            return_value=fake_authority), \
                    mock.patch("backend.services.emulator_control.xp.run_hidden",
                               return_value=SimpleNamespace(returncode=0)):
                ok, _ = ctl.stop()
            self.assertTrue(ok)
            fake_authority.invalidate.assert_called_once()
            self.assertEqual(fake_authority.invalidate.call_args.args[0], "all")
            fake_authority.reset_mock()
            with mock.patch("backend.core.serial_authority.get_serial_authority",
                            return_value=fake_authority), \
                    mock.patch("backend.services.emulator_control.xp.run_hidden",
                               return_value=SimpleNamespace(
                                   returncode=1, stdout="", stderr="already running")):
                ok2, message = ctl.start()
            self.assertTrue(ok2, "幂等 start 已运行应为成功")
            self.assertIn("已在运行", message)
            fake_authority.invalidate.assert_called_once()

    def test_limited_adb_reboot_checks_returncode_and_timeout(self):
        from backend.services.scheduler.recovery_state import RecoveryStateMachine
        machine = bare_new(RecoveryStateMachine)
        with mock.patch("xuan_process.run_hidden",
                        return_value=SimpleNamespace(returncode=0, stdout="", stderr="")):
            ok, detail = machine._limited_adb_reboot("emulator-5560")
        self.assertTrue(ok, detail)
        with mock.patch("xuan_process.run_hidden",
                        return_value=SimpleNamespace(returncode=5, stdout="", stderr="denied")):
            ok, detail = machine._limited_adb_reboot("emulator-5560")
        self.assertFalse(ok)
        self.assertIn("denied", detail)
        with mock.patch("xuan_process.run_hidden",
                        side_effect=subprocess.TimeoutExpired("adb", 10)):
            ok, detail = machine._limited_adb_reboot("emulator-5560")
        self.assertFalse(ok)
        self.assertIn("失败", detail)
        self.assertFalse(machine._limited_adb_reboot("")[0])

    def test_legacy_mumu_text_and_manager_fallback_without_repeat_all(self):
        from backend.core.emulator_env import parse_mumu_instances_output
        old_text = ("0:\nstate=Running\nScreenWidth=1600\nScreenHeight=900\n"
                    "1:\nstate=Ready\nScreenWidth=1920\nScreenHeight=1080\n")
        parsed = parse_mumu_instances_output(old_text)
        self.assertEqual(set(parsed), {0, 1})
        self.assertTrue(parsed[0].running)
        self.assertEqual(parsed[0].resolution, (1600, 900))
        self.assertFalse(parsed[1].running)
        self.assertEqual(parsed[1].resolution, (1920, 1080))
        json_text = ('{"0": {"is_android_started": false}, '
                     '"1": {"is_android_started": true, "ScreenWidth": 1600, '
                     '"ScreenHeight": 900}}')
        parsed_json = parse_mumu_instances_output(json_text)
        self.assertTrue(parsed_json[1].running)
        self.assertFalse(parsed_json[0].running)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manager = root / "MuMuPlayer" / "shell" / "MuMuManager.exe"
            manager.parent.mkdir(parents=True)
            manager.write_bytes(b"")
            (root / "MuMuPlayer" / "vms" / "3").mkdir(parents=True)
            info = MumuInstanceInfo(running=True, resolution=(1600, 900))
            with mock.patch("backend.core.emulator_env.find_mumu_manager",
                            return_value=manager), \
                    mock.patch("backend.core.emulator_env.probe_mumu_instances",
                               return_value={}) as all_probe, \
                    mock.patch("backend.core.emulator_env.probe_mumu_instance",
                               return_value=info) as one_probe, \
                    mock.patch("backend.core.emulator_ports.discover_process_bindings",
                               return_value=[]):
                mumu, _ld = manager_instances()
            self.assertEqual(mumu, {3: info})
            all_probe.assert_called_once()
            one_probe.assert_called_once_with(manager, 3)

    def test_screen_mumu_state_uses_shared_probe_parser(self):
        from backend.core.legacy.Screen.MuMu import MuMu
        screen = bare_new(MuMu)
        screen.config = _Cfg(**{"MuMu安装路径": "C:/mumu", "MuMu实例索引": 2})
        screen.logger = logging.getLogger("verify.p3.mumu")
        screen._ready = False
        screen.mumu_handle = 0
        screen.inited = False
        screen.disconnect_func = lambda _handle: None
        screen._manager_path = lambda: "C:/mumu/MuMuManager.exe"
        with mock.patch("backend.core.emulator_env.probe_mumu_instance",
                        return_value=MumuInstanceInfo(running=True,
                                                      resolution=(1600, 900))) as probe:
            state = screen.emulator_state()
        probe.assert_called_once_with("C:/mumu/MuMuManager.exe", 2, timeout=30)
        self.assertTrue(state.supported)
        self.assertTrue(state.present)
        self.assertTrue(state.booted)
        self.assertTrue(state.window_ready)
        self.assertIn("1600x900", state.detail)


if __name__ == "__main__":
    unittest.main(verbosity=2)
