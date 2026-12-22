# -*- coding: utf-8 -*-
"""Phase A/B/C 回归：串口权威解析、来源优先级/缓存、单轨透传、MuMu 手动兜底与迁移。"""
from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.emulator_env import KIND_LD, KIND_MUMU, probe_mumu_instances  # noqa: E402
from backend.core.emulator_ports import (  # noqa: E402
    EmulatorBinding,
    EmulatorTarget,
    resolve_target,
)
from backend.core.serial_authority import (  # noqa: E402
    RuntimeResolution,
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


def _target(**kw):
    base = dict(family=KIND_MUMU, index=1, configured_serial="",
                expected_serial="emulator-5556", actual_serial="emulator-5556",
                running=True, verified=True, conflict="", note="",
                manual=False, serial_source="process", running_source="process")
    base.update(kw)
    return EmulatorTarget(**base)


class AuthorityCacheAndSourceTest(unittest.TestCase):
    def test_launch_loop_reuses_manager_cache_and_invalidate_force(self):
        now = [100.0]
        calls = {"process": 0, "manager": 0, "adb": 0}

        def process_probe():
            calls["process"] += 1
            return []

        def manager_probe():
            calls["manager"] += 1
            return []

        def adb_probe():
            calls["adb"] += 1
            return {}

        authority = SerialAuthority(
            process_probe=process_probe, manager_probe=manager_probe,
            adb_probe=adb_probe, clock=lambda: now[0],
            process_ttl=1.0, manager_ttl=5.0, adb_ttl=0.75)
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电实例索引": 0, "串口": ""})
        for _ in range(6):
            now[0] += 0.2
            authority.resolve_target(cfg)
        self.assertEqual(calls["manager"], 1,
                         "launch-chain 连续解析不能每秒启动 MuMuManager")
        self.assertLessEqual(calls["process"], 2)
        self.assertGreaterEqual(calls["adb"], 2)

        now[0] += 6.0
        authority.resolve_target(cfg)
        self.assertEqual(calls["manager"], 2, "超过 manager TTL 应重新探测一次")
        authority.invalidate("all", reason="test")
        authority.resolve_target(cfg)
        self.assertEqual(calls["manager"], 3, "invalidate 后应强制重新探测")
        authority.resolve_target(cfg, force=True)
        self.assertEqual(calls["manager"], 4, "force=True 应绕过缓存")
        authority.invalidate("manager")
        now[0] += 0.1
        authority.resolve_target(cfg)
        self.assertEqual(calls["manager"], 5)

    def test_other_family_short_circuits_probes(self):
        calls = []

        def probe():
            calls.append(1)
            return []

        authority = SerialAuthority(
            process_probe=probe, manager_probe=probe,
            adb_probe=lambda: calls.append(1) or {})
        target = authority.resolve_target(
            _Cfg(**{"模拟器类型": 3, "截图模式": 0, "串口": "127.0.0.1:5555"}))
        self.assertEqual(calls, [1], "其他/手动模式只查 ADB 在线事实，不探测进程/管理器")
        self.assertEqual(target.actual_serial, "127.0.0.1:5555")
        self.assertEqual(target.serial_source, "manual")

    def test_process_source_wins_over_manager_and_manager_cache_used(self):
        process_bindings = [EmulatorBinding(KIND_LD, 0, "emulator-5554",
                                            source="process", port=5554)]
        manager_bindings = [EmulatorBinding(KIND_LD, 0, "emulator-5556",
                                            source="manager")]
        authority = SerialAuthority(
            process_probe=lambda: process_bindings,
            manager_probe=lambda: manager_bindings,
            adb_probe=lambda: {})
        target = authority.resolve_target(
            _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                    "雷电实例索引": 0, "串口": ""}))
        self.assertEqual(target.actual_serial, "emulator-5554")
        self.assertEqual(target.serial_source, "process")
        self.assertEqual(target.running_source, "process")
        self.assertTrue(target.running and target.verified)

    def test_manager_only_running_snapshot_and_state(self):
        manager_bindings = [EmulatorBinding(KIND_MUMU, 1, "emulator-5556",
                                            source="manager")]
        authority = SerialAuthority(
            process_probe=lambda: [], manager_probe=lambda: manager_bindings,
            adb_probe=lambda: {})
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 1, "串口": ""})
        target = authority.resolve_target(cfg)
        self.assertTrue(target.running)
        self.assertFalse(target.verified)
        self.assertEqual(target.serial_source, "manager")
        self.assertEqual(target.running_source, "manager")
        self.assertEqual(target.actual_serial, "emulator-5556")
        state = authority.emulator_state(cfg)
        self.assertFalse(state["emulator"],
                         "ae: M-03 管理器强运行但 ADB 离线 → emulator(可操作) False")
        self.assertTrue(state["instance_running"])
        self.assertEqual(state["serial_source"], "manager")
        self.assertTrue(state["snapshot_id"])
        self.assertGreater(state["observed_at"], 0.0)
        data = target_snapshot_dict(target)
        self.assertEqual(data["serial_source"], "manager")
        self.assertIn("aliases", data)
        self.assertEqual(data["expected_serial"], "emulator-5556")

    def test_manual_emulator_serial_uses_online_tcp_alias_snapshot(self):
        """MuMu 手动 emulator-5558 + 绑定 emulator-5558，只有 TCP 别名在线。"""
        bindings = [EmulatorBinding(KIND_MUMU, 2, "emulator-5558",
                                    pid=7428, port=5559, source="process")]
        authority = SerialAuthority(
            process_probe=lambda: bindings,
            manager_probe=lambda: [],
            adb_probe=lambda: {"127.0.0.1:5559": "device"})
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 2, "串口": "emulator-5558"})
        target = authority.resolve_target(cfg)
        self.assertFalse(target.conflict)
        self.assertEqual(target.actual_serial, "127.0.0.1:5559")
        self.assertEqual(target.online_serial, "127.0.0.1:5559")
        self.assertTrue(target.running)
        self.assertTrue(target.adb_online)
        self.assertTrue(target.verified)
        self.assertIn("别名", target.note)
        data = target_snapshot_dict(target)
        self.assertTrue(data["adb_online"])
        self.assertTrue(data["adb_ready"])
        self.assertEqual(data["online_serial"], "127.0.0.1:5559")
        state = authority.emulator_state(cfg)
        self.assertTrue(state["emulator"])
        self.assertTrue(state["emulator_online"])
        self.assertTrue(state["adb_online"])
        self.assertEqual(state["online_serial"], "127.0.0.1:5559")

    def test_adb_weak_source_only(self):
        authority = SerialAuthority(
            process_probe=lambda: [], manager_probe=lambda: [],
            adb_probe=lambda: {"emulator-5556": "device"})
        target = authority.resolve_target(
            _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                    "雷电实例索引": 1, "串口": ""}))
        self.assertEqual(target.actual_serial, "emulator-5556")
        self.assertFalse(target.running,
                         "M-03：纯弱 ADB 在线不再把实例标记为 running")
        self.assertEqual(target.running_source, "")
        self.assertFalse(target.verified)
        self.assertEqual(target.serial_source, "adb")
        self.assertEqual(target.online_serial, "emulator-5556")
        self.assertIn("未能确认", target.note)
        state = authority.emulator_state(_Cfg(**{"模拟器类型": 1, "截图模式": 4,
                                                 "雷电实例索引": 1, "串口": ""}))
        self.assertTrue(state["emulator"], "弱 ADB 在线仍表示 ADB 可操作就绪")
        self.assertFalse(state["instance_running"])

    def test_list_adb_serials_and_emulator_states(self):
        authority = SerialAuthority(
            process_probe=lambda: [], manager_probe=lambda: [],
            adb_probe=lambda: {"emulator-5556": "device", "emulator-5554": "offline"})
        self.assertEqual(authority.list_adb_serials(wait_seconds=0),
                         ["emulator-5556"])
        self.assertEqual(authority.adb_device_states(),
                         {"emulator-5556": "device", "emulator-5554": "offline"})


class RuntimeResolutionTest(unittest.TestCase):
    def test_runtime_keeps_online_alias_and_handles_conflict(self):
        authority = SerialAuthority(
            process_probe=lambda: [], manager_probe=lambda: [], adb_probe=lambda: {})
        target = SimpleNamespace(conflict="", actual_serial="emulator-5556")
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        return_value=target), \
                mock.patch("backend.core.legacy.Control.adb_bootstrap.adb_device_states",
                           return_value={"127.0.0.1:5557": "device"}):
            res = authority.resolve_runtime(_Cfg(), "127.0.0.1:5557")
        self.assertEqual(res.serial, "127.0.0.1:5557")
        self.assertFalse(res.changed)
        self.assertEqual(res.conflict, "")

        conflict_target = SimpleNamespace(conflict="串口归属冲突", actual_serial="")
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        return_value=conflict_target), \
                mock.patch("backend.core.legacy.Control.adb_bootstrap.adb_device_states",
                           return_value={}):
            res = authority.resolve_runtime(_Cfg(), "emulator-5556")
        self.assertEqual(res.conflict, "串口归属冲突")
        self.assertEqual(res.serial, "emulator-5556")


class ManagerProbeTest(unittest.TestCase):
    def test_probe_mumu_instances_single_all_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = Path(tmp) / "MuMuManager.exe"
            manager.write_bytes(b"")
            payload = {
                "0": {"is_android_started": False, "is_process_started": False},
                "1": {"is_android_started": True, "is_process_started": True,
                      "ScreenWidth": 1600, "ScreenHeight": 900},
            }
            with mock.patch("backend.core.emulator_env._run",
                            return_value=json.dumps(payload)) as run:
                result = probe_mumu_instances(manager)
            self.assertEqual(run.call_count, 1, "应只调用一次 info -v all")
            self.assertEqual(list(result), [0, 1])
            self.assertTrue(result[1].running)
            self.assertEqual(result[1].resolution, (1600, 900))
            self.assertFalse(result[0].running)


class PropagationTest(unittest.TestCase):
    def test_scheduler_manager_injects_snapshot(self):
        from backend.services.scheduler_manager import SchedulerManager
        from backend.services.scheduler_service import StartOutcome

        class _FakeSched:
            def __init__(self, config_id):
                self.config_id = config_id
                self.config = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                                      "MuMu实例索引": 1, "串口": ""})
                self.running = False
                self.status = "idle"
                self.device = None
                self._start_thread = None
                self._stop_thread = None
                self.start_calls = 0
                self.injected = None

            def configured_serial(self):
                return ""

            def active_serial(self):
                return ""

            def set_start_target(self, target):
                self.injected = target

            def get_status(self):
                return {"status": self.status, "running": self.running}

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
        snapshot = _target(family=KIND_MUMU, index=1,
                           actual_serial="emulator-5558",
                           expected_serial="emulator-5556")
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        return_value=snapshot):
            outcome = manager.start_scheduler("Config_1")
        self.assertTrue(outcome.ok)
        fake = fakes["Config_1"]
        self.assertIs(fake.injected, snapshot, "启动边界快照必须注入调度器")
        self.assertEqual(fake.start_calls, 1)
        self.assertEqual(manager.serial_leases()["Config_1"]["serial"], "emulator-5558")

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
                           actual_serial="emulator-5556", expected_serial="emulator-5556")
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

    def test_readiness_uses_passed_target_without_resolving(self):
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

        snapshot = _target()
        service = _Service(snapshot)
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        side_effect=AssertionError("readiness 不应重复解析")):
            readiness = DeviceReadiness(service)
            self.assertIs(readiness.ensure_ready(target=snapshot), service.modules)
        self.assertEqual(service.lazy_calls, 1)
        self.assertEqual(readiness.snapshot()["error"], "")

        conflict = _target(conflict="归属冲突", actual_serial="")
        service2 = _Service(conflict)
        with mock.patch("backend.core.emulator_ports.resolve_target",
                        side_effect=AssertionError("readiness 不应重复解析")):
            readiness2 = DeviceReadiness(service2)
            self.assertIsNone(readiness2.ensure_ready())
        self.assertEqual(service2.lazy_calls, 0)
        self.assertIn("归属冲突", readiness2.snapshot()["error"])

    def test_device_passes_snapshot_to_children(self):
        from backend.core.legacy import Device as device_module

        calls = {}

        class _CM:
            def __init__(self, config, logger, *, target=None, authority=None):
                calls["cm"] = (target, authority)

        class _SM:
            def __init__(self, config, logger, *, serial=""):
                calls["sm"] = serial

        snapshot = _target(actual_serial="emulator-5556")
        fake_authority = object()
        with mock.patch.object(device_module, "ControlManager", _CM), \
                mock.patch.object(device_module, "ScreenManager", _SM):
            dev = device_module.Device(
                _Cfg(**{"模拟器类型": 2, "截图模式": 3, "串口": ""}),
                logging.getLogger("test.device"), target=snapshot,
                authority=fake_authority)
        self.assertIs(calls["cm"][0], snapshot)
        self.assertIs(calls["cm"][1], fake_authority)
        self.assertEqual(calls["sm"], "emulator-5556")
        self.assertEqual(dev.serial, "emulator-5556")

    def test_preview_passes_snapshot_to_temp_device(self):
        from backend.api import device as device_api
        from backend.services.scheduler_manager import get_scheduler_manager

        class _IdleSched:
            status = {"running": False, "starting": False, "stopping": False}
            device = None
            running = False

            def get_status(self):
                return dict(self.status)

        captured = {}

        class _Temp:
            def __init__(self, cfg, logger, *, target=None):
                captured["target"] = target
                self.screen_manager = SimpleNamespace(
                    screencap=lambda: "temp-frame", release=lambda: None)
                self.control_manager = SimpleNamespace(release=lambda: None)

        snapshot = _target()
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3, "串口": ""})
        with mock.patch.object(get_scheduler_manager(), "peek",
                               return_value=_IdleSched()), \
                mock.patch.object(device_api, "_resolved_target",
                                  return_value=snapshot), \
                mock.patch("backend.core.legacy.Device.Device", _Temp):
            frame = device_api._capture_frame("Config_1", cfg)
        self.assertEqual(frame, "temp-frame")
        self.assertIs(captured["target"], snapshot)

    def test_minitouch_blank_auto_uses_snapshot_without_raw_error(self):
        from backend.core.legacy.Control import MiniTouch as mt_module
        from verify_adb_bootstrap import _FakeAdbDevice, _FakeCore

        class _FakeAuthority:
            def resolve_target(self, config):
                raise AssertionError("已有启动快照时不应重新解析目标")

            def resolve_runtime(self, config, current_serial=""):
                return RuntimeResolution(serial=current_serial or "emulator-5556")

        snapshot = _target(actual_serial="emulator-5556")
        cfg = _Cfg(**{"模拟器类型": 2, "截图模式": 3,
                      "MuMu实例索引": 1, "串口": ""})
        logger = logging.getLogger("test.minitouch.snapshot")
        calls = []

        def fake_ensure(serial, logger=None, timeout=None, poll_interval=None):
            calls.append(serial)
            return True

        saved = (mt_module.MiniTouchCore, mt_module.adb,
                 mt_module.ensure_adb_device, mt_module._INIT_WAIT_TIMEOUTS,
                 mt_module._INIT_RETRY_INTERVAL)
        try:
            mt_module.MiniTouchCore = _FakeCore
            mt_module.adb = SimpleNamespace(device=lambda serial: _FakeAdbDevice())
            mt_module.ensure_adb_device = fake_ensure
            mt_module._INIT_WAIT_TIMEOUTS = (0.05, 0.05, 0.05)
            mt_module._INIT_RETRY_INTERVAL = 0.01
            ctrl = mt_module.MiniTouch(
                cfg, logger, target=snapshot, authority=_FakeAuthority())
            self.assertEqual(ctrl.serial, "emulator-5556")
            self.assertTrue(calls and all(s == "emulator-5556" for s in calls))
            ctrl.release()
        finally:
            (mt_module.MiniTouchCore, mt_module.adb,
             mt_module.ensure_adb_device, mt_module._INIT_WAIT_TIMEOUTS,
             mt_module._INIT_RETRY_INTERVAL) = saved

    def test_minitouch_conflict_snapshot_fails_before_device_init(self):
        from backend.core.legacy.Control import MiniTouch as mt_module

        class _FakeAuthority:
            def resolve_target(self, config):
                raise AssertionError("不应重新解析")

            def resolve_runtime(self, config, current_serial=""):
                return RuntimeResolution(serial=current_serial)

        snapshot = _target(conflict="手动串口与实例绑定冲突",
                           actual_serial="emulator-5556")
        called = []
        saved = mt_module.ensure_adb_device
        try:
            mt_module.ensure_adb_device = lambda *a, **k: called.append(1) or True
            with self.assertRaises(mt_module.MiniTouchInitError) as ctx:
                mt_module.MiniTouch(
                    _Cfg(**{"模拟器类型": 2, "截图模式": 3, "串口": ""}),
                    logging.getLogger("test.minitouch.conflict"),
                    target=snapshot, authority=_FakeAuthority())
            self.assertIn("手动串口与实例绑定冲突", str(ctx.exception))
            self.assertEqual(called, [])
        finally:
            mt_module.ensure_adb_device = saved

    def test_resolver_alias_ownership_unit(self):
        bindings = [EmulatorBinding(KIND_MUMU, 1, "emulator-5556",
                                    source="process", port=5556)]
        cfg = _Cfg(**{"模拟器类型": 1, "截图模式": 4,
                      "雷电实例索引": 0, "串口": "127.0.0.1:5557"})
        target = resolve_target(cfg, bindings=bindings,
                                states={"127.0.0.1:5557": "device"})
        self.assertTrue(target.conflict)
        self.assertIn("MuMu", target.conflict)


class MigrationTest(unittest.TestCase):
    def _write(self, path: Path, data: dict):
        path.write_text(json.dumps(data, ensure_ascii=False, indent=4),
                        encoding="utf-8")

    def test_clear_legacy_mumu_serials_only_targets_mumu(self):
        from backend.services.config_service import clear_legacy_mumu_serials

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self._write(folder / "Config_mumu.json",
                        {"模拟器类型": 2, "截图模式": 3, "串口": "emulator-5556"})
            self._write(folder / "Config_old_auto_mumu.json",
                        {"模拟器类型": 0, "截图模式": 3, "串口": "emulator-5558"})
            self._write(folder / "Config_ld.json",
                        {"模拟器类型": 1, "截图模式": 4, "串口": "emulator-5560"})
            self._write(folder / "Config_other.json",
                        {"模拟器类型": 3, "截图模式": 0, "串口": "127.0.0.1:5555"})
            self._write(folder / "Config_blank.json",
                        {"模拟器类型": 2, "截图模式": 3, "串口": ""})
            self._write(folder / "Config_bad.json", {"模拟器类型": 2, "串口": "x"})
            (folder / "Config_broken.json").write_text("{not-json", encoding="utf-8")
            migrated = clear_legacy_mumu_serials(folder)
            self.assertEqual(sorted(migrated),
                             ["Config_bad", "Config_mumu", "Config_old_auto_mumu"])
            for name in ("Config_mumu", "Config_old_auto_mumu", "Config_bad"):
                data = json.loads((folder / f"{name}.json").read_text(encoding="utf-8"))
                self.assertEqual(data.get("串口"), "")
            ld = json.loads((folder / "Config_ld.json").read_text(encoding="utf-8"))
            self.assertEqual(ld["串口"], "emulator-5560")
            other = json.loads((folder / "Config_other.json").read_text(encoding="utf-8"))
            self.assertEqual(other["串口"], "127.0.0.1:5555")
            self.assertIn("Config_broken.json", {p.name for p in folder.iterdir()})

    def test_migration_marker_once_and_new_manual_mumu_preserved(self):
        from backend.services import config_service as cs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / "config"
            log_dir = root / "log"
            config_dir.mkdir(parents=True)
            target_file = config_dir / "Config_2.json"
            self._write(target_file,
                        {"模拟器类型": 2, "截图模式": 3, "串口": "emulator-5556"})

            def fake_real(rel):
                return str(root / rel)

            records = []

            class _Handler(logging.Handler):
                def emit(self, record):
                    records.append(record.getMessage())

            handler = _Handler()
            logger = logging.getLogger("ConfigService")
            logger.addHandler(handler)
            old_level = logger.level
            logger.setLevel(logging.INFO)
            try:
                with mock.patch.dict(os.environ, {"XUAN_STATE_DIR": str(root / "state")}), \
                        mock.patch("backend.utils.get_real_path", side_effect=fake_real), \
                        mock.patch.object(cs, "get_real_path", side_effect=fake_real):
                    cs.ConfigService(config_dir=str(config_dir))
                    data = json.loads(target_file.read_text(encoding="utf-8"))
                    self.assertEqual(data.get("串口"), "")
                    state_file = root / "state" / "migration.json"
                    self.assertTrue(state_file.is_file(), "一次性迁移应写 state/migration.json")
                    from backend.runtime.legacy_migration import load_config_migrations
                    migration_records = load_config_migrations(config_dir)
                    rec = migration_records[cs.ConfigService._MIGRATION_MUMU_KEY]["configs"]["Config_2"]
                    self.assertEqual(rec["version"], 1)
                    self.assertFalse((log_dir / cs.ConfigService._MUMU_SERIAL_AUTO_MARKER).exists(),
                                     "新写入不再使用旧日志根 marker")
                    self.assertTrue(any("清空旧 MuMu" in m and "Config_2" in m
                                        for m in records), records)

                    # 用户升级后手动填写的 MuMu 兜底串口，不应被第二次启动清掉
                    self._write(target_file,
                                {"模拟器类型": 2, "截图模式": 3,
                                 "串口": "emulator-5558"})
                    cs.ConfigService(config_dir=str(config_dir))
                    data = json.loads(target_file.read_text(encoding="utf-8"))
                    self.assertEqual(data.get("串口"), "emulator-5558",
                                     "一次性迁移后新手动 MuMu 串口必须保留")
            finally:
                logger.removeHandler(handler)
                logger.setLevel(old_level)


if __name__ == "__main__":
    unittest.main(verbosity=2)
