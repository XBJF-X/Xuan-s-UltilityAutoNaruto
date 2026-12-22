# -*- coding: utf-8 -*-
"""回归：SchedulerManager（进程级实例 owner）。

2026-12-11 架构调整：实例字典、构造/销毁/停机生命周期从 API 层移入
`services/scheduler_manager.py`；API 不再持有 `_schedulers`。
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

from backend.services.scheduler_manager import (  # noqa: E402
    SHUTDOWN_TIMEOUT, SchedulerManager,
)


class _FakeScheduler:
    def __init__(self, *, running=False, scan_thread=None, stop_thread=None):
        self.running = running
        self._scan_thread = scan_thread
        self._stop_thread = stop_thread
        self.stop_calls = []

    def stop(self, reason=""):
        self.stop_calls.append(reason)
        self.running = False


class PeekTest(unittest.TestCase):
    def test_peek_does_not_create(self):
        manager = SchedulerManager()
        self.assertIsNone(manager.peek("Config_1"))
        self.assertEqual(manager.count(), 0, "peek 绝不能有副作用")

    def test_peek_returns_existing(self):
        manager = SchedulerManager()
        sentinel = object()
        manager.put("Config_1", sentinel)
        self.assertIs(manager.peek("Config_1"), sentinel)


class EnsureTest(unittest.TestCase):
    def test_ensure_creates_once(self):
        calls = []

        def factory(config_id):
            calls.append(config_id)
            return _FakeScheduler()

        manager = SchedulerManager(factory)
        first = manager.ensure("Config_1")
        second = manager.ensure("Config_1")
        self.assertIs(first, second)
        self.assertEqual(calls, ["Config_1"], "已有实例时不能重复构造")

    def test_concurrent_same_config_builds_once(self):
        built = []
        barrier = threading.Barrier(8, timeout=5)

        def factory(config_id):
            built.append(config_id)
            time.sleep(0.05)
            return _FakeScheduler()

        manager = SchedulerManager(factory)

        def worker():
            barrier.wait()
            manager.ensure("Config_1")

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(len(built), 1, "同一配置并发启动只能构造一个调度器")
        self.assertIsNotNone(manager.peek("Config_1"))

    def test_different_configs_build_in_parallel(self):
        started = threading.Event()
        barrier = threading.Barrier(2, timeout=3)

        def factory(config_id):
            if config_id == "A":
                started.set()
                barrier.wait(timeout=2)
            else:
                started.wait(timeout=2)
                barrier.wait(timeout=2)
            return _FakeScheduler()

        manager = SchedulerManager(factory)
        results = {}

        def worker(config_id):
            results[config_id] = manager.ensure(config_id)

        threads = [threading.Thread(target=worker, args=(cid,)) for cid in ("A", "B")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertFalse(any(t.is_alive() for t in threads), "构造被串行化了")
        self.assertIsNot(results["A"], results["B"])

    def test_factory_exception_not_registered(self):
        def factory(config_id):
            raise RuntimeError("构造失败")

        manager = SchedulerManager(factory)
        with self.assertRaises(RuntimeError):
            manager.ensure("Config_1")
        self.assertIsNone(manager.peek("Config_1"), "构造失败不能留下半成品")

    def test_discard(self):
        manager = SchedulerManager()
        sentinel = object()
        manager.put("Config_1", sentinel)
        self.assertIs(manager.discard("Config_1"), sentinel)
        self.assertIsNone(manager.discard("Config_1"))
        self.assertEqual(manager.count(), 0)


class RuntimeSnapshotTest(unittest.TestCase):
    def test_ensure_wires_state_callback_and_snapshot(self):
        manager = SchedulerManager()

        class _Live:
            config = type("C", (), {"config_path": type("P", (), {"stem": "Config_1"})()})()

            def runtime_snapshot(self):
                return {
                    "config_id": "Config_1", "status": "running",
                    "quiescent": True, "active_tasks": 0,
                    "pending_activation": False,
                    "local_finish_action": "close_emulator",
                    "generation": 3, "error": "",
                }

        manager.configure(lambda _cid: _Live())
        sched = manager.ensure("Config_1")
        events = []
        manager.subscribe(events.append)
        self.assertIsNotNone(getattr(sched, "_on_run_state_change", None),
                             "Manager 必须给实例注入状态回调")
        sched._on_run_state_change(sched.runtime_snapshot(), "finished")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "finished")
        snaps = manager.snapshot_all()
        self.assertEqual(len(snaps), 1)
        self.assertEqual(snaps[0].config_id, "Config_1")
        self.assertEqual(snaps[0].local_finish_action, "close_emulator")
        self.assertTrue(snaps[0].quiescent)


class ItemsTest(unittest.TestCase):
    def test_items_returns_snapshot(self):
        manager = SchedulerManager()
        manager.put("Config_1", object())
        snapshot = manager.items()
        manager.put("Config_2", object())
        self.assertEqual(len(snapshot), 1, "快照不随字典后续变化")
        self.assertEqual(manager.count(), 2)


class DestroyTest(unittest.TestCase):
    def test_destroy_running_scheduler(self):
        manager = SchedulerManager()
        sched = _FakeScheduler(running=True)
        manager.put("Config_1", sched)
        self.assertTrue(manager.destroy("Config_1"))
        self.assertIsNone(manager.peek("Config_1"))
        self.assertEqual(sched.stop_calls, ["配置删除"])

    def test_destroy_missing_returns_false(self):
        manager = SchedulerManager()
        self.assertFalse(manager.destroy("Config_1"))

    def test_destroy_joins_stop_thread(self):
        released = threading.Event()

        def _stop_worker():
            released.wait(2)

        stop_thread = threading.Thread(target=_stop_worker, daemon=True)
        stop_thread.start()
        sched = _FakeScheduler(running=True, stop_thread=stop_thread)
        manager = SchedulerManager()
        manager.put("Config_1", sched)
        released.set()
        manager.destroy("Config_1")
        self.assertFalse(stop_thread.is_alive())
        self.assertEqual(sched.stop_calls, ["配置删除"])

    def test_destroy_never_raises(self):
        class _Boom:
            running = True

            def stop(self, reason=""):
                raise RuntimeError("stop 炸了")

        manager = SchedulerManager()
        manager.put("Config_1", _Boom())
        self.assertFalse(manager.destroy("Config_1"),
                         "停止失败不能伪报销毁成功")
        self.assertIsInstance(manager.peek("Config_1"), _Boom,
                              "失败时必须保留原实例供重试/诊断")


class ShutdownAllTest(unittest.TestCase):
    def test_stops_all_running(self):
        first = _FakeScheduler(running=True)
        second = _FakeScheduler(running=False)
        manager = SchedulerManager()
        manager.put("A", first)
        manager.put("B", second)
        failed = manager.shutdown_all("程序退出", timeout=1.0)
        self.assertEqual(failed, [])
        self.assertEqual(first.stop_calls, ["程序退出"])
        self.assertEqual(second.stop_calls, [], "没在跑的不需要 stop")

    def test_empty_returns_empty(self):
        self.assertEqual(SchedulerManager().shutdown_all(), [])

    def test_hanging_scan_thread_reported(self):
        hang = threading.Event()
        thread = threading.Thread(target=lambda: hang.wait(5), daemon=True)
        thread.start()
        self.addCleanup(hang.set)
        manager = SchedulerManager()
        manager.put("A", _FakeScheduler(running=True, scan_thread=thread))
        failed = manager.shutdown_all(timeout=0.2)
        self.assertEqual(failed, ["A"], "扫描线程没停下来要如实上报")

    def test_stop_exception_reported(self):
        class _Boom:
            running = True
            _scan_thread = None

            def stop(self, reason=""):
                raise RuntimeError("stop 炸了")

        manager = SchedulerManager()
        manager.put("A", _Boom())
        self.assertEqual(manager.shutdown_all(timeout=0.1), ["A"])


class ApiAdapterTest(unittest.TestCase):
    """API 层只做薄适配，实例表归 Manager。"""

    def setUp(self):
        from backend.api import scheduler as api

        self.api = api
        self._saved = dict(api.scheduler_manager.instances)
        api.scheduler_manager.instances.clear()
        self.addCleanup(self._restore)

    def _restore(self):
        self.api.scheduler_manager.instances.clear()
        self.api.scheduler_manager.instances.update(self._saved)

    def test_manager_owns_instances(self):
        sentinel = object()
        self.api.scheduler_manager.put("Config_1", sentinel)
        self.assertIs(self.api.peek_scheduler("Config_1"), sentinel)
        self.assertIsNone(self.api.peek_scheduler("Config_2"))
        self.assertFalse(hasattr(self.api, "_schedulers"))

    def test_get_scheduler_returns_existing_without_building(self):
        sentinel = object()
        self.api.scheduler_manager.put("Config_1", sentinel)
        self.assertIs(self.api._get_scheduler("Config_1"), sentinel,
                      "已有实例时不能重新构造")

    def test_destroy_scheduler_removes_from_manager(self):
        sched = _FakeScheduler(running=False)
        self.api.scheduler_manager.put("Config_1", sched)
        self.api.destroy_scheduler("Config_1")
        self.assertIsNone(self.api.scheduler_manager.peek("Config_1"))

    def test_shutdown_all_delegates(self):
        sched = _FakeScheduler(running=True)
        self.api.scheduler_manager.put("Config_1", sched)
        failed = self.api.shutdown_all_schedulers(timeout=1.0)
        self.assertEqual(failed, [])
        self.assertEqual(sched.stop_calls, ["程序退出"])

    def test_shutdown_default_timeout(self):
        self.assertEqual(self.api.shutdown_all_schedulers.__defaults__, (None,))
        self.assertGreater(SHUTDOWN_TIMEOUT, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
