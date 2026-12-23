# -*- coding: utf-8 -*-
"""adb 冷启动 / 预检语义 / 启动重试 回归（2026-12-05）

背景（现场证据见 docs/optimization-plan-memory-ocr-adb.md §3）：
程序退出会 `adb kill-server`，下次首次访问 adb 要付 3.0~5.5s 冷启动；这段时间
`adb devices` 返回空列表，于是
1）预检把"还没扫到设备"误判成"串口未在 adb 设备列表中发现"，前端直接拦下、
   **连 start 都不发**（用户感受：第一次点启动立刻失败、过一会再点就好）；
2）`SchedulerService.start()` 在 `device.device_ready == False` 时零重试 → 400，
   与"已在启动中"共用同一句"启动失败，请检查设备连接"。

本脚本钉住修复后的行为（全部离线，不需要设备/模拟器）：
- `adb_keeper` 预热：命令顺序、幂等、失败只记录不外抛、异步不阻塞；
- `ensure_adb_device` 的重扫策略：只有"设备列表完全为空"才允许重扫；
- 预检分类：设备列表为空 → 只有警告（不拦启动）；列表非空但缺目标串口 → error；
- `StartOutcome`：已在运行返回 already_running（而不是普通的"失败"）；
- `Device` 判空：截图实例构造失败时 device_ready/screen_cap 不抛 AttributeError。
"""
from _factories import bare_new
import asyncio
import logging
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

logging.basicConfig(level=logging.CRITICAL)
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PROJECT_ROOT))


# ---------------------------------------------------------------- adb_keeper
class AdbKeeperWarmUpTest(unittest.TestCase):

    def setUp(self):
        from backend.runtime import adb_keeper
        self.keeper = adb_keeper
        adb_keeper.reset_for_tests()
        self.addCleanup(adb_keeper.reset_for_tests)

    def test_parse_devices_ignores_header_and_blank(self):
        output = (
            "List of devices attached\n"
            "emulator-5560\tdevice\n"
            "\n"
            "emulator-5556\toffline\n"
        )
        self.assertEqual(self.keeper.parse_devices(output),
                         ["emulator-5560"],
                         "只有 state=device 才算在线；offline 不得进入在线列表")
        self.assertEqual(self.keeper.parse_devices(""), [])

    def test_run_adb_forces_utf8_decoding(self):
        """adb 的本地化输出可能不是 GBK；subprocess 不能落回系统 codec。"""
        captured = {}

        def _fake_run(cmd, **kwargs):
            captured.update(kwargs)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(self.keeper.subprocess, "run", _fake_run):
            self.keeper._run_adb("devices", timeout=1)
        self.assertEqual(captured.get("encoding"), "utf-8")
        self.assertEqual(captured.get("errors"), "replace")
        self.assertTrue(captured.get("text"))

    def test_warm_up_runs_start_server_then_devices_then_connect(self):
        calls = []

        def _fake_run(*args, timeout):
            calls.append(args)
            if args[0] == "devices":
                return subprocess.CompletedProcess(
                    list(args), 0,
                    "List of devices attached\nemulator-5560\tdevice\n", "")
            return subprocess.CompletedProcess(list(args), 0, "", "")

        with mock.patch.object(self.keeper, "_run_adb", _fake_run), \
                mock.patch.object(self.keeper, "adb_server_listening",
                                  lambda *a, **k: False), \
                mock.patch.object(self.keeper, "collect_config_serials",
                                  lambda: ["127.0.0.1:5555"]):
            self.assertTrue(self.keeper.warm_up())

        self.assertEqual(calls[0], ("start-server",))
        self.assertEqual(calls[1], ("devices",))
        self.assertIn(("connect", "127.0.0.1:5555"), calls)
        snap = self.keeper.snapshot()
        self.assertTrue(snap["warmed"])
        self.assertFalse(snap["warming"])
        self.assertIn("emulator-5560", snap["devices"])
        self.assertEqual(snap["error"], "")

    def test_warm_up_is_idempotent(self):
        calls = []

        def _fake_run(*args, timeout):
            calls.append(args)
            if args[0] == "devices":
                return subprocess.CompletedProcess(
                    list(args), 0,
                    "List of devices attached\nemulator-5560\tdevice\n", "")
            return subprocess.CompletedProcess(list(args), 0, "", "")

        with mock.patch.object(self.keeper, "_run_adb", _fake_run), \
                mock.patch.object(self.keeper, "adb_server_listening",
                                  lambda *a, **k: True), \
                mock.patch.object(self.keeper, "collect_config_serials", lambda: []):
            self.assertTrue(self.keeper.warm_up(wait_first_device=0))
            self.assertTrue(self.keeper.warm_up())  # 已预热：直接 True

        self.assertEqual(sum(1 for c in calls if c[0] == "start-server"), 1,
                         "已预热后不应重复 start-server")

    def test_warm_up_waits_for_async_port_scan(self):
        """刚起的 server 端口扫描是异步的：第一次 devices 可能为空，预热要等一次。"""
        calls = []

        def _fake_run(*args, timeout):
            calls.append(args)
            if args[0] == "devices":
                # 第一次空、第二次才出现设备（本机实测就是这样）
                if sum(1 for c in calls if c[0] == "devices") == 1:
                    return subprocess.CompletedProcess(list(args), 0, "", "")
                return subprocess.CompletedProcess(
                    list(args), 0,
                    "List of devices attached\nemulator-5560\tdevice\n", "")
            return subprocess.CompletedProcess(list(args), 0, "", "")

        with mock.patch.object(self.keeper, "_run_adb", _fake_run), \
                mock.patch.object(self.keeper, "adb_server_listening",
                                  lambda *a, **k: False), \
                mock.patch.object(self.keeper, "collect_config_serials", lambda: []):
            started = time.perf_counter()
            self.assertTrue(self.keeper.warm_up(wait_first_device=3.0))
            elapsed = time.perf_counter() - started

        self.assertGreaterEqual(sum(1 for c in calls if c[0] == "devices"), 2,
                                "设备列表为空时应再轮询一次")
        self.assertLess(elapsed, 3.0, "等到设备后应立即结束，不应耗满预算")
        self.assertIn("emulator-5560", self.keeper.snapshot()["devices"])

    def test_warm_up_without_adb_records_error_but_does_not_raise(self):
        def _fake_run(*args, timeout):
            raise FileNotFoundError("adb 不存在")

        with mock.patch.object(self.keeper, "_run_adb", _fake_run), \
                mock.patch.object(self.keeper, "adb_server_listening",
                                  lambda *a, **k: False):
            self.assertFalse(self.keeper.warm_up())
        snap = self.keeper.snapshot()
        self.assertIn("adb", snap["error"])
        self.assertFalse(snap["warmed"])

    def test_warm_up_async_does_not_block(self):
        started = threading.Event()
        release = threading.Event()

        def _slow_warm_up(**kwargs):
            started.set()
            release.wait(timeout=5)
            return True

        with mock.patch.object(self.keeper, "warm_up", _slow_warm_up):
            t0 = time.perf_counter()
            self.assertTrue(self.keeper.warm_up_async())
            elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 1.0, "warm_up_async 必须立即返回（后台线程预热）")
        self.assertTrue(started.wait(timeout=5), "后台线程应当真的开始预热")
        release.set()

    def test_warm_up_async_skips_when_busy_or_done(self):
        self.keeper._warming = True
        try:
            self.assertFalse(self.keeper.warm_up_async(), "正在预热时不应重复起线程")
        finally:
            self.keeper._warming = False
        self.keeper._warmed = True
        try:
            self.assertFalse(self.keeper.warm_up_async(), "已预热时不应重复起线程")
        finally:
            self.keeper._warmed = False

    def test_main_lifespan_starts_warm_up(self):
        src = (_PROJECT_ROOT / "backend" / "main.py").read_text(encoding="utf-8")
        self.assertIn("warm_up_async", src,
                      "lifespan 必须触发 adb 预热（否则冷启动假失败会回来）")


# ------------------------------------------------------- ensure_adb_device
class _FakeDeviceInfo:
    def __init__(self, serial, state):
        self.serial = serial
        self.state = state


class _FakeAdb:
    """adbutils.adb 的最小替身（只覆盖 ensure_adb_device 用到的接口）。"""

    def __init__(self, states):
        self._states = states
        self.kill_calls = 0

    def list(self):
        return [_FakeDeviceInfo(s, st) for s, st in self._states.items()]

    def server_kill(self):
        self.kill_calls += 1
        self._states = {}


class EnsureAdbDeviceRescanTest(unittest.TestCase):

    def _run(self, states, serial="emulator-5560", **kwargs):
        from backend.core.legacy.Control import adb_bootstrap
        fake = _FakeAdb(dict(states))
        fake_module = mock.MagicMock()
        fake_module.adb = fake
        with mock.patch.dict(sys.modules, {"adbutils": fake_module}), \
                mock.patch.object(adb_bootstrap, "RESCAN_AFTER", 0.05), \
                mock.patch("backend.runtime.adb_env.ensure_bundled_adb", lambda: ""):
            ready = adb_bootstrap.ensure_adb_device(
                serial, timeout=0.4, poll_interval=0.05, **kwargs)
        return ready, fake

    def test_rescan_when_device_list_is_empty(self):
        ready, fake = self._run({}, allow_rescan=False,
                                allow_rescan_when_empty=True)
        self.assertFalse(ready)
        self.assertEqual(fake.kill_calls, 1,
                         "设备列表完全为空时应允许重扫一次（空列表说明没有别人在用 adb）")

    def test_no_rescan_when_flag_disabled(self):
        ready, fake = self._run({}, allow_rescan=False,
                                allow_rescan_when_empty=False)
        self.assertFalse(ready)
        self.assertEqual(fake.kill_calls, 0, "显式关闭时不应重扫")

    def test_no_rescan_when_other_devices_present(self):
        ready, fake = self._run({"emulator-5556": "device"}, serial="emulator-5560",
                                allow_rescan=False, allow_rescan_when_empty=True)
        self.assertFalse(ready)
        self.assertEqual(fake.kill_calls, 0,
                         "列表非空（有别人的设备）时不允许重扫，避免打断其他配置")

    def test_ready_immediately_without_rescan(self):
        ready, fake = self._run({"emulator-5560": "device"},
                                allow_rescan=False, allow_rescan_when_empty=True)
        self.assertTrue(ready)
        self.assertEqual(fake.kill_calls, 0)


# --------------------------------------------------------------- 预检分类
class _FakeCfg:
    def __init__(self, values):
        self._values = values

    def get_config(self, key, default=None):
        return self._values.get(key, default)


class PrecheckClassificationTest(unittest.TestCase):

    def _precheck(self, serials, mode=2, serial="emulator-5560", resolved=None):
        from backend.api import scheduler as sched_api
        from backend.core.serial_authority import (
            SerialAuthority, reset_serial_authority,
        )
        cfg = _FakeCfg({"串口": serial, "截图模式": mode})
        class _Target:
            conflict = ""
            note = ""
            actual_serial = serial
        target = resolved if resolved is not None else _Target()
        authority = SerialAuthority(
            process_probe=lambda: [],
            adb_probe=lambda: {s: "device" for s in serials})
        if resolved is not None:
            authority.resolve_target = lambda *a, **k: target
        reset_serial_authority(authority)
        try:
            with mock.patch("backend.core.legacy.Control.adb_bootstrap.ensure_adb_device",
                            lambda *a, **k: False):
                return sched_api._precheck_serial(cfg)
        finally:
            reset_serial_authority()

    def test_empty_adb_list_is_transient_warning_not_error(self):
        errors, warnings = self._precheck([])
        self.assertEqual(errors, [],
                         "adb 冷启动（设备列表为空）不能拦下启动，否则就是'第一次必失败'")
        self.assertTrue(any("冷启动" in w for w in warnings), warnings)

    def test_missing_serial_in_non_empty_list_is_error(self):
        errors, _ = self._precheck(["emulator-5556"])
        self.assertTrue(errors, "列表里有别的设备却缺目标串口 → 这是配置问题，必须拦")
        self.assertIn("emulator-5560", errors[0])
        self.assertIn("格式正确", errors[0])
        self.assertIn("设备不存在", errors[0])

    def test_empty_serial_is_fill_serial_error(self):
        errors, _ = self._precheck([], serial="")
        self.assertTrue(errors)
        self.assertIn("填写串口", errors[0])

    def test_auto_ld_empty_serial_uses_resolved_serial(self):
        from types import SimpleNamespace
        target = SimpleNamespace(conflict="", note="",
                                 actual_serial="emulator-5560", family="ld")
        errors, _warnings = self._precheck(
            ["emulator-5560"], mode=4, serial="", resolved=target)
        self.assertEqual(errors, [],
                         "雷电留空=自动时先用解析出的串口预检，不能报未填写串口")

    def test_auto_ld_unresolved_serial_reports_note(self):
        from types import SimpleNamespace
        target = SimpleNamespace(
            conflict="", actual_serial="", family="ld",
            note="无法按雷电实例索引 1000 推算串口；请手动填写")
        errors, _warnings = self._precheck([], mode=4, serial="", resolved=target)
        self.assertTrue(errors)
        self.assertIn("无法按雷电实例索引", errors[0])

    def test_invalid_serial_format_is_distinct_error(self):
        errors, _ = self._precheck([], serial="emulator-abc")
        self.assertTrue(errors)
        self.assertIn("格式不正确", errors[0])
        self.assertNotIn("设备不存在", errors[0])

    def test_mumu_ld_mode_downgrades_to_warning(self):
        from types import SimpleNamespace
        for mode in (3, 4):
            with self.subTest(mode=mode):
                target = SimpleNamespace(
                    conflict="", note="", actual_serial="emulator-5560",
                    family="mumu" if mode == 3 else "ld",
                    adb_online=False, online_serial="", running=True)
                errors, warnings = self._precheck(
                    ["emulator-5556"], mode=mode, resolved=target)
                self.assertEqual(
                    errors, [],
                    "已确认实际监听端口但 ADB 尚未在线：交由启动等待，不判串口归属冲突")
                self.assertTrue(warnings)
                self.assertTrue(any("实际监听端口" in w for w in warnings))

    def test_precheck_cache_only_stores_success(self):
        src = (_PROJECT_ROOT / "backend" / "api" / "scheduler.py").read_text(
            encoding="utf-8")
        self.assertIn('if result["ok"]:', src,
                      "预检缓存必须只存通过结果（失败缓存会让重试复用旧错误）")
        self.assertIn("_precheck_cache.pop(config_id, None)", src)


# ----------------------------------------------------------- StartOutcome
class StartOutcomeTest(unittest.TestCase):

    def test_already_running_is_not_reported_as_failure(self):
        from backend.services.scheduler_service import SchedulerService

        sched = bare_new(SchedulerService)
        sched._lock = threading.Lock()
        sched.running = True
        outcome = sched.start_with_outcome()
        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.already_running,
                        '已在运行必须与"设备连不上"区分（API 回 409）')
        self.assertIn("正在启动", outcome.detail)

    def test_start_wraps_outcome(self):
        from backend.services import scheduler_service as mod

        src = (_PROJECT_ROOT / "backend" / "services" / "scheduler_service.py").read_text(
            encoding="utf-8")
        self.assertIn("def start_with_outcome", src)
        self.assertIn("outcome = self.start_with_outcome()", src)
        self.assertIn("_mark_start_failed()", src,
                      "start() 失败时必须收敛 running 快照，不能只改 self.running")
        self.assertTrue(hasattr(mod, "StartOutcome"))
        self.assertTrue(hasattr(mod, "DEVICE_READY_MAX_ATTEMPTS"))

    def test_api_maps_already_running_to_409(self):
        src = (_PROJECT_ROOT / "backend" / "api" / "scheduler.py").read_text(
            encoding="utf-8")
        self.assertIn("status_code=409", src)
        self.assertIn("scheduler_manager.start_scheduler(", src)


class StartOutcomeApiTest(unittest.TestCase):
    """`POST /scheduler/start` 的状态码映射（用假调度器，不碰真设备）"""

    def _call(self, outcome):
        from fastapi import HTTPException

        from backend.api import scheduler as api
        from backend.services.scheduler_service import StartOutcome

        try:
            # 串口租约在 Manager 内；这里只验证路由的状态码映射，不碰设备。
            with mock.patch.object(api.scheduler_manager,
                                   "start_scheduler", return_value=outcome):
                return asyncio.run(api.start_scheduler("Config_unittest"))
        except HTTPException as e:
            return ("http_error", e.status_code, e.detail)
        finally:
            assert StartOutcome is not None

    def test_success_returns_ok(self):
        from backend.services.scheduler_service import StartOutcome
        result = self._call(StartOutcome(ok=True))
        self.assertEqual(result.status_code, 202,
                         "受理成功应回 202（不再是阻塞到启动完成的 200）")
        self.assertIn(b'"accepted":true', result.body)

    def test_already_running_maps_to_409(self):
        from backend.services.scheduler_service import StartOutcome
        result = self._call(StartOutcome(
            ok=False, code="already_running", detail="调度器正在启动或已在运行中"))
        self.assertEqual(result[0], "http_error")
        self.assertEqual(result[1], 409, "重复点击必须回 409，而不是错误的 400")

    def test_device_not_ready_maps_to_400_with_detail(self):
        from backend.services.scheduler_service import StartOutcome
        result = self._call(StartOutcome(
            ok=False, code="device_not_ready", detail="设备未就绪（已等待并重试）"))
        self.assertEqual(result[0], "http_error")
        self.assertEqual(result[1], 400)
        self.assertIn("设备未就绪", result[2])

    def test_serial_conflict_maps_to_409_with_detail(self):
        from backend.services.scheduler_service import StartOutcome
        result = self._call(StartOutcome(
            ok=False, code="serial_conflict",
            detail="串口 emulator-5560 已被配置 Config_2 的调度器占用"))
        self.assertEqual(result[0], "http_error")
        self.assertEqual(result[1], 409)
        self.assertIn("串口", result[2])


# ------------------------------------------------------------------ Device
class DeviceGuardTest(unittest.TestCase):

    def _device(self):
        from backend.core.legacy.Device import Device
        device = bare_new(Device)
        device.control_manager = None
        device.screen_manager = None
        return device

    def test_missing_managers_do_not_raise(self):
        device = self._device()
        self.assertFalse(device.device_ready)
        self.assertIsNone(device.screen_cap())
        self.assertFalse(device.rotated)
        self.assertFalse(device.click(10, 10))
        self.assertFalse(device.swipe((10, 10), (20, 20)))

    def test_init_records_init_error_and_defaults_none(self):
        src = (_PROJECT_ROOT / "backend" / "core" / "legacy" / "Device.py").read_text(
            encoding="utf-8")
        self.assertIn("self.control_manager = None", src)
        self.assertIn("self.screen_manager = None", src)
        self.assertIn("self.init_error", src,
                      "初始化异常必须留痕，供调度器给出明确错误（而不是 500）")
        self.assertIn("if self.control_manager is None or self.screen_manager is None",
                      src)

    def test_scheduler_uses_device_init_error(self):
        src = (_PROJECT_ROOT / "backend" / "services" / "scheduler_service.py").read_text(
            encoding="utf-8")
        self.assertIn('getattr(self.device, "init_error", "")', src,
                      "设备未就绪时应把 Device.init_error 带进错误提示")


if __name__ == "__main__":
    unittest.main(verbosity=2)
