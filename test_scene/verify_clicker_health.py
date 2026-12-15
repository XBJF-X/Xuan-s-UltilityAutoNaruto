# -*- coding: utf-8 -*-
"""ClickEngine 健康巡检回归（2026-12-15 P1）。

- 健康控制实例长时间运行：不因 180s 生命周期无条件重建；
- 会话启动/30s 巡检探测失败：才重建并切换新实例；
- MiniTouch.probe_alive 在坏 socket 上返回 False，不抛异常。
"""
import os
import sys
import threading
import time
import unittest
from unittest import mock

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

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
