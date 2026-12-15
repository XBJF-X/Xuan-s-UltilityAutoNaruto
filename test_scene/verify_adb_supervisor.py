# -*- coding: utf-8 -*-
"""AdbSupervisor 回归：单配置恢复不能全局重扫打断其他配置。

覆盖：
1. 其他活跃 MiniTouch 会话存在 → 禁止 rescan；
2. 同一设备的别名（emulator-5556 / 127.0.0.1:5557）不算“其他活跃”；
3. adb 列表中还有别的在线设备 → 禁止重扫；
4. 只有目标自己/无其他设备 → 允许重扫一次；
5. ensure_adb_device 通过协调器判断，不再无条件 server_kill；
6. 显式 reset_server(force=True) 仅用于用户主动操作。
"""
import logging
import os
import sys
import types
import unittest
from types import SimpleNamespace
from unittest import mock

logging.basicConfig(level=logging.CRITICAL)
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from backend.core.legacy.Control import adb_bootstrap  # noqa: E402
from backend.core.legacy.Control.adb_supervisor import (  # noqa: E402
    get_adb_supervisor,
    reset_adb_supervisor,
)


class _FakeAdb:
    def __init__(self):
        self.kill_calls = 0

    def server_kill(self):
        self.kill_calls += 1


class AdbSupervisorUnitTest(unittest.TestCase):
    def setUp(self):
        reset_adb_supervisor()
        self.sup = get_adb_supervisor()
        self.logger = logging.getLogger("test.adb_supervisor")

    def tearDown(self):
        reset_adb_supervisor()

    def test_other_active_blocks_rescan(self):
        self.sup.register("emulator-5554", "other")
        self.assertFalse(self.sup.can_rescan("emulator-5560", {}))
        fake = _FakeAdb()
        self.assertFalse(self.sup.rescan("emulator-5560", adb=fake, states={}))
        self.assertEqual(fake.kill_calls, 0)

    def test_same_device_alias_is_not_other_active(self):
        self.sup.register("emulator-5556", "self")
        self.assertFalse(self.sup.has_other_active("127.0.0.1:5557"))
        fake = _FakeAdb()
        self.assertTrue(self.sup.rescan("emulator-5556", adb=fake, states={}))
        self.assertEqual(fake.kill_calls, 1)

    def test_other_online_device_blocks_rescan(self):
        self.assertFalse(self.sup.can_rescan(
            "emulator-5560", {"emulator-5554": "device"}))
        fake = _FakeAdb()
        self.assertFalse(self.sup.rescan(
            "emulator-5560", adb=fake, states={"emulator-5554": "device"}))
        self.assertEqual(fake.kill_calls, 0)

    def test_no_other_allows_rescan_once(self):
        fake = _FakeAdb()
        self.assertTrue(self.sup.rescan("emulator-5560", adb=fake, states={}))
        self.assertEqual(fake.kill_calls, 1)

    def test_unregister_restores_rescan(self):
        self.sup.register("emulator-5554", "other")
        self.assertFalse(self.sup.can_rescan("emulator-5560", {}))
        self.sup.unregister("emulator-5554", "other")
        self.assertTrue(self.sup.can_rescan("emulator-5560", {}))

    def test_force_reset_is_explicit(self):
        self.sup.register("emulator-5554", "other")
        fake = _FakeAdb()
        self.assertTrue(self.sup.reset_server(
            adb=fake, force=True, reason="user"))
        self.assertEqual(fake.kill_calls, 1)

    def test_managed_reset_respects_active(self):
        self.sup.register("emulator-5554", "other")
        fake = _FakeAdb()
        self.assertFalse(self.sup.reset_server(adb=fake, force=False))
        self.assertEqual(fake.kill_calls, 0)


class EnsureAdbSupervisorIntegrationTest(unittest.TestCase):
    def setUp(self):
        reset_adb_supervisor()
        self.logger = logging.getLogger("test.adb_supervisor.ensure")
        self.fake = _FakeAdb()

    def tearDown(self):
        reset_adb_supervisor()

    def _run(self, states, serial="emulator-5560", **kwargs):
        class _Adb:
            def __init__(self):
                self.kill_calls = 0

            def list(self):
                return [SimpleNamespace(serial=s, state=st)
                        for s, st in states.items()]

            def connect(self, addr, timeout=None):
                return f"connected to {addr}"

            def server_kill(self):
                self.kill_calls += 1

        fake = _Adb()
        module = types.ModuleType("adbutils")
        module.adb = fake
        old = sys.modules.get("adbutils")
        sys.modules["adbutils"] = module
        try:
            with mock.patch.object(adb_bootstrap, "RESCAN_AFTER", 0.05), \
                    mock.patch("backend.runtime.adb_env.ensure_bundled_adb",
                               lambda: ""):
                ready = adb_bootstrap.ensure_adb_device(
                    serial, self.logger, timeout=0.4, poll_interval=0.05,
                    **kwargs)
        finally:
            if old is not None:
                sys.modules["adbutils"] = old
            else:
                sys.modules.pop("adbutils", None)
        return ready, fake

    def test_other_active_blocks_ensure_rescan(self):
        get_adb_supervisor().register("emulator-5554", "other")
        ready, fake = self._run({})
        self.assertFalse(ready)
        self.assertEqual(fake.kill_calls, 0, "其他活跃会话存在时不得重扫")

    def test_self_only_allows_ensure_rescan(self):
        get_adb_supervisor().register("emulator-5560", "self")
        ready, fake = self._run({})
        self.assertFalse(ready)
        self.assertEqual(fake.kill_calls, 1, "只有目标自己时才允许协调重扫")

    def test_other_online_device_blocks_ensure_rescan(self):
        ready, fake = self._run({"emulator-5554": "device"})
        self.assertFalse(ready)
        self.assertEqual(fake.kill_calls, 0, "还有别的在线设备时不得重扫")


if __name__ == "__main__":
    unittest.main(verbosity=2)
