# -*- coding: utf-8 -*-
"""模拟器实例/串口归属解析回归（MuMu +2 / 端口 +1，LD 不改端口）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.emulator_env import (  # noqa: E402
    KIND_LD, KIND_MUMU, MumuInstanceInfo, LdInstanceInfo, parse_mumu_info,
)
from backend.core.emulator_ports import (  # noqa: E402
    EmulatorBinding, _process_bindings, expected_serial, resolve_target,
)


class _Cfg:
    def __init__(self, **values):
        self.values = values

    def get_config(self, key, default=None):
        return self.values.get(key, default)


class _Conn:
    def __init__(self, pid, port):
        self.status = "LISTEN"
        self.pid = pid
        self.laddr = type("L", (), {"port": port})()


class EmulatorResolverTest(unittest.TestCase):
    def test_expected_serial(self):
        self.assertEqual(expected_serial(KIND_LD, 0), "emulator-5554")
        self.assertEqual(expected_serial(KIND_LD, 1), "emulator-5556")
        self.assertEqual(expected_serial(KIND_MUMU, 2), "emulator-5558")

    def test_expected_serial_large_index_is_unknown(self):
        self.assertEqual(expected_serial(KIND_LD, 24), "",
                         "超出常规端口范围不应伪造串口")
        self.assertEqual(expected_serial(KIND_LD, 1000), "")
        self.assertEqual(expected_serial(KIND_LD, 9999), "")

    def test_explicit_type_screenshot_mismatch_is_conflict(self):
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 3,
                      "雷电实例索引": 3, "串口": "emulator-5560"})
        target = resolve_target(cfg, bindings=[], states={})
        self.assertTrue(target.conflict)
        self.assertIn("截图模式", target.conflict)

    def test_ld_target_occupied_by_mumu_is_conflict(self):
        bindings = [
            EmulatorBinding(KIND_MUMU, 1, "emulator-5556"),
            EmulatorBinding(KIND_LD, 3, "emulator-5560"),
        ]
        cfg = _Cfg(**{"截图模式": 4, "雷电实例索引": 1, "串口": "emulator-5556"})
        target = resolve_target(cfg, bindings=bindings,
                                states={"emulator-5556": "device"})
        self.assertTrue(target.conflict)
        self.assertIn("MuMu", target.conflict)
        self.assertIn("5556", target.conflict)
        self.assertFalse(target.running)
        self.assertEqual(target.usable_serial, "")

    def test_configured_serial_owner_is_reported_before_expected(self):
        bindings = [
            EmulatorBinding(KIND_MUMU, 1, "emulator-5556"),
            EmulatorBinding(KIND_LD, 3, "emulator-5560"),
        ]
        cfg = _Cfg(**{"截图模式": 4, "雷电实例索引": 1, "串口": "emulator-5560"})
        target = resolve_target(cfg, bindings=bindings, states={})
        self.assertTrue(target.conflict)
        self.assertIn("5560", target.conflict)
        self.assertIn("雷电", target.conflict)

    def test_ld_target_verified(self):
        bindings = [EmulatorBinding(KIND_LD, 3, "emulator-5560", source="process")]
        cfg = _Cfg(**{"截图模式": 4, "雷电实例索引": 3, "串口": "emulator-5560"})
        target = resolve_target(cfg, bindings=bindings,
                                states={"emulator-5560": "device"})
        self.assertFalse(target.conflict)
        self.assertTrue(target.running)
        self.assertTrue(target.verified)
        self.assertEqual(target.actual_serial, "emulator-5560")

    def test_mumu_shifted_port_uses_actual_serial(self):
        # MuMu 实例 1 预期 5556；端口被占后实际是 5555（host 5556）。
        # 新语义：串口留空=自动，绑定串口优先；手动非空=手动兜底（见下方冲突用例）。
        bindings = [EmulatorBinding(KIND_MUMU, 1, "emulator-5555",
                                    source="process", port=5555)]
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 1, "串口": ""})
        target = resolve_target(cfg, bindings=bindings,
                                states={"emulator-5555": "device"})
        self.assertFalse(target.conflict)
        self.assertTrue(target.running)
        self.assertEqual(target.actual_serial, "emulator-5555")
        self.assertTrue(target.note)
        self.assertEqual(target.serial_source, "process")
        self.assertTrue(target.verified)

    def test_mumu_manual_conflicts_with_shifted_binding(self):
        """MuMu 手动兜底优先，但与实例绑定不是同一设备时必须冲突阻止。"""
        bindings = [EmulatorBinding(KIND_MUMU, 1, "emulator-5555",
                                    source="process", port=5555)]
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 1, "串口": "emulator-5556"})
        target = resolve_target(cfg, bindings=bindings,
                                states={"emulator-5555": "device"})
        self.assertTrue(target.conflict)
        self.assertIn("手动串口", target.conflict)
        self.assertIn("5556", target.conflict)
        self.assertIn("5555", target.conflict)
        self.assertFalse(target.running)
        self.assertEqual(target.usable_serial, "")

    def test_mumu_manual_without_binding_is_priority_but_unverified(self):
        """MuMu 串口非空=手动兜底优先：无绑定事实时采用手动串口并标未验证。"""
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 1, "串口": "emulator-5555"})
        target = resolve_target(cfg, bindings=[], states={"emulator-5555": "device"})
        self.assertFalse(target.conflict)
        self.assertEqual(target.actual_serial, "emulator-5555")
        self.assertTrue(target.manual)
        self.assertEqual(target.serial_source, "manual")
        # M-03：无强绑定事实时 ADB 在线不伪造实例 running
        self.assertFalse(target.running)
        self.assertTrue(target.adb_online)
        self.assertEqual(target.online_serial, "emulator-5555")
        self.assertFalse(target.verified)
        self.assertIn("未能确认", target.note)

    def test_alias_owner_conflict_without_target_binding(self):
        """P1-4：手动串口是其他实例的 ADB 别名、当前无绑定时也必须判冲突。"""
        bindings = [EmulatorBinding(KIND_MUMU, 1, "emulator-5556",
                                    source="process", port=5556)]
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电实例索引": 0, "串口": "127.0.0.1:5557"})
        target = resolve_target(cfg, bindings=bindings,
                                states={"127.0.0.1:5557": "device"})
        self.assertTrue(target.conflict)
        self.assertIn("MuMu", target.conflict)
        self.assertIn("5556", target.conflict)
        self.assertEqual(target.usable_serial, "")

    def test_auto_expected_alias_owner_conflict(self):
        """自动模式的 expected 串口别名属于其他实例/family 时同样冲突。"""
        bindings = [EmulatorBinding(KIND_MUMU, 1, "127.0.0.1:5555",
                                    source="process", port=5555)]
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电实例索引": 0, "串口": ""})
        target = resolve_target(cfg, bindings=bindings,
                                states={"127.0.0.1:5555": "device"})
        self.assertTrue(target.conflict)
        self.assertIn("MuMu", target.conflict)
        self.assertIn("5554", target.conflict)

    def test_manager_only_binding_confirms_running_but_not_verified(self):
        """P1-3：只有管理器运行事实时 running=true、verified=false、来源=manager。"""
        bindings = [EmulatorBinding(KIND_MUMU, 1, "emulator-5556",
                                    source="manager")]
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 1, "串口": ""})
        target = resolve_target(cfg, bindings=bindings, states={})
        self.assertFalse(target.conflict)
        self.assertTrue(target.running)
        self.assertFalse(target.verified)
        self.assertEqual(target.actual_serial, "emulator-5556")
        self.assertEqual(target.serial_source, "manager")
        self.assertEqual(target.running_source, "manager")
        self.assertIn("管理器", target.note)

    def test_process_port_binding_beats_manager_binding(self):
        """P1-3：进程+监听端口绑定优先于管理器运行实例。"""
        bindings = [
            EmulatorBinding(KIND_LD, 0, "emulator-5554",
                            source="process", port=5554),
            EmulatorBinding(KIND_LD, 0, "emulator-5556",
                            source="manager"),
        ]
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电实例索引": 0, "串口": ""})
        target = resolve_target(cfg, bindings=bindings, states={})
        self.assertFalse(target.conflict)
        self.assertEqual(target.actual_serial, "emulator-5554")
        self.assertEqual(target.serial_source, "process")
        self.assertEqual(target.running_source, "process")
        self.assertTrue(target.verified)

    def test_adb_weak_online_fallback(self):
        """P1-3：无绑定/管理器事实时 adb 在线只是弱判断。"""
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电实例索引": 1, "串口": ""})
        target = resolve_target(cfg, bindings=[], states={"emulator-5556": "device"})
        self.assertFalse(target.conflict)
        self.assertEqual(target.actual_serial, "emulator-5556")
        self.assertFalse(target.running)
        self.assertTrue(target.adb_online)
        self.assertEqual(target.online_serial, "emulator-5556")
        self.assertFalse(target.verified)
        self.assertEqual(target.serial_source, "adb")
        self.assertEqual(target.running_source, "")
        self.assertIn("未能确认", target.note)

    def test_unknown_owner_still_allows_serial_online(self):
        cfg = _Cfg(**{"截图模式": 4, "雷电实例索引": 1, "串口": "emulator-5556"})
        target = resolve_target(cfg, bindings=[], states={"emulator-5556": "device"})
        self.assertFalse(target.conflict)
        self.assertFalse(target.running)
        self.assertTrue(target.adb_online)
        self.assertEqual(target.online_serial, "emulator-5556")
        self.assertFalse(target.verified)

    def test_ld_manual_serial_alias_matches_index_binding(self):
        """雷电手动串口为 ADB 别名时，与索引绑定的实际串口视为同一设备。"""
        bindings = [EmulatorBinding(KIND_LD, 1, "emulator-5556", source="process")]
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电实例索引": 1, "串口": "127.0.0.1:5557"})
        target = resolve_target(cfg, bindings=bindings,
                                states={"emulator-5556": "device"})
        self.assertFalse(target.conflict)
        self.assertTrue(target.running)
        self.assertTrue(target.verified)
        self.assertEqual(target.actual_serial, "emulator-5556",
                         "手动填的是离线别名时，实际使用在线的同设备串口")
        self.assertIn("别名", target.note)

    def test_mumu_manual_emulator_serial_uses_online_tcp_alias(self):
        """现场：配置/绑定 emulator-5558 都离线，仅 127.0.0.1:5559 在线。"""
        bindings = [EmulatorBinding(KIND_MUMU, 2, "emulator-5558",
                                    pid=7428, port=5559, source="process")]
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 2, "串口": "emulator-5558"})
        target = resolve_target(cfg, bindings=bindings,
                                states={"127.0.0.1:5559": "device"})
        self.assertFalse(target.conflict)
        self.assertEqual(target.actual_serial, "127.0.0.1:5559",
                         "不能把离线的 emulator-5558 当实际串口")
        self.assertEqual(target.online_serial, "127.0.0.1:5559")
        self.assertTrue(target.adb_online)
        self.assertTrue(target.running)
        self.assertTrue(target.verified)
        self.assertEqual(target.serial_source, "manual")
        self.assertIn("别名", target.note)

    def test_mumu_manual_no_binding_uses_online_tcp_alias(self):
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 2, "串口": "emulator-5558"})
        target = resolve_target(cfg, bindings=[],
                                states={"127.0.0.1:5559": "device"})
        self.assertFalse(target.conflict)
        self.assertEqual(target.actual_serial, "127.0.0.1:5559")
        self.assertEqual(target.online_serial, "127.0.0.1:5559")
        self.assertTrue(target.adb_online)
        self.assertFalse(target.running)
        self.assertEqual(target.running_source, "")
        self.assertFalse(target.verified)
        self.assertIn("别名", target.note)

    def test_mumu_manager_manual_binding_uses_online_tcp_alias(self):
        bindings = [EmulatorBinding(KIND_MUMU, 3, "emulator-5560",
                                    source="manager")]
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 3, "串口": "emulator-5560"})
        target = resolve_target(cfg, bindings=bindings,
                                states={"127.0.0.1:5561": "device"})
        self.assertFalse(target.conflict)
        self.assertEqual(target.actual_serial, "127.0.0.1:5561")
        self.assertEqual(target.online_serial, "127.0.0.1:5561")
        self.assertTrue(target.adb_online)
        self.assertTrue(target.running)
        self.assertFalse(target.verified)
        self.assertIn("别名", target.note)

    def test_mumu_manual_alias_offline_marks_adb_not_online(self):
        bindings = [EmulatorBinding(KIND_MUMU, 2, "emulator-5558",
                                    pid=7428, port=5559, source="process")]
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 2, "串口": "emulator-5558"})
        target = resolve_target(cfg, bindings=bindings, states={})
        self.assertFalse(target.conflict)
        self.assertEqual(target.actual_serial, "emulator-5558")
        self.assertEqual(target.online_serial, "")
        self.assertFalse(target.adb_online,
                         "绑定/实例在运行不等于 ADB 在线")
        self.assertTrue(target.running)

    def test_mumu_manual_prefers_configured_when_both_aliases_online(self):
        bindings = [EmulatorBinding(KIND_MUMU, 2, "emulator-5558",
                                    pid=7428, port=5559, source="process")]
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 2, "串口": "emulator-5558"})
        target = resolve_target(cfg, bindings=bindings,
                                states={"emulator-5558": "device",
                                        "127.0.0.1:5559": "device"})
        self.assertEqual(target.actual_serial, "emulator-5558")
        self.assertEqual(target.online_serial, "emulator-5558")
        self.assertTrue(target.adb_online)

    def test_ld_manual_serial_conflicts_with_index_binding(self):
        """手动串口与索引绑定不是同一设备时必须冲突并阻止启动。"""
        bindings = [EmulatorBinding(KIND_LD, 1, "emulator-5556", source="process")]
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电实例索引": 1, "串口": "emulator-5560"})
        target = resolve_target(cfg, bindings=bindings,
                                states={"emulator-5556": "device"})
        self.assertTrue(target.conflict)
        self.assertIn("手动串口", target.conflict)
        self.assertIn("5560", target.conflict)
        self.assertIn("5556", target.conflict)
        self.assertFalse(target.running)
        self.assertEqual(target.usable_serial, "")

    def test_ld_manual_serial_without_binding_is_unverified(self):
        """无绑定事实时允许手动串口，但标记未验证归属。"""
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电实例索引": 2, "串口": "emulator-5599"})
        target = resolve_target(cfg, bindings=[], states={})
        self.assertFalse(target.conflict)
        self.assertEqual(target.actual_serial, "emulator-5599")
        self.assertEqual(target.usable_serial, "emulator-5599")
        self.assertFalse(target.running)
        self.assertFalse(target.verified)
        self.assertIn("未能确认", target.note)

    def test_ld_auto_large_index_does_not_fabricate_serial(self):
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电实例索引": 1000, "串口": ""})
        target = resolve_target(cfg, bindings=[], states={})
        self.assertFalse(target.conflict)
        self.assertEqual(target.expected_serial, "")
        self.assertEqual(target.actual_serial, "")
        self.assertEqual(target.usable_serial, "")
        self.assertIn("无法按雷电实例索引", target.note)
        self.assertIn("手动填写", target.note)

    def test_ld_auto_large_index_uses_runtime_binding(self):
        bindings = [EmulatorBinding(KIND_LD, 1000, "emulator-5554",
                                    source="process")]
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电实例索引": 1000, "串口": ""})
        target = resolve_target(cfg, bindings=bindings,
                                states={"emulator-5554": "device"})
        self.assertFalse(target.conflict)
        self.assertEqual(target.expected_serial, "")
        self.assertEqual(target.actual_serial, "emulator-5554")
        self.assertTrue(target.running)
        self.assertTrue(target.verified)

    def test_process_ports_form_bindings(self):
        processes = [{
            "pid": 123,
            "name": "MuMuVMMHeadless.exe",
            "cmdline": ["...", "--comment", "MuMuPlayer-12.0-1"],
        }]
        connections = [_Conn(123, 5557)]
        bindings = _process_bindings(processes, connections)
        self.assertEqual(len(bindings), 1)
        self.assertEqual(bindings[0].family, KIND_MUMU)
        self.assertEqual(bindings[0].index, 1)
        self.assertEqual(bindings[0].serial, "emulator-5556")

    def test_process_bindings_four_digit_ld_index(self):
        processes = [{
            "pid": 456,
            "name": "Ld9BoxHeadless.exe",
            "cmdline": ["...", "--comment", "leidian1000"],
        }]
        connections = [_Conn(456, 5555)]
        bindings = _process_bindings(processes, connections)
        self.assertEqual(len(bindings), 1)
        self.assertEqual(bindings[0].family, KIND_LD)
        self.assertEqual(bindings[0].index, 1000)
        self.assertEqual(bindings[0].serial, "emulator-5554")


class ConfigDefaultMergeTest(unittest.TestCase):
    def test_ld_index_schema_limit_is_9999(self):
        from backend.core.config_schema import (
            get_config_field, normalize_config_value,
        )
        field = get_config_field("雷电实例索引")
        self.assertEqual(field.maximum, 9999)
        self.assertEqual(normalize_config_value("雷电实例索引", 9999), 9999)
        self.assertEqual(normalize_config_value("雷电实例索引", 12000), 9999)

    def test_default_config_uses_explicit_ld(self):
        import json
        from backend.core.config_schema import get_config_field

        root = Path(__file__).resolve().parent.parent
        data = json.loads((root / "src" / "DefaultConfig.json").read_text(
            encoding="utf-8"))
        self.assertEqual(data["模拟器类型"], 1)
        self.assertEqual(data["截图模式"], 4)
        self.assertEqual(get_config_field("模拟器类型").default, 1)

    def test_legacy_config_without_type_stays_auto(self):
        from _factories import bare_new
        from backend.core.config_model import Config

        cfg = bare_new(Config)
        merged = cfg._merge_v3_configs(
            {"配置文件版本": "V3", "截图模式": 3},
            {"模拟器类型": 1, "截图模式": 4})
        self.assertEqual(merged["模拟器类型"], 0,
                         "存量配置缺字段时必须保持旧自动行为")

    def test_explicit_type_is_preserved(self):
        from _factories import bare_new
        from backend.core.config_model import Config

        cfg = bare_new(Config)
        merged = cfg._merge_v3_configs(
            {"配置文件版本": "V3", "模拟器类型": 2, "截图模式": 3},
            {"模拟器类型": 1, "截图模式": 4})
        self.assertEqual(merged["模拟器类型"], 2)


class ManagerParseTest(unittest.TestCase):
    def test_mumu_json_running_state(self):
        text = '{"is_android_started": true, "is_process_started": true}'
        self.assertTrue(parse_mumu_info(text).running)
        text2 = '{"is_android_started": false, "is_process_started": false}'
        self.assertFalse(parse_mumu_info(text2).running)

    def test_mumu_old_text_running_state(self):
        self.assertTrue(parse_mumu_info("state=Running").running)
        self.assertFalse(parse_mumu_info("state=Stopped").running)

    def test_ld_manager_running_flag(self):
        self.assertTrue(LdInstanceInfo(index=1, sysboot="1").running)
        self.assertFalse(LdInstanceInfo(index=1, sysboot="0").running)
        self.assertTrue(MumuInstanceInfo(running=True).running)


if __name__ == "__main__":
    unittest.main(verbosity=2)
