# -*- coding: utf-8 -*-
"""回归：SchedulerManager 串口互斥租约。

绝对约束：同一个设备串口只允许一个调度器处于 starting / running / stopping。
本测试用假 SchedulerService，不触碰真实设备。
"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services.scheduler_manager import SchedulerManager  # noqa: E402
from backend.services.scheduler_service import StartOutcome  # noqa: E402


class _FakeScheduler:
    def __init__(self, config_id: str, serial: str):
        self.config_id = config_id
        self.serial = serial
        self.running = False
        self.status = "idle"
        self.device = None
        self._start_thread = None
        self._stop_thread = None
        self.start_calls = 0
        self.fail_start = False

    def configured_serial(self) -> str:
        return self.serial

    def active_serial(self) -> str:
        return self.serial

    def get_status(self) -> dict:
        return {"status": self.status, "running": self.running}

    def start_async(self) -> StartOutcome:
        self.start_calls += 1
        if self.running or self.status in ("starting", "running", "stopping"):
            return StartOutcome(ok=False, code="already_running",
                                detail="调度器已在运行中")
        if self.fail_start:
            self.status = "error"
            return StartOutcome(ok=False, code="init_failed",
                                detail="模拟启动失败")
        self.running = True
        self.status = "starting"
        return StartOutcome(ok=True)

    def stop_async(self, reason: str = "") -> StartOutcome:
        if not self.running and self.status not in ("starting", "running", "stopping"):
            return StartOutcome(ok=False, code="not_running",
                                detail="调度器未在运行")
        self.running = False
        self.status = "stopping"
        return StartOutcome(ok=True, code="accepted", detail="已受理停止")

    def wait_stop_done(self) -> bool:
        self.status = "stopped"
        return True


def _manager(fakes: dict[str, _FakeScheduler]) -> SchedulerManager:
    def factory(config_id: str) -> _FakeScheduler:
        fake = fakes.get(config_id)
        if fake is None:
            fake = _FakeScheduler(config_id, "")
            fakes[config_id] = fake
        return fake

    return SchedulerManager(factory)


class SerialLeaseTest(unittest.TestCase):
    def setUp(self):
        self.fakes: dict[str, _FakeScheduler] = {}
        self.manager = _manager(self.fakes)

    def _fake(self, cid: str, serial: str) -> _FakeScheduler:
        fake = _FakeScheduler(cid, serial)
        self.fakes[cid] = fake
        return fake

    def test_same_serial_second_config_is_blocked_before_start(self):
        self._fake("Config_1", "emulator-5560")
        first = self.manager.start_scheduler("Config_1")
        self.assertTrue(first.ok)

        second_fake = self._fake("Config_2", "emulator-5560")
        second = self.manager.start_scheduler("Config_2")
        self.assertFalse(second.ok)
        self.assertEqual(second.code, "serial_conflict")
        self.assertIn("Config_1", second.detail)
        self.assertEqual(second_fake.start_calls, 0,
                         "冲突时不能进入设备初始化/start_async")

    def test_emulator_loopback_alias_is_blocked(self):
        self._fake("Config_1", "emulator-5560")
        self.assertTrue(self.manager.start_scheduler("Config_1").ok)
        self._fake("Config_2", "127.0.0.1:5560")
        second = self.manager.start_scheduler("Config_2")
        self.assertFalse(second.ok)
        self.assertEqual(second.code, "serial_conflict")

    def test_different_serial_can_start(self):
        self._fake("Config_1", "emulator-5560")
        self._fake("Config_2", "emulator-5561")
        self.assertTrue(self.manager.start_scheduler("Config_1").ok)
        second = self.manager.start_scheduler("Config_2")
        self.assertTrue(second.ok)
        self.assertEqual(self.fakes["Config_2"].start_calls, 1)

    def test_blank_serial_is_rejected(self):
        self._fake("Config_1", "")
        outcome = self.manager.start_scheduler("Config_1")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.code, "serial_missing")
        self.assertEqual(self.fakes["Config_1"].start_calls, 0)

    def test_start_failure_releases_lease(self):
        self._fake("Config_1", "emulator-5560").fail_start = True
        first = self.manager.start_scheduler("Config_1")
        self.assertFalse(first.ok)
        self.assertNotIn("Config_1", self.manager.serial_leases())

        self._fake("Config_2", "emulator-5560")
        second = self.manager.start_scheduler("Config_2")
        self.assertTrue(second.ok)

    def test_second_start_same_config_keeps_lease(self):
        self._fake("Config_1", "emulator-5560")
        self.assertTrue(self.manager.start_scheduler("Config_1").ok)
        again = self.manager.start_scheduler("Config_1")
        self.assertFalse(again.ok)
        self.assertTrue(again.already_running)
        self.assertIn("Config_1", self.manager.serial_leases(),
                      "同一实例 already_running 不能释放自己的租约")

    def test_stop_releases_after_wait(self):
        self._fake("Config_1", "emulator-5560")
        self.assertTrue(self.manager.start_scheduler("Config_1").ok)
        outcome = self.manager.stop_scheduler("Config_1", "test")
        self.assertTrue(outcome.ok)
        deadline = time.time() + 2
        while "Config_1" in self.manager.serial_leases() and time.time() < deadline:
            time.sleep(0.02)
        self.assertNotIn("Config_1", self.manager.serial_leases())

        self._fake("Config_2", "emulator-5560")
        self.assertTrue(self.manager.start_scheduler("Config_2").ok)

    def test_stopping_still_blocks(self):
        a = self._fake("Config_1", "emulator-5560")
        self.assertTrue(self.manager.start_scheduler("Config_1").ok)
        a.status = "stopping"
        self._fake("Config_2", "emulator-5560")
        outcome = self.manager.start_scheduler("Config_2")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.code, "serial_conflict")

    def test_concurrent_starts_only_one_wins(self):
        self._fake("Config_1", "emulator-5560")
        self._fake("Config_2", "emulator-5560")
        barrier = threading.Barrier(2, timeout=3)
        results = {}

        def worker(cid):
            barrier.wait()
            results[cid] = self.manager.start_scheduler(cid)

        threads = [threading.Thread(target=worker, args=(cid,))
                   for cid in ("Config_1", "Config_2")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(sum(1 for r in results.values() if r.ok), 1,
                         "同一串口并发启动只能有一个成功")
        self.assertEqual(
            sum(1 for r in results.values() if r.code == "serial_conflict"), 1)

    def test_check_conflict_is_read_only(self):
        self._fake("Config_1", "emulator-5560")
        self.assertTrue(self.manager.start_scheduler("Config_1").ok)
        conflict = self.manager.check_serial_conflict(
            "Config_2", "emulator-5560")
        self.assertIsNotNone(conflict)
        self.assertEqual(conflict.owner_config_id, "Config_1")
        self.assertNotIn("Config_2", self.manager.serial_leases())


if __name__ == "__main__":
    unittest.main(verbosity=2)
