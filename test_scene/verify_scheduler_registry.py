# -*- coding: utf-8 -*-
"""回归：调度器实例注册表（统一待办 F2，`refactor-plan-2026.md` §7.3 待办②）。

原本 `backend/api/scheduler.py` 自己拿着 `_schedulers` + 一把**全局锁**，构造
调度器（挂 logger handler / 建 planner / executor）也在全局锁里 —— 两个配置同时
点启动会互相串行。现在锁、按配置互斥、构造去重、销毁/停机编排下沉到
`services/scheduler_registry.py`。

锁住的行为：
* `peek` 无副作用（GET /status 不会创建实例）；
* `ensure`：同配置并发只构造一次；不同配置并行构造（不被全局锁串行化）；
* `discard` / `destroy`（同步 stop + 等停止线程）；
* `shutdown_all` 汇总未收尾的 config_id；
* api 层兼容：`_schedulers` 字典仍可被测试 patch、`_schedulers_lock` 仍是 RLock。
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

from backend.services.scheduler_registry import (  # noqa: E402
    SHUTDOWN_TIMEOUT, SchedulerRegistry, scheduler_registry,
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
        registry = SchedulerRegistry()
        instances = {}
        self.assertIsNone(registry.peek(instances, "Config_1"))
        self.assertEqual(instances, {}, "peek 绝不能有副作用")

    def test_peek_returns_existing(self):
        registry = SchedulerRegistry()
        sentinel = object()
        instances = {"Config_1": sentinel}
        self.assertIs(registry.peek(instances, "Config_1"), sentinel)


class EnsureTest(unittest.TestCase):
    def test_ensure_creates_once(self):
        registry = SchedulerRegistry()
        instances = {}
        calls = []

        def factory():
            calls.append(1)
            return _FakeScheduler()

        first = registry.ensure(instances, "Config_1", factory)
        second = registry.ensure(instances, "Config_1", factory)
        self.assertIs(first, second)
        self.assertEqual(len(calls), 1, "已有实例时不能重复构造")

    def test_concurrent_same_config_builds_once(self):
        registry = SchedulerRegistry()
        instances = {}
        built = []
        barrier = threading.Barrier(8, timeout=5)

        def factory():
            built.append(1)
            time.sleep(0.05)          # 放大竞态窗口
            return _FakeScheduler()

        def worker():
            barrier.wait()
            registry.ensure(instances, "Config_1", factory)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(len(built), 1, "同一配置并发启动只能构造一个调度器")
        self.assertIn("Config_1", instances)

    def test_different_configs_build_in_parallel(self):
        """不同配置的构造不能被全局锁串行（否则 A 慢就卡死 B 的启动）。"""
        registry = SchedulerRegistry()
        instances = {}
        started = threading.Event()
        barrier = threading.Barrier(2, timeout=3)

        def factory(config_id):
            def _make():
                if config_id == "A":
                    started.set()
                    # A 等 B 也进入构造：如果真的串行，这里会超时
                    barrier.wait(timeout=2)
                else:
                    started.wait(timeout=2)
                    barrier.wait(timeout=2)
                return _FakeScheduler()
            return _make

        results = {}

        def worker(config_id):
            results[config_id] = registry.ensure(
                instances, config_id, factory(config_id))

        threads = [threading.Thread(target=worker, args=(cid,)) for cid in ("A", "B")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertFalse(any(t.is_alive() for t in threads), "构造被串行化了")
        self.assertIsNot(results["A"], results["B"])

    def test_factory_exception_not_registered(self):
        registry = SchedulerRegistry()
        instances = {}

        def factory():
            raise RuntimeError("构造失败")

        with self.assertRaises(RuntimeError):
            registry.ensure(instances, "Config_1", factory)
        self.assertEqual(instances, {}, "构造失败不能留下半成品登记")

    def test_discard(self):
        registry = SchedulerRegistry()
        sentinel = object()
        instances = {"Config_1": sentinel}
        self.assertIs(registry.discard(instances, "Config_1"), sentinel)
        self.assertIsNone(registry.discard(instances, "Config_1"))
        self.assertEqual(instances, {})


class ItemsTest(unittest.TestCase):
    def test_items_returns_snapshot(self):
        registry = SchedulerRegistry()
        instances = {"Config_1": object()}
        snapshot = registry.items(instances)
        instances["Config_2"] = object()
        self.assertEqual(len(snapshot), 1, "快照不随字典后续变化")
        self.assertEqual(registry.count(instances), 2)


class DestroyTest(unittest.TestCase):
    def test_destroy_running_scheduler(self):
        registry = SchedulerRegistry()
        sched = _FakeScheduler(running=True)
        instances = {"Config_1": sched}
        self.assertTrue(registry.destroy(instances, "Config_1"))
        self.assertEqual(instances, {})
        self.assertEqual(sched.stop_calls, ["配置删除"])

    def test_destroy_missing_returns_false(self):
        registry = SchedulerRegistry()
        self.assertFalse(registry.destroy({}, "Config_1"))

    def test_destroy_joins_stop_thread(self):
        registry = SchedulerRegistry()
        released = threading.Event()

        def _stop_worker():
            released.wait(2)

        stop_thread = threading.Thread(target=_stop_worker, daemon=True)
        stop_thread.start()
        sched = _FakeScheduler(running=True, stop_thread=stop_thread)
        instances = {"Config_1": sched}
        released.set()                        # 让停止线程很快结束
        registry.destroy(instances, "Config_1")
        self.assertFalse(stop_thread.is_alive())
        self.assertEqual(sched.stop_calls, ["配置删除"])

    def test_destroy_never_raises(self):
        registry = SchedulerRegistry()

        class _Boom:
            running = True

            def stop(self, reason=""):
                raise RuntimeError("stop 炸了")

        self.assertTrue(registry.destroy({"Config_1": _Boom()}, "Config_1"))


class ShutdownAllTest(unittest.TestCase):
    def test_stops_all_running(self):
        registry = SchedulerRegistry()
        first = _FakeScheduler(running=True)
        second = _FakeScheduler(running=False)
        failed = registry.shutdown_all({"A": first, "B": second}, timeout=1.0)
        self.assertEqual(failed, [])
        self.assertEqual(first.stop_calls, ["程序退出"])
        self.assertEqual(second.stop_calls, [], "没在跑的不需要 stop")

    def test_empty_returns_empty(self):
        self.assertEqual(SchedulerRegistry().shutdown_all({}), [])

    def test_hanging_scan_thread_reported(self):
        registry = SchedulerRegistry()
        hang = threading.Event()
        thread = threading.Thread(target=lambda: hang.wait(5), daemon=True)
        thread.start()
        self.addCleanup(hang.set)
        failed = registry.shutdown_all(
            {"A": _FakeScheduler(running=True, scan_thread=thread)}, timeout=0.2)
        self.assertEqual(failed, ["A"], "扫描线程没停下来要如实上报")

    def test_stop_exception_reported(self):
        registry = SchedulerRegistry()

        class _Boom:
            running = True
            _scan_thread = None

            def stop(self, reason=""):
                raise RuntimeError("stop 炸了")

        self.assertEqual(registry.shutdown_all({"A": _Boom()}, timeout=0.1), ["A"])


class ApiCompatibilityTest(unittest.TestCase):
    """api/scheduler.py 仍保留 `_schedulers`（可被测试 patch）与锁别名。"""

    def setUp(self):
        from backend.api import scheduler as api

        self.api = api
        self._saved = dict(api._schedulers)
        api._schedulers.clear()
        self.addCleanup(self._restore)

    def _restore(self):
        self.api._schedulers.clear()
        self.api._schedulers.update(self._saved)

    def test_lock_alias_is_registry_lock(self):
        self.assertIs(self.api._schedulers_lock, scheduler_registry.lock)
        self.assertIsInstance(self.api._schedulers_lock, type(threading.RLock()))

    def test_peek_scheduler_reads_module_dict(self):
        sentinel = object()
        self.api._schedulers["Config_1"] = sentinel
        self.assertIs(self.api.peek_scheduler("Config_1"), sentinel)
        self.assertIsNone(self.api.peek_scheduler("Config_2"))

    def test_get_scheduler_returns_existing_without_building(self):
        sentinel = object()
        self.api._schedulers["Config_1"] = sentinel
        self.assertIs(self.api._get_scheduler("Config_1"), sentinel,
                      "已有实例时不能重新构造")

    def test_destroy_scheduler_removes_from_module_dict(self):
        sched = _FakeScheduler(running=False)
        self.api._schedulers["Config_1"] = sched
        self.api.destroy_scheduler("Config_1")
        self.assertNotIn("Config_1", self.api._schedulers)

    def test_shutdown_all_delegates(self):
        sched = _FakeScheduler(running=True)
        self.api._schedulers["Config_1"] = sched
        failed = self.api.shutdown_all_schedulers(timeout=1.0)
        self.assertEqual(failed, [])
        self.assertEqual(sched.stop_calls, ["程序退出"])

    def test_shutdown_default_timeout(self):
        self.assertEqual(self.api.shutdown_all_schedulers.__defaults__, (None,))
        self.assertGreater(SHUTDOWN_TIMEOUT, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
