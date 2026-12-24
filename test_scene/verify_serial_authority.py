# -*- coding: utf-8 -*-
"""串口权威层回归（2026-12-23：仅确认的进程监听端口 + ADB 在线状态）。

旧的 expected serial / manager running 归属 / 手动兜底优先级测试已整体移除，
改为验证：
- 进程监听事实缓存/强制刷新/失效，不再有 manager 缓存；
- 未发现监听端口时 actual_serial 为空、不 running、不冲突、不回退 ADB/旧串口；
- 运行时重解析只跟实际监听端口及其在线别名，不再 +1 猜测；
- 快照/Device/Readiness/Manager 透传使用真实串口；
- 实际监听端口重复/歧义/配置不一致才阻断。
"""
from __future__ import annotations

import logging
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.emulator_env import KIND_LD, KIND_MUMU  # noqa: E402
from backend.core.emulator_ports import (  # noqa: E402
    EmulatorBinding,
    EmulatorTarget,
)
from backend.core.serial_authority import (  # noqa: E402
    SerialAuthority,
    target_snapshot_dict,
)


class _Cfg:
    def __init__(self, **values):
        self.d = values

    def get_config(self, key, default=None):
        return self.d.get(key, default)


class _Logger:
    def __init__(self):
        self.records = []

    def _add(self, level, msg, *args):
        try:
            text = msg % args if args else str(msg)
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


def _binding(family=KIND_MUMU, index=1, port=5562, pid=100):
    return EmulatorBinding(family, index, f"emulator-{port - 1}",
                           pid=pid, port=port, source="process", running=True)


def _target(**kw):
    base = dict(family=KIND_MUMU, index=1, configured_serial="",
                actual_serial="emulator-5558",
                running=True, verified=True, conflict="", note="",
                manual=False, serial_source="process", running_source="process")
    base.update(kw)
    return EmulatorTarget(**base)


class AuthorityCacheTest(unittest.TestCase):
    def test_process_and_adb_cache_ttl_invalidate_force(self):
        now = [100.0]
        calls = {"process": 0, "adb": 0}

        def process_probe():
            calls["process"] += 1
            return []

        def adb_probe():
            calls["adb"] += 1
            return {}

        authority = SerialAuthority(
            process_probe=process_probe, adb_probe=adb_probe,
            clock=lambda: now[0], process_ttl=1.0, adb_ttl=0.75)
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电实例索引": 0, "串口": ""})
        for _ in range(4):
            now[0] += 0.1
            authority.resolve_target(cfg)
        self.assertLessEqual(calls["process"], 2)
        self.assertLessEqual(calls["adb"], 2)

        before_p, before_a = calls["process"], calls["adb"]
        now[0] += 2.0
        authority.resolve_target(cfg)
        self.assertEqual(calls["process"], before_p + 1)
        self.assertEqual(calls["adb"], before_a + 1)

        authority.invalidate("all", reason="test")
        authority.resolve_target(cfg)
        self.assertEqual(calls["process"], before_p + 2)
        self.assertEqual(calls["adb"], before_a + 2)

        authority.resolve_target(cfg, force=True)
        self.assertEqual(calls["process"], before_p + 3)
        self.assertEqual(calls["adb"], before_a + 3)

    def test_other_family_short_circuits_process_probe(self):
        calls = []

        def process_probe():
            calls.append("process")
            return []

        def adb_probe():
            calls.append("adb")
            return {"127.0.0.1:5555": "device"}

        authority = SerialAuthority(process_probe=process_probe, adb_probe=adb_probe)
        target = authority.resolve_target(
            _Cfg(**{"模拟器类型": 3, "截图模式": 0, "串口": "127.0.0.1:5555"}))
        self.assertEqual(calls, ["adb"])
        self.assertEqual(target.actual_serial, "127.0.0.1:5555")
        self.assertEqual(target.serial_source, "manual")
        self.assertTrue(target.manual)
        self.assertTrue(target.adb_online)
        self.assertFalse(target.running)

    def test_manager_probe_keyword_is_gone(self):
        with self.assertRaises(TypeError):
            SerialAuthority(manager_probe=lambda: [])

    def test_process_listener_is_only_actual_serial_source(self):
        authority = SerialAuthority(
            process_probe=lambda: [_binding(KIND_LD, 0, 5561, 100)],
            adb_probe=lambda: {"emulator-5560": "offline",
                               "127.0.0.1:5561": "device"})
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电实例索引": 0, "串口": "emulator-5554"})
        target = authority.resolve_target(cfg)
        self.assertEqual(target.actual_serial, "emulator-5560")
        self.assertEqual(target.online_serial, "127.0.0.1:5561")
        self.assertTrue(target.running)
        self.assertTrue(target.verified)
        self.assertTrue(target.adb_online)
        self.assertEqual(target.serial_source, "process")
        self.assertEqual(target.running_source, "process")
        self.assertFalse(target.manual)
        self.assertIn("emulator-5554", target.note)
        data = target_snapshot_dict(target)
        self.assertNotIn("expected_serial", data)
        self.assertEqual(data["actual_serial"], "emulator-5560")
        self.assertTrue(data["adb_ready"])
        state = authority.emulator_state(cfg)
        self.assertTrue(state["emulator"])
        self.assertTrue(state["emulator_online"])
        self.assertTrue(state["instance_running"])
        self.assertTrue(state["snapshot_id"])

    def test_no_listener_never_uses_expected_or_adb_as_actual(self):
        authority = SerialAuthority(
            process_probe=lambda: [],
            adb_probe=lambda: {"emulator-5556": "device",
                               "127.0.0.1:5557": "device"})
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 1, "串口": "emulator-5556"})
        target = authority.resolve_target(cfg)
        self.assertEqual(target.actual_serial, "")
        self.assertEqual(target.online_serial, "")
        self.assertFalse(target.running)
        self.assertFalse(target.adb_online)
        self.assertEqual(target.conflict, "")
        self.assertEqual(target.usable_serial, "")
        self.assertIn("尚未发现", target.note)
        self.assertIn("已忽略", target.note)
        state = authority.emulator_state(cfg)
        self.assertFalse(state["emulator"])
        self.assertFalse(state["adb_online"])
        self.assertFalse(state["instance_running"])
        self.assertFalse(state["adb_ready"])
        self.assertEqual(state["serial"], "")

    def test_ld_manager_pid_fallback_requires_listener_and_caches_by_path(self):
        now = [100.0]
        calls = []
        binding = EmulatorBinding(
            KIND_LD, 0, "127.0.0.2:5555", pid=200, port=5555)

        def ld_probe(path):
            calls.append(path)
            return [binding]

        authority = SerialAuthority(
            process_probe=lambda: [],
            ld_process_probe=ld_probe,
            adb_probe=lambda: {"emulator-5554": "device"},
            clock=lambda: now[0], process_ttl=10.0, adb_ttl=10.0)
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电安装路径": r"D:\LDPlayer14",
                      "雷电实例索引": 0, "串口": "emulator-5554"})
        target = authority.resolve_target(cfg)
        self.assertEqual(calls, [r"D:\LDPlayer14"])
        self.assertEqual(target.actual_serial, "127.0.0.2:5555")
        self.assertEqual(target.online_serial, "emulator-5554")
        self.assertTrue(target.running)
        self.assertTrue(target.adb_online)
        self.assertEqual(target.serial_source, "process")

        now[0] += 1.0
        authority.resolve_target(cfg)
        self.assertEqual(len(calls), 1, "PID 兜底结果应使用进程事实缓存")
        authority.invalidate("process", reason="test")
        authority.resolve_target(cfg)
        self.assertEqual(len(calls), 2, "进程事实失效必须清掉 PID 兜底缓存")

    def test_ld_manager_pid_fallback_is_skipped_without_config_path(self):
        calls = []
        authority = SerialAuthority(
            process_probe=lambda: [],
            ld_process_probe=lambda path: calls.append(path) or [],
            adb_probe=lambda: {})
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电实例索引": 0, "串口": ""})
        target = authority.resolve_target(cfg)
        self.assertEqual(calls, [])
        self.assertFalse(target.running)
        self.assertEqual(target.actual_serial, "")

    def test_ambiguous_listener_snapshot_blocks(self):
        authority = SerialAuthority(
            process_probe=lambda: [
                _binding(KIND_MUMU, 3, 5561, 100),
                _binding(KIND_MUMU, 3, 5562, 200)],
            adb_probe=lambda: {"emulator-5561": "device"})
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 3, "串口": ""})
        target = authority.resolve_target(cfg)
        self.assertIn("多个实际监听端口", target.conflict)
        self.assertEqual(target.usable_serial, "")
        state = authority.emulator_state(cfg)
        self.assertFalse(state["ok"])
        self.assertFalse(state["adb_ready"])


class RuntimeResolutionTest(unittest.TestCase):
    def test_runtime_uses_actual_listener_and_online_alias(self):
        authority = SerialAuthority(
            process_probe=lambda: [_binding(KIND_MUMU, 3, 5562, 200)],
            adb_probe=lambda: {"emulator-5561": "device",
                               "127.0.0.1:5562": "offline"})
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3, "MuMu实例索引": 3, "串口": ""})
        resolved = authority.resolve_runtime(cfg, "emulator-5560")
        self.assertEqual(resolved.serial, "emulator-5561")
        self.assertTrue(resolved.changed)
        self.assertFalse(resolved.conflict)
        self.assertIn("5562", resolved.note)
        self.assertEqual(resolved.target.actual_serial, "emulator-5561")

    def test_runtime_prefers_online_alias_of_actual_serial(self):
        authority = SerialAuthority(
            process_probe=lambda: [_binding(KIND_MUMU, 3, 5562, 200)],
            adb_probe=lambda: {"emulator-5561": "offline",
                               "127.0.0.1:5562": "device"})
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3, "MuMu实例索引": 3, "串口": ""})
        resolved = authority.resolve_runtime(cfg, "emulator-5561")
        self.assertEqual(resolved.serial, "127.0.0.1:5562")
        self.assertTrue(resolved.changed)
        self.assertEqual(resolved.target.actual_serial, "emulator-5561")

    def test_runtime_never_guesses_expected_or_plus_one_without_listener(self):
        authority = SerialAuthority(
            process_probe=lambda: [],
            adb_probe=lambda: {"emulator-5560": "device",
                               "emulator-5561": "device",
                               "127.0.0.1:5562": "device"})
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3, "MuMu实例索引": 3, "串口": ""})
        resolved = authority.resolve_runtime(cfg, "emulator-5560")
        self.assertEqual(resolved.serial, "emulator-5560")
        self.assertFalse(resolved.changed)
        self.assertFalse(resolved.conflict)
        self.assertIn("尚未发现", resolved.note)

    def test_runtime_reports_actual_duplicate_conflict_without_switching(self):
        authority = SerialAuthority(
            process_probe=lambda: [
                _binding(KIND_LD, 3, 5561, 100),
                _binding(KIND_MUMU, 3, 5561, 200)],
            adb_probe=lambda: {"emulator-5560": "device"})
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3, "MuMu实例索引": 3, "串口": ""})
        resolved = authority.resolve_runtime(cfg, "emulator-5560")
        self.assertEqual(resolved.serial, "emulator-5560")
        self.assertFalse(resolved.changed)
        self.assertTrue(resolved.conflict)
        self.assertIn("同时被", resolved.conflict)

    def test_runtime_other_manual_uses_online_alias(self):
        authority = SerialAuthority(
            process_probe=lambda: [],
            adb_probe=lambda: {"127.0.0.1:5555": "offline",
                               "emulator-5554": "device"})
        cfg = _Cfg(**{"模拟器类型": 3, "截图模式": 0, "串口": "127.0.0.1:5555"})
        resolved = authority.resolve_runtime(cfg, "127.0.0.1:5555")
        self.assertEqual(resolved.serial, "emulator-5554")
        self.assertTrue(resolved.changed)
        self.assertFalse(resolved.conflict)


class PropagationTest(unittest.TestCase):
    def test_scheduler_manager_injects_snapshot_and_reserves_actual_serial(self):
        from backend.services.scheduler_manager import SchedulerManager
        from backend.services.scheduler_service import StartOutcome

        class _FakeSched:
            def __init__(self, cid):
                self.config_id = cid
                self.config = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                                      "MuMu实例索引": 3, "串口": "emulator-5554"})
                self.injected = None
                self.start_calls = 0
                self.running = False
                self.status = "idle"

            def set_start_target(self, target):
                self.injected = target

            def get_status(self):
                return {"status": self.status, "running": self.running,
                        "starting": False, "stopping": False}

            def start_async(self):
                self.start_calls += 1
                self.running = True
                self.status = "starting"
                return StartOutcome(ok=True)

            def stop_async(self, reason=""):
                self.running = False
                return StartOutcome(ok=True, code="accepted")

            def wait_stop_done(self):
                return True

        fakes = {}
        manager = SchedulerManager(lambda cid: fakes.setdefault(cid, _FakeSched(cid)))
        snapshot = _target(family=KIND_MUMU, index=3,
                           actual_serial="emulator-5561")
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        return_value=snapshot):
            outcome = manager.start_scheduler("Config_4")
        self.assertTrue(outcome.ok)
        fake = fakes["Config_4"]
        self.assertIs(fake.injected, snapshot)
        self.assertEqual(fake.start_calls, 1)
        self.assertEqual(manager.serial_leases()["Config_4"]["serial"],
                         "emulator-5561")

    def test_scheduler_manager_rejects_missing_actual_listener(self):
        from backend.services.scheduler_manager import SchedulerManager
        from backend.services.scheduler_service import (
            StartOutcome, START_CODE_SERIAL_MISSING,
        )

        class _FakeSched:
            def __init__(self, cid):
                self.config = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                                      "MuMu实例索引": 3, "串口": "emulator-5554"})
                self.start_calls = 0

            def start_async(self):
                self.start_calls += 1
                return StartOutcome(ok=True)

        fake = _FakeSched("Config_4")
        manager = SchedulerManager(lambda _cid: fake)
        snapshot = _target(family=KIND_MUMU, index=3, actual_serial="",
                           running=False, verified=False, serial_source="",
                           running_source="", note="尚未发现 MuMu实例 3 的进程 ADB 监听端口")
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        return_value=snapshot):
            outcome = manager.start_scheduler("Config_4")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.code, START_CODE_SERIAL_MISSING)
        self.assertIn("尚未发现", outcome.detail)
        self.assertEqual(fake.start_calls, 0)

    def test_scheduler_service_target_methods(self):
        from _factories import bare_new
        from backend.services.scheduler_service import SchedulerService

        svc = bare_new(SchedulerService, logger=_Logger(),
                       config=_Cfg(**{"模拟器类型": 1, "截图模式": 4,
                                      "雷电实例索引": 1, "串口": ""}))
        svc._lock = threading.Lock()
        svc._start_target = None
        svc._active_target = None
        snapshot = _target(family=KIND_LD, index=1,
                           actual_serial="emulator-5556")
        svc.set_start_target(snapshot)
        self.assertIs(svc.start_target, snapshot)
        svc._consume_start_target()
        self.assertIs(svc._active_target, snapshot)
        self.assertIsNone(svc._start_target)
        self.assertIs(svc.start_target, snapshot)

        svc._consume_start_target()
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        return_value=snapshot) as resolve:
            self.assertIs(svc._ensure_start_target(), snapshot)
            self.assertEqual(resolve.call_count, 1)
        self.assertIs(svc._active_target, snapshot)

    def test_readiness_uses_passed_actual_target_without_resolving(self):
        from backend.services.scheduler.device_readiness import DeviceReadiness

        class _Device:
            device_ready = True
            init_error = ""
            control_manager = SimpleNamespace(ready=True)

            def screen_cap(self, allow_reuse=True):
                return object()

        class _Service:
            def __init__(self, target):
                self.logger = _Logger()
                self.config = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                                      "MuMu实例索引": 1, "串口": ""})
                self.start_target = target
                self.device = _Device()
                self.lazy_calls = 0
                self.modules = ("TASK_TYPE_MAP", "BaseTask", "TaskType")

            def _lazy_init(self):
                self.lazy_calls += 1
                return self.modules

            def _release_device(self):
                self.device = None

        snapshot = _target(actual_serial="emulator-5561")
        service = _Service(snapshot)
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        side_effect=AssertionError("readiness 不应重复解析")):
            readiness = DeviceReadiness(service)
            self.assertIs(readiness.ensure_ready(target=snapshot), service.modules)
        self.assertEqual(service.lazy_calls, 1)
        self.assertEqual(readiness.snapshot()["error"], "")

        conflict = _target(conflict="实际监听端口 5561 同时被多个实例监听",
                           actual_serial="")
        service2 = _Service(conflict)
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        side_effect=AssertionError("readiness 不应重复解析")):
            readiness2 = DeviceReadiness(service2)
            self.assertIsNone(readiness2.ensure_ready())
        self.assertEqual(service2.lazy_calls, 0)
        self.assertIn("同时被多个实例", readiness2.snapshot()["error"])

    def test_readiness_rejects_missing_listener_without_config_fallback(self):
        from backend.services.scheduler.device_readiness import DeviceReadiness

        class _Service:
            def __init__(self, target):
                self.logger = _Logger()
                self.config = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                                      "MuMu实例索引": 3, "串口": "emulator-5560"})
                self.start_target = target
                self.lazy_calls = 0

            def _lazy_init(self):
                self.lazy_calls += 1
                return ()

        snapshot = _target(family=KIND_MUMU, index=3, actual_serial="",
                           running=False, verified=False, serial_source="",
                           running_source="", note="尚未发现 MuMu实例 3 的进程 ADB 监听端口；旧串口已忽略")
        service = _Service(snapshot)
        readiness = DeviceReadiness(service)
        self.assertIsNone(readiness.ensure_ready(target=snapshot))
        self.assertEqual(service.lazy_calls, 0)
        snap = readiness.snapshot()
        self.assertEqual(snap["stage"], "serial")
        self.assertIn("尚未发现", snap["error"])

    def test_device_passes_actual_target_to_children_and_uses_actual_serial(self):
        from backend.core.legacy import Device as device_module

        calls = {}

        class _CM:
            def __init__(self, config, logger, *, target=None, authority=None):
                calls["cm"] = (target, authority)

        class _SM:
            def __init__(self, config, logger, *, serial=""):
                calls["sm"] = serial

        snapshot = _target(family=KIND_LD, index=3,
                           actual_serial="emulator-5560")
        fake_authority = object()
        with mock.patch.object(device_module, "ControlManager", _CM), \
                mock.patch.object(device_module, "ScreenManager", _SM):
            dev = device_module.Device(
                _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                        "雷电实例索引": 3, "串口": "emulator-5558"}),
                logging.getLogger("test.device"), target=snapshot,
                authority=fake_authority)
        self.assertIs(calls["cm"][0], snapshot)
        self.assertIs(calls["cm"][1], fake_authority)
        self.assertEqual(calls["sm"], "emulator-5560")
        self.assertEqual(dev.serial, "emulator-5560")

    def test_device_without_confirmed_listener_does_not_use_legacy_manual_serial(self):
        from backend.core.legacy import Device as device_module

        class _CM:
            def __init__(self, config, logger, *, target=None, authority=None):
                pass

        class _SM:
            def __init__(self, config, logger, *, serial=""):
                self.serial = serial

        snapshot = _target(family=KIND_LD, index=3, actual_serial="",
                           running=False, verified=False, serial_source="",
                           running_source="", note="尚未发现监听端口")
        with mock.patch.object(device_module, "ControlManager", _CM), \
                mock.patch.object(device_module, "ScreenManager", _SM):
            dev = device_module.Device(
                _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                        "雷电实例索引": 3, "串口": "emulator-5560"}),
                logging.getLogger("test.device"), target=snapshot,
                serial="emulator-5560")
        self.assertEqual(dev.serial, "")
        self.assertEqual(dev.screen_manager.serial, "")


if __name__ == "__main__":
    unittest.main(verbosity=1)
