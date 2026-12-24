# -*- coding: utf-8 -*-
"""实际监听端口串口身份解析回归（2026-12-23 清除旧 expected/manager 归属模型）。

覆盖：
- 只认“已识别 VM 进程 + 实际 LISTEN 端口”，无端口/管理器运行不是串口事实；
- 索引不再推算 expected serial；LD/MuMu 旧手动串口值被忽略且不产生冲突；
- 实际监听端口别名在线状态只用于 ADB 可操作性，不改变实际串口来源；
- 只有真实端口重复/多候选/配置类型冲突才阻断；
- “其他/手动模式”仍使用显式配置串口。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.emulator_env import KIND_LD, KIND_MUMU, KIND_OTHER  # noqa: E402
from backend.core.emulator_ports import (  # noqa: E402
    EmulatorBinding, _process_bindings, discover_ld_manager_bindings,
    discover_process_bindings, online_alias, resolve_target_from_facts,
)
from backend.core import emulator_ports  # noqa: E402


class _Cfg:
    def __init__(self, **values):
        self.values = values

    def get_config(self, key, default=None):
        return self.values.get(key, default)


class _Conn:
    def __init__(self, pid, port, *, status="LISTEN", ip="127.0.0.1"):
        self.status = status
        self.pid = pid
        self.laddr = type("L", (), {"port": port, "ip": ip})()


class ProcessFactsTest(unittest.TestCase):
    def test_confirmed_binding_requires_process_and_real_listener(self):
        procs = [
            {"pid": 100, "name": "MuMuNxDevice.exe",
             "cmdline": ["MuMuNxDevice.exe", "-v", "3", "--vm",
                         "MuMuPlayer-15.0", "-3"]},
            {"pid": 200, "name": "dnplayer.exe",
             "cmdline": ["dnplayer.exe", "index=3|"]},
        ]
        conns = [
            _Conn(100, 5562, ip="127.0.0.1"),
            _Conn(200, 2222),                  # 播放器非 ADB 端口：不生成绑定
        ]
        bindings = _process_bindings(procs, conns)
        self.assertEqual(len(bindings), 1)
        binding = bindings[0]
        self.assertEqual((binding.family, binding.index, binding.serial,
                          binding.pid, binding.port, binding.source),
                         (KIND_MUMU, 3, "emulator-5561", 100, 5562, "process"))
        self.assertTrue(binding.confirmed_serial)

    def test_mumu_with_dynamic_ports_but_missing_manager_hint_waits_not_legacy(self):
        """新版 MuMu 同时有动态服务端口时，管理器提示未就绪不能回退 legacy 5561。"""
        procs = [{"pid": 100, "name": "MuMuNxDevice.exe",
                  "cmdline": ["MuMuNxDevice.exe", "-v", "3", "--vm",
                              "MuMuPlayer-15.0", "-3"]}]
        conns = [_Conn(100, 5561, ip="127.0.0.1"),
                 _Conn(100, 16480, ip="127.0.0.1")]
        self.assertEqual(_process_bindings(procs, conns), [])
        # 管理器已声明 adb_port 但仍为 0：同样坚持等待，不采用 legacy
        self.assertEqual(_process_bindings(procs, conns, {3: ("", 0)}), [])

    def test_no_listener_produces_no_binding_not_expected_serial(self):
        procs = [
            {"pid": 100, "name": "MuMuNxDevice.exe",
             "cmdline": ["MuMuNxDevice.exe", "-v", "3", "--vm",
                         "MuMuPlayer-15.0", "-3"]},
        ]
        self.assertEqual(_process_bindings(procs, []), [])
        self.assertEqual(_process_bindings(procs, [_Conn(100, 16480)]), [])

    def test_ld_uses_headless_listener_and_ignores_player_without_port(self):
        procs = [
            {"pid": 100, "name": "dnplayer.exe",
             "cmdline": ["dnplayer.exe", "index=3|"]},
            {"pid": 101, "name": "Ld9BoxHeadless.exe",
             "cmdline": ["Ld9BoxHeadless.exe", "--comment", "leidian3",
                         "--startvm", "x"]},
        ]
        bindings = _process_bindings(procs, [_Conn(101, 5561, ip="0.0.0.0"),
                                             _Conn(101, 2222, ip="0.0.0.0")])
        self.assertEqual([(b.family, b.index, b.serial, b.port) for b in bindings],
                         [(KIND_LD, 3, "127.0.0.2:5561", 5561)])

    def test_mumu_dynamic_adb_port_from_manager_hint_and_real_listener(self):
        """MuMu 12 Android15：manager 报 adb_port=16480 且进程真实 LISTEN 时
        只绑定 127.0.0.1:16480，不把 legacy 5561 当 MuMu 的 ADB 入口。"""
        procs = [{"pid": 100, "name": "MuMuNxDevice.exe",
                  "cmdline": ["MuMuNxDevice.exe", "-v", "3", "--vm",
                              "MuMuPlayer-15.0", "-3"]}]
        conns = [_Conn(100, 5561, ip="127.0.0.1"),
                 _Conn(100, 7555, ip="127.0.0.1"),
                 _Conn(100, 16480, ip="127.0.0.1")]
        bindings = _process_bindings(procs, conns, {3: ("127.0.0.1", 16480)})
        self.assertEqual(
            [(b.family, b.index, b.serial, b.port) for b in bindings],
            [(KIND_MUMU, 3, "127.0.0.1:16480", 16480)])
        # 管理器说有 16480 但进程没有真实 LISTEN 它：不能生成合成绑定
        self.assertEqual(
            _process_bindings(procs, [_Conn(100, 5561, ip="127.0.0.1")],
                              {3: ("127.0.0.1", 16480)}), [])

    def test_ld_specific_loopback_still_maps_emulator_serial(self):
        procs = [{"pid": 101, "name": "Ld9BoxHeadless.exe",
                  "cmdline": ["Ld9BoxHeadless.exe", "--comment", "leidian3"]}]
        bindings = _process_bindings(procs, [_Conn(101, 5561, ip="127.0.0.1")])
        self.assertEqual([(b.serial, b.port) for b in bindings],
                         [("emulator-5560", 5561)])

    def test_non_listen_connection_is_ignored(self):
        procs = [{"pid": 100, "name": "MuMuNxDevice.exe",
                  "cmdline": ["MuMuNxDevice.exe", "-v", "3"]}]
        self.assertEqual(
            _process_bindings(procs, [_Conn(100, 5561, status="ESTABLISHED")]), [])

    def test_expected_serial_api_is_gone(self):
        self.assertFalse(hasattr(emulator_ports, "expected_serial"))
        self.assertFalse(hasattr(emulator_ports, "manager_bindings"))
        self.assertFalse(hasattr(emulator_ports, "discover_bindings"))

    def test_discover_process_bindings_uses_real_psutil_shape(self):
        # 只验证入口返回确认绑定列表；不启动/不依赖真实模拟器。
        bindings = discover_process_bindings(processes=[], connections=[])
        self.assertEqual(bindings, [])

    def test_ld_manager_pid_fallback_still_requires_real_listener(self):
        from backend.core.emulator_env import parse_ld_list2

        instances = parse_ld_list2(
            "0,雷电模拟器,1,1,1,57556,57028,1600,900,240\n"
            "1,已停止,0,0,0,0,0,1600,900,240\n")
        self.assertEqual(instances[0].process_ids, (57556, 57028))
        self.assertEqual(instances[1].process_ids, ())
        conns = [
            _Conn(57028, 5555, ip="0.0.0.0"),
            _Conn(57028, 2222, ip="0.0.0.0"),     # 播放器服务端口不是 ADB
            _Conn(57556, 12345, ip="0.0.0.0"),    # 非模拟器端口不采用
        ]
        bindings = discover_ld_manager_bindings(
            "", instances=instances, connections=conns)
        self.assertEqual(
            [(b.family, b.index, b.serial, b.pid, b.port) for b in bindings],
            [(KIND_LD, 0, "127.0.0.2:5555", 57028, 5555)])
        self.assertEqual(discover_ld_manager_bindings(
            "", instances=instances, connections=[]), [])
        self.assertEqual(discover_ld_manager_bindings(
            "", instances=instances,
            connections=[_Conn(57556, 12345, ip="0.0.0.0")]), [])

    def test_ld14_headless_name_variant_is_recognized(self):
        procs = [{"pid": 101, "name": "Ld14BoxHeadless.exe",
                  "cmdline": ["Ld14BoxHeadless.exe", "--comment", "leidian0"]}]
        bindings = _process_bindings(
            procs, [_Conn(101, 5555, ip="0.0.0.0")])
        self.assertEqual(
            [(b.family, b.index, b.serial, b.port) for b in bindings],
            [(KIND_LD, 0, "127.0.0.2:5555", 5555)])

    def test_ld14_vboxnetnat_listener_maps_to_instance_by_network_name(self):
        """真机 LD14：5555 由 VBoxNetNAT.exe --network LdNatNetwork0 监听。"""
        procs = [
            {"pid": 22088, "name": "dnplayer.exe",
             "cmdline": [r"D:\leidian\LDPlayer14\dnplayer.exe"]},
            {"pid": 17224, "name": "Ld9BoxHeadless.exe",
             "cmdline": ["Ld9BoxHeadless.exe", "--comment", "leidian0",
                         "--startvm", "20160302-aaaa-aaaa-039a-000000000000"]},
            {"pid": 17076, "name": "VBoxNetNAT.exe",
             "cmdline": [r"C:\Program Files\ldplayer9box\VBoxNetNAT.exe",
                         "--network", "LdNatNetwork0",
                         "--trunk-type", "whatever",
                         "--ip-address", "172.16.1.1",
                         "--netmask", "255.255.255.0"]},
        ]
        bindings = _process_bindings(
            procs, [_Conn(17076, 5555, ip="0.0.0.0")])
        self.assertEqual(
            [(b.family, b.index, b.serial, b.pid, b.port) for b in bindings],
            [(KIND_LD, 0, "127.0.0.2:5555", 17076, 5555)])

    def test_vboxnetnat_without_ld_network_name_is_ignored(self):
        procs = [
            {"pid": 17076, "name": "VBoxNetNAT.exe",
             "cmdline": ["VBoxNetNAT.exe", "--network", "NatNetwork",
                         "--trunk-type", "whatever"]},
            {"pid": 17077, "name": "VBoxNetNAT.exe",
             "cmdline": ["VBoxNetNAT.exe", "--network", "LdNatNetwork"]},
        ]
        conns = [_Conn(17076, 5555, ip="0.0.0.0"),
                 _Conn(17077, 5557, ip="0.0.0.0")]
        self.assertEqual(_process_bindings(procs, conns), [])

    def test_vboxnetnat_index_comes_from_network_name_not_port(self):
        procs = [{"pid": 17076, "name": "VBoxNetNAT.exe",
                  "cmdline": ["VBoxNetNAT.exe", "--network",
                              "LdNatNetwork5"]}]
        bindings = _process_bindings(
            procs, [_Conn(17076, 5555, ip="0.0.0.0")])
        self.assertEqual(
            [(b.family, b.index, b.serial, b.pid, b.port) for b in bindings],
            [(KIND_LD, 5, "127.0.0.2:5555", 17076, 5555)])


class ResolveTargetTest(unittest.TestCase):
    def _target(self, cfg, bindings=None, states=None):
        return resolve_target_from_facts(cfg, list(bindings or []),
                                         dict(states or {}))

    def test_running_instance_actual_serial_comes_only_from_listener(self):
        cfg = _Cfg(模拟器类型=2, 截图模式=3, MuMu实例索引=3, 串口="emulator-5554")
        binding = EmulatorBinding(KIND_MUMU, 3, "emulator-5561", pid=100, port=5562)
        target = self._target(cfg, [binding],
                              {"emulator-5561": "offline",
                               "127.0.0.1:5562": "device"})
        self.assertEqual(target.conflict, "")
        self.assertEqual(target.actual_serial, "emulator-5561")
        self.assertTrue(target.running)
        self.assertTrue(target.verified)
        self.assertEqual(target.serial_source, "process")
        self.assertEqual(target.running_source, "process")
        self.assertEqual(target.online_serial, "127.0.0.1:5562")
        self.assertTrue(target.adb_online)
        self.assertFalse(target.manual)
        self.assertEqual(target.usable_serial, "emulator-5561")
        self.assertIn("emulator-5554", target.note)
        self.assertIn("已忽略", target.note)
        self.assertIn("emulator-5561", target.aliases)
        self.assertIn("127.0.0.1:5562", target.aliases)

    def test_old_manual_serial_never_overrides_or_conflicts(self):
        cfg = _Cfg(模拟器类型=1, 截图模式=4, 雷电实例索引=3, 串口="emulator-5556")
        binding = EmulatorBinding(KIND_LD, 3, "emulator-5560", pid=100, port=5561)
        target = self._target(cfg, [binding], {"emulator-5560": "device"})
        self.assertEqual(target.conflict, "")
        self.assertEqual(target.actual_serial, "emulator-5560")
        self.assertFalse(target.manual)
        self.assertIn("emulator-5556", target.note)
        self.assertIn("已忽略", target.note)

    def test_no_listener_is_not_running_and_does_not_fall_back_to_adb_expected(self):
        cfg = _Cfg(模拟器类型=2, 截图模式=3, MuMu实例索引=3, 串口="emulator-5554")
        target = self._target(cfg, [], {"emulator-5554": "device",
                                        "emulator-5560": "device",
                                        "127.0.0.1:5561": "device"})
        self.assertEqual(target.conflict, "")
        self.assertEqual(target.actual_serial, "")
        self.assertEqual(target.online_serial, "")
        self.assertFalse(target.running)
        self.assertFalse(target.adb_online)
        self.assertIn("尚未发现", target.note)
        self.assertIn("已忽略", target.note)

    def test_ld_wildcard_uses_unambiguous_emulator_adb_alias(self):
        """LD14 实际监听 0.0.0.0:5555，ADB 只登记 emulator-5554 时仍能判断在线。"""
        cfg = _Cfg(模拟器类型=1, 截图模式=4, 雷电实例索引=0,
                   串口="emulator-5554")
        binding = EmulatorBinding(
            KIND_LD, 0, "127.0.0.2:5555", pid=200, port=5555)
        target = self._target(cfg, [binding], {"emulator-5554": "device"})
        self.assertEqual(target.actual_serial, "127.0.0.2:5555")
        self.assertEqual(target.online_serial, "emulator-5554")
        self.assertTrue(target.running)
        self.assertTrue(target.adb_online)
        self.assertEqual(target.conflict, "")

    def test_same_index_mumu_blocks_ambiguous_emulator_alias_fallback(self):
        """同索引 MuMu 也可能被 ADB 显示为同端口 emulator 别名：此时只用真实端点。"""
        cfg = _Cfg(模拟器类型=1, 截图模式=4, 雷电实例索引=3, 串口="")
        ld = EmulatorBinding(
            KIND_LD, 3, "127.0.0.2:5561", pid=200, port=5561)
        mumu = EmulatorBinding(
            KIND_MUMU, 3, "127.0.0.1:16480", pid=300, port=16480)
        target = self._target(
            cfg, [ld, mumu], {"emulator-5560": "device"})
        self.assertEqual(target.actual_serial, "127.0.0.2:5561")
        self.assertTrue(target.running)
        self.assertFalse(target.adb_online)
        self.assertEqual(target.online_serial, "")

    def test_ld_and_mumu_same_index_distinct_real_endpoints_coexist(self):
        """同实例索引 LD3 + MuMu3：LD 127.0.0.2:5561、MuMu 127.0.0.1:16480 无冲突。"""
        bindings = [
            EmulatorBinding(KIND_LD, 3, "127.0.0.2:5561", pid=100, port=5561),
            EmulatorBinding(KIND_MUMU, 3, "127.0.0.1:16480", pid=200, port=16480),
        ]
        ld = self._target(
            _Cfg(模拟器类型=1, 截图模式=4, 雷电实例索引=3, 串口=""),
            bindings, {"127.0.0.2:5561": "device",
                       "127.0.0.1:16480": "device",
                       "emulator-5560": "device"})
        mumu = self._target(
            _Cfg(模拟器类型=2, 截图模式=3, MuMu实例索引=3, 串口=""),
            bindings, {"127.0.0.2:5561": "device",
                       "127.0.0.1:16480": "device",
                       "emulator-5560": "device"})
        self.assertEqual((ld.conflict, ld.actual_serial, ld.online_serial),
                         ("", "127.0.0.2:5561", "127.0.0.2:5561"))
        self.assertEqual((mumu.conflict, mumu.actual_serial, mumu.online_serial),
                         ("", "127.0.0.1:16480", "127.0.0.1:16480"))
        self.assertNotEqual(ld.online_serial, mumu.online_serial)

    def test_portless_or_manager_bindings_are_not_facts(self):
        cfg = _Cfg(模拟器类型=2, 截图模式=3, MuMu实例索引=3, 串口="")
        fake_manager = EmulatorBinding(KIND_MUMU, 3, "emulator-5560",
                                       pid=0, port=0, source="manager")
        fake_portless = EmulatorBinding(KIND_MUMU, 3, "emulator-5560",
                                        pid=100, port=0, source="process")
        target = self._target(cfg, [fake_manager, fake_portless],
                              {"emulator-5560": "device"})
        self.assertEqual(target.actual_serial, "")
        self.assertFalse(target.running)
        self.assertEqual(target.conflict, "")

    def test_distinct_actual_ports_for_ld3_and_mumu3_do_not_conflict(self):
        bindings = [
            EmulatorBinding(KIND_LD, 3, "emulator-5560", pid=100, port=5561),
            EmulatorBinding(KIND_MUMU, 3, "emulator-5561", pid=200, port=5562),
        ]
        ld_cfg = _Cfg(模拟器类型=1, 截图模式=4, 雷电实例索引=3, 串口="")
        mumu_cfg = _Cfg(模拟器类型=2, 截图模式=3, MuMu实例索引=3, 串口="")
        ld = self._target(ld_cfg, bindings, {"emulator-5560": "device"})
        mumu = self._target(mumu_cfg, bindings, {"emulator-5561": "device"})
        self.assertEqual((ld.actual_serial, ld.conflict), ("emulator-5560", ""))
        self.assertEqual((mumu.actual_serial, mumu.conflict), ("emulator-5561", ""))
        self.assertNotEqual(ld.actual_serial, mumu.actual_serial)

    def test_same_actual_port_claimed_by_two_live_instances_is_conflict(self):
        bindings = [
            EmulatorBinding(KIND_LD, 3, "emulator-5560", pid=100, port=5561),
            EmulatorBinding(KIND_MUMU, 3, "emulator-5560", pid=200, port=5561),
        ]
        ld_cfg = _Cfg(模拟器类型=1, 截图模式=4, 雷电实例索引=3, 串口="")
        mumu_cfg = _Cfg(模拟器类型=2, 截图模式=3, MuMu实例索引=3, 串口="")
        for cfg in (ld_cfg, mumu_cfg):
            target = self._target(cfg, bindings, {"emulator-5560": "device"})
            self.assertTrue(target.conflict)
            self.assertIn("同时被", target.conflict)
            self.assertEqual(target.usable_serial, "")
            self.assertFalse(target.adb_online)

    def test_same_instance_multiple_ports_is_ambiguous_and_blocked(self):
        cfg = _Cfg(模拟器类型=2, 截图模式=3, MuMu实例索引=3, 串口="")
        bindings = [
            EmulatorBinding(KIND_MUMU, 3, "emulator-5558", pid=99, port=5559),
            EmulatorBinding(KIND_MUMU, 3, "emulator-5561", pid=100, port=5562),
        ]
        target = self._target(cfg, bindings, {"emulator-5561": "device"})
        self.assertTrue(target.conflict)
        self.assertIn("多个实际监听端口", target.conflict)
        self.assertIn("emulator-5558", target.conflict)
        self.assertIn("emulator-5561", target.conflict)
        self.assertEqual(target.usable_serial, "")

    def test_other_manual_mode_still_uses_configured_serial(self):
        cfg = _Cfg(模拟器类型=3, 截图模式=0, 串口="127.0.0.1:16384")
        target = self._target(cfg, [], {"127.0.0.1:16384": "device"})
        self.assertEqual(target.family, KIND_OTHER)
        self.assertTrue(target.manual)
        self.assertEqual(target.actual_serial, "127.0.0.1:16384")
        self.assertEqual(target.serial_source, "manual")
        self.assertTrue(target.adb_online)
        self.assertFalse(target.running)
        self.assertEqual(target.conflict, "")

    def test_explicit_type_screenshot_mode_mismatch_still_blocks(self):
        cfg = _Cfg(模拟器类型=2, 截图模式=4, MuMu实例索引=3, 串口="")
        target = self._target(cfg, [EmulatorBinding(
            KIND_MUMU, 3, "emulator-5560", pid=100, port=5561)],
            {"emulator-5560": "device"})
        self.assertIn("截图模式=4", target.conflict)
        self.assertIn("MuMu", target.conflict)

    def test_online_alias_helper_prefers_actual_serial_if_online(self):
        states = {"emulator-5560": "device", "127.0.0.1:5561": "device"}
        self.assertEqual(online_alias("emulator-5560", states), "emulator-5560")
        states = {"emulator-5560": "offline", "127.0.0.1:5561": "device"}
        self.assertEqual(online_alias("emulator-5560", states), "127.0.0.1:5561")

    def test_minitouch_rejects_missing_listener_without_legacy_config_fallback(self):
        from unittest import mock
        from backend.core.legacy.Control.MiniTouch import (
            MiniTouch, MiniTouchInitError,
        )

        values = {"模拟器类型": 2, "截图模式": 3, "MuMu实例索引": 3,
                  "串口": "emulator-5560"}
        cfg = _Cfg(**values)
        target = self._target(cfg, [], {"emulator-5560": "device"})
        with mock.patch.object(MiniTouch, "release", lambda self: None):
            with self.assertRaises(MiniTouchInitError) as ctx:
                MiniTouch(cfg, target=target)
        self.assertEqual(ctx.exception.step, "实例监听串口检查")
        self.assertIn("尚未发现", str(ctx.exception))
        self.assertIn("已忽略", str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=1)
