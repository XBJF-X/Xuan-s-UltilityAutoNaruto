# -*- coding: utf-8 -*-
"""ClickEngine 健康巡检回归（2026-12-15 P1；2026-12-21 增加设备端进程/socket 探针）。

- 健康控制实例长时间运行：不因 180s 生命周期无条件重建；
- 会话启动/30s 巡检探测失败：才重建并切换新实例；重建后探测仍失败要停止会话；
- MiniTouch.probe_alive 在坏 socket 上返回 False，不抛异常；
- 探针新增：socket EOF（select+MSG_PEEK，不消费数据）、设备端
  `pidof minitouch` 与握手 PID 对齐；adb 查询失败/命令不可用按未知不误杀；
  失败上报 control_health。
"""
import os
import socket
import sys
import threading
import time
import unittest
from unittest import mock

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from backend.core.control_health import control_health  # noqa: E402
from backend.core.legacy.Control import clicker_engine as ce  # noqa: E402
from backend.core.legacy.Control.MiniTouch import MiniTouch  # noqa: E402


class _Logger:
    def __init__(self):
        self.texts = []

    def getChild(self, _name):
        return self

    def _add(self, level, msg, *args):
        try:
            self.texts.append(msg % args if args else str(msg))
        except Exception:
            self.texts.append(str(msg))

    def debug(self, msg, *args):
        self._add("DEBUG", msg, *args)

    def info(self, msg, *args):
        self._add("INFO", msg, *args)

    def warning(self, msg, *args):
        self._add("WARNING", msg, *args)

    def error(self, msg, *args):
        self._add("ERROR", msg, *args)


class _ProbeCore:
    def __init__(self, fail=False):
        self.fail = fail
        self.sends = []

    def send(self, command):
        self.sends.append(command)
        if self.fail:
            raise OSError(10054, "remote closed")
        return b""


class ProbeAliveTest(unittest.TestCase):
    def _mt(self, fail=False):
        mt = MiniTouch.__new__(MiniTouch)
        mt.logger = _Logger()
        mt.serial = "emulator-5556"
        mt._released = False
        mt._shutdown_requested = threading.Event()
        mt._core_lock = threading.RLock()
        mt._mt_core = _ProbeCore(fail=fail)
        # 避免对象 GC 时 __del__ 走真实 release 路径
        self.addCleanup(setattr, mt, "_released", True)
        return mt

    def test_probe_alive_true(self):
        mt = self._mt()
        self.assertTrue(mt.probe_alive())
        self.assertEqual(mt._mt_core.sends, ["c\n"])

    def test_probe_alive_false_on_dead_socket(self):
        mt = self._mt(fail=True)
        self.assertFalse(mt.probe_alive())

    def test_probe_alive_false_when_not_ready(self):
        mt = self._mt()
        mt._mt_core = None
        self.assertFalse(mt.probe_alive())


class _ProbeCoreWithState:
    """可配置 client / pid 的假核心（探测测试用）。"""

    def __init__(self, *, pid="10159", client=None, fail=False):
        self.pid = pid
        self.client = client
        self.fail = fail
        self.sends = []

    def send(self, command):
        self.sends.append(command)
        if self.fail:
            raise OSError(10054, "remote closed")
        return b""


class _FakeAdbShell:
    def __init__(self, output="", error=None):
        self.output = output
        self.error = error
        self.calls = []

    def shell(self, command):
        self.calls.append(command)
        if self.error is not None:
            raise self.error
        return self.output


class ProbeAliveExtendedTest(unittest.TestCase):
    """2026-12-21 探针增强：EOF + pidof/PID + control_health。"""

    SERIAL = "emulator-5557"

    def setUp(self):
        control_health.reset()
        self.addCleanup(control_health.reset)

    def _mt(self, core, adb=None):
        mt = MiniTouch.__new__(MiniTouch)
        mt.logger = _Logger()
        mt.serial = self.SERIAL
        mt._released = False
        mt._shutdown_requested = threading.Event()
        mt._core_lock = threading.RLock()
        mt._mt_core = core
        if adb is not None:
            mt.adb = adb
        self.addCleanup(setattr, mt, "_released", True)
        return mt

    def test_passes_with_matching_device_pid(self):
        core = _ProbeCoreWithState(pid="10159")
        adb = _FakeAdbShell("10159\n")
        mt = self._mt(core, adb)
        self.assertTrue(mt.probe_alive())
        self.assertEqual(core.sends, ["c\n"])
        self.assertEqual(adb.calls, ["pidof minitouch"])
        self.assertTrue(control_health.snapshot(self.SERIAL).ok)

    def test_fails_when_device_process_missing(self):
        core = _ProbeCoreWithState(pid="10159")
        mt = self._mt(core, _FakeAdbShell(""))
        self.assertFalse(mt.probe_alive())
        snap = control_health.snapshot(self.SERIAL)
        self.assertFalse(snap.ok)
        self.assertIn("无 minitouch 进程", snap.reason)
        self.assertTrue(any("健康探测失败" in t and "无 minitouch 进程" in t
                            for t in mt.logger.texts), mt.logger.texts)

    def test_fails_on_pid_mismatch(self):
        core = _ProbeCoreWithState(pid="10159")
        mt = self._mt(core, _FakeAdbShell("20222"))
        self.assertFalse(mt.probe_alive())
        snap = control_health.snapshot(self.SERIAL)
        self.assertFalse(snap.ok)
        self.assertIn("不一致", snap.reason)
        self.assertIn("10159", snap.reason)
        self.assertIn("20222", snap.reason)

    def test_fails_on_multiple_device_processes(self):
        core = _ProbeCoreWithState(pid="10159")
        mt = self._mt(core, _FakeAdbShell("10159 20222"))
        self.assertFalse(mt.probe_alive())
        snap = control_health.snapshot(self.SERIAL)
        self.assertFalse(snap.ok)
        self.assertIn("多个 minitouch 进程", snap.reason)

    def test_pidof_query_error_is_unknown_not_failure(self):
        core = _ProbeCoreWithState(pid="10159")
        mt = self._mt(core, _FakeAdbShell(error=RuntimeError("adb busy")))
        self.assertTrue(mt.probe_alive(), "adb 查询失败不能误判健康连接为死")
        self.assertTrue(any("跳过设备端进程校验" in t for t in mt.logger.texts))
        self.assertTrue(control_health.snapshot(self.SERIAL).ok)

    def test_pidof_command_unavailable_is_unknown(self):
        core = _ProbeCoreWithState(pid="10159")
        mt = self._mt(core, _FakeAdbShell("/system/bin/sh: pidof: not found\n"))
        self.assertTrue(mt.probe_alive())
        self.assertTrue(control_health.snapshot(self.SERIAL).ok)

    def test_detects_peer_eof_before_send(self):
        client, peer = socket.socketpair()
        self.addCleanup(client.close)
        peer.close()
        core = _ProbeCoreWithState(client=client)
        mt = self._mt(core, _FakeAdbShell("10159"))
        self.assertFalse(mt.probe_alive())
        self.assertEqual(core.sends, [], "EOF 已在发送前发现，不应再 send")
        snap = control_health.snapshot(self.SERIAL)
        self.assertFalse(snap.ok)
        self.assertIn("EOF", snap.reason)
        self.assertTrue(any("健康探测失败" in t and "EOF" in t
                            for t in mt.logger.texts))

    def test_open_idle_socket_is_healthy(self):
        client, peer = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(peer.close)
        core = _ProbeCoreWithState(client=client)
        mt = self._mt(core, _FakeAdbShell("10159"))
        self.assertTrue(mt.probe_alive())
        self.assertEqual(core.sends, ["c\n"])

    def test_pending_socket_data_is_not_consumed_or_false_failure(self):
        client, peer = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(peer.close)
        peer.sendall(b"x")
        core = _ProbeCoreWithState(client=client)
        mt = self._mt(core, _FakeAdbShell("10159"))
        self.assertTrue(mt.probe_alive())
        self.assertEqual(core.sends, ["c\n"])
        self.assertEqual(client.recv(1), b"x", "MSG_PEEK 不能消费待读数据")

    def test_send_failure_reports_probe_failure(self):
        core = _ProbeCoreWithState(pid="10159", fail=True)
        mt = self._mt(core, _FakeAdbShell("10159"))
        self.assertFalse(mt.probe_alive())
        snap = control_health.snapshot(self.SERIAL)
        self.assertFalse(snap.ok)
        self.assertIn("commit 发送失败", snap.reason)

    def test_check_single_minitouch_shares_pid_query(self):
        core = _ProbeCoreWithState(pid="10159")
        self.assertEqual(self._mt(core, _FakeAdbShell("10159"))._check_single_minitouch(), 1)
        mt_two = self._mt(core, _FakeAdbShell("10159 20222"))
        self.assertEqual(mt_two._check_single_minitouch(), 2)
        self.assertTrue(any("同时存在 2 个 minitouch 进程" in t
                            for t in mt_two.logger.texts))
        self.assertEqual(self._mt(core, _FakeAdbShell(""))._check_single_minitouch(), 0)
        self.assertEqual(
            self._mt(core, _FakeAdbShell(error=RuntimeError("no adb")))._check_single_minitouch(),
            -1)


class _FakeControl:
    def __init__(self, healthy=True):
        self.ready = True
        self.healthy = healthy
        self.max_contacts = 10
        self.batches = 0
        self.released = 0
        self.lifted = 0

    def probe_alive(self):
        return bool(self.healthy)

    def convert_point(self, x, y):
        return x, y

    def tap_command_batch(self, raw_points, command):
        self.batches += 1
        return True

    def up_all_contacts(self):
        self.lifted += 1
        return True

    def detach(self):
        self._detached = True

    def release(self):
        self.released += 1


class _FakeManager:
    def __init__(self, control):
        self._control = control
        self.create_calls = 0

    def get_current_control(self):
        return self._control

    def replace_current_control(self, control):
        old = self._control
        self._control = control
        return old

    def create_control_instance(self):
        self.create_calls += 1
        return _FakeControl(healthy=True)


class _FakeDevice:
    def __init__(self, manager):
        self.control_manager = manager

    def regularize_coordinate(self, x, y):
        return x, y


class ClickEngineHealthTest(unittest.TestCase):
    def _make_engine(self, healthy=True):
        control = _FakeControl(healthy=healthy)
        manager = _FakeManager(control)
        device = _FakeDevice(manager)
        engine = ce.ClickEngine(device, "emulator-5556", _Logger())
        self.addCleanup(self._shutdown, engine)
        return engine, control, manager

    @staticmethod
    def _shutdown(engine):
        try:
            engine.shutdown(timeout=1.0)
        except Exception:
            pass

    def _run_briefly(self, engine, seconds=0.35):
        session = engine.register()
        session.begin([(100, 200)])
        time.sleep(seconds)
        session.stop()
        engine.unregister(session)

    def test_healthy_control_is_not_rebuilt(self):
        old_interval = ce.HEALTH_CHECK_INTERVAL
        ce.HEALTH_CHECK_INTERVAL = 0.1
        try:
            with mock.patch.object(ce, "_resolve_tap_interval_seconds", lambda: 0.05):
                engine, control, manager = self._make_engine(healthy=True)
                self._run_briefly(engine, 0.4)
            self.assertEqual(manager.create_calls, 0, "健康实例不应被重建")
            self.assertGreater(control.batches, 0)
        finally:
            ce.HEALTH_CHECK_INTERVAL = old_interval

    def test_unhealthy_control_is_rebuilt_at_session_start(self):
        old_interval = ce.HEALTH_CHECK_INTERVAL
        ce.HEALTH_CHECK_INTERVAL = 0.1
        try:
            with mock.patch.object(ce, "_resolve_tap_interval_seconds", lambda: 0.05):
                engine, control, manager = self._make_engine(healthy=False)
                self._run_briefly(engine, 0.35)
            self.assertGreaterEqual(manager.create_calls, 1, "会话启动探测失败应重建")
            self.assertGreaterEqual(control.lifted, 1, "重建前应抬起触点")
        finally:
            ce.HEALTH_CHECK_INTERVAL = old_interval

    def test_session_stops_when_rebuilt_control_still_unhealthy(self):
        old_interval = ce.HEALTH_CHECK_INTERVAL
        ce.HEALTH_CHECK_INTERVAL = 0.1
        try:
            class _BadManager(_FakeManager):
                def create_control_instance(self):
                    self.create_calls += 1
                    return _FakeControl(healthy=False)

            control = _FakeControl(healthy=False)
            manager = _BadManager(control)
            engine = ce.ClickEngine(_FakeDevice(manager), "emulator-5556", _Logger())
            self.addCleanup(self._shutdown, engine)
            with mock.patch.object(ce, "_resolve_tap_interval_seconds", lambda: 0.05):
                session = engine.register()
                session.begin([(100, 200)])
                deadline = time.perf_counter() + 1.5
                while session.running and time.perf_counter() < deadline:
                    time.sleep(0.01)
                session.stop()
                engine.unregister(session)
            self.assertFalse(session.running, "重建后探测仍失败必须结束本次会话")
            self.assertGreaterEqual(manager.create_calls, 1)
            self.assertTrue(any("重建后健康探测仍失败" in t
                                for t in engine.logger.texts), engine.logger.texts)
        finally:
            ce.HEALTH_CHECK_INTERVAL = old_interval

    def test_30s_probe_stops_session_when_rebuilt_control_still_unhealthy(self):
        old_interval = ce.HEALTH_CHECK_INTERVAL
        ce.HEALTH_CHECK_INTERVAL = 0.12
        try:
            class _BadManager(_FakeManager):
                def create_control_instance(self):
                    self.create_calls += 1
                    return _FakeControl(healthy=False)

            control = _FakeControl(healthy=True)
            manager = _BadManager(control)
            engine = ce.ClickEngine(_FakeDevice(manager), "emulator-5556", _Logger())
            self.addCleanup(self._shutdown, engine)
            with mock.patch.object(ce, "_resolve_tap_interval_seconds", lambda: 0.05):
                session = engine.register()
                session.begin([(100, 200)])
                deadline = time.perf_counter() + 1.5
                while control.batches == 0 and time.perf_counter() < deadline:
                    time.sleep(0.01)
                control.healthy = False
                deadline = time.perf_counter() + 1.5
                while session.running and time.perf_counter() < deadline:
                    time.sleep(0.01)
                session.stop()
                engine.unregister(session)
            self.assertFalse(session.running, "30s 巡检重建后探测仍失败应结束会话")
            self.assertGreaterEqual(manager.create_calls, 1)
            self.assertTrue(any("健康巡检重建后健康探测仍失败" in t
                                for t in engine.logger.texts), engine.logger.texts)
        finally:
            ce.HEALTH_CHECK_INTERVAL = old_interval

    def test_unhealthy_control_is_rebuilt_during_clicking(self):
        old_interval = ce.HEALTH_CHECK_INTERVAL
        ce.HEALTH_CHECK_INTERVAL = 0.12
        try:
            with mock.patch.object(ce, "_resolve_tap_interval_seconds", lambda: 0.05):
                engine, control, manager = self._make_engine(healthy=True)
                session = engine.register()
                session.begin([(100, 200)])
                deadline = time.perf_counter() + 1.5
                while control.batches == 0 and time.perf_counter() < deadline:
                    time.sleep(0.01)
                control.healthy = False
                deadline = time.perf_counter() + 1.5
                while manager.create_calls == 0 and time.perf_counter() < deadline:
                    time.sleep(0.01)
                session.stop()
                engine.unregister(session)
            self.assertGreaterEqual(manager.create_calls, 1,
                                    "运行中探测失败应在 30s 巡检周期重建")
        finally:
            ce.HEALTH_CHECK_INTERVAL = old_interval

    def test_no_forced_lifetime_rebuild_constant(self):
        self.assertFalse(hasattr(ce, "MINITOUCH_MAX_LIFETIME"),
                         "不应再保留 180s 无条件重建常量")


if __name__ == "__main__":
    unittest.main(verbosity=2)
