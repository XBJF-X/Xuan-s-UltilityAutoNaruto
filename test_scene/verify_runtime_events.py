# -*- coding: utf-8 -*-
"""回归：进程内事件总线 + 后台任务进度注册表（统一待办 F3）。

来源 `refactor-plan-2026.md` §7.3 待办①③。阶段 3.4 已用"组合根注入回调"解决
services→api.ws 反向依赖，因此本模块只收敛"长任务 = POST 受理 + 状态轮询"的
重复模式（全局字典 + 锁 + 固定状态字段）。

锁住的行为：
* EventBus：订阅/退订/多订阅者/订阅者异常隔离/未绑定循环时协程回调安全跳过；
* bind_loop 后协程订阅者被投递到事件循环；
* Job：默认状态字段与 `/feedback/package-status` 契约一致；update/reset/snapshot；
  每次 update 发布 `job.<name>` 事件；
* JobRegistry：同名 Job 复用（状态字典同一对象）、snapshot 拷贝、names；
* feedback_service 已迁移到 JobRegistry 且保持 API 兼容：
  `FEEDBACK_STATUS` 仍是同一个可变字典、`set_status`/`snapshot` 语义不变。
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.runtime.events import (  # noqa: E402
    JOB_STATUS_FIELDS, EventBus, Job, JobRegistry, event_bus, job_registry,
)


class EventBusTest(unittest.TestCase):
    def test_subscribe_and_publish(self):
        bus = EventBus()
        received = []
        unsub = bus.subscribe("demo", received.append)
        self.assertEqual(bus.publish("demo", {"n": 1}), 1)
        self.assertEqual(received, [{"n": 1}])
        unsub()
        self.assertEqual(bus.publish("demo", {"n": 2}), 0, "退订后不再收到")
        self.assertEqual(received, [{"n": 1}])

    def test_multiple_subscribers_same_kind(self):
        bus = EventBus()
        first, second = [], []
        bus.subscribe("demo", first.append)
        bus.subscribe("demo", second.append)
        delivered = bus.publish("demo", {"x": 1})
        self.assertEqual(delivered, 2)
        self.assertEqual((first, second), ([{"x": 1}], [{"x": 1}]))

    def test_kinds_isolated(self):
        bus = EventBus()
        received = []
        bus.subscribe("a", received.append)
        bus.publish("b", {"x": 1})
        self.assertEqual(received, [])

    def test_subscriber_exception_isolated(self):
        bus = EventBus()
        received = []

        def _boom(_payload):
            raise RuntimeError("订阅者炸了")

        bus.subscribe("demo", _boom)
        bus.subscribe("demo", received.append)
        delivered = bus.publish("demo", {"x": 1})
        self.assertEqual(delivered, 2, "一个订阅者异常不能挡住其它订阅者")
        self.assertEqual(received, [{"x": 1}])

    def test_unsubscribe_unknown_returns_false(self):
        bus = EventBus()
        self.assertFalse(bus.unsubscribe("demo", lambda _p: None))

    def test_publish_without_subscribers(self):
        self.assertEqual(EventBus().publish("nothing", {}), 0)

    def test_async_subscriber_skipped_without_loop(self):
        bus = EventBus()
        calls = []

        async def _callback(payload):
            calls.append(payload)

        bus.subscribe("demo", _callback)
        self.assertEqual(bus.publish("demo", {"x": 1}), 1)
        time.sleep(0.05)
        self.assertEqual(calls, [], "未绑定事件循环时协程回调应被安全跳过")

    def test_async_subscriber_delivered_with_loop(self):
        """绑定循环后，后台线程 publish 的协程回调要被投递执行。"""

        async def scenario():
            bus = EventBus()
            bus.bind_loop(asyncio.get_running_loop())
            got = []

            async def _callback(payload):
                got.append(payload)

            bus.subscribe("demo", _callback)
            threading.Thread(target=lambda: bus.publish("demo", {"x": 7}),
                             daemon=True).start()
            for _ in range(100):
                if got:
                    break
                await asyncio.sleep(0.01)
            return got

        got = asyncio.run(scenario())
        self.assertEqual(got, [{"x": 7}])

    def test_bind_loop_closed_loop_safe(self):
        bus = EventBus()
        loop = asyncio.new_event_loop()
        loop.close()
        bus.bind_loop(loop)

        async def _callback(_payload):
            pass

        bus.subscribe("demo", _callback)
        self.assertEqual(bus.publish("demo", {}), 1)   # 不抛异常


class JobTest(unittest.TestCase):
    def test_default_status_contract(self):
        job = Job("demo")
        self.assertEqual(job.snapshot(), JOB_STATUS_FIELDS)
        for key in ("running", "percent", "current", "message", "error", "output"):
            self.assertIn(key, job.snapshot())

    def test_update_and_snapshot_copy(self):
        job = Job("demo")
        snapshot = job.update(running=True, percent=30, current="a.txt")
        self.assertEqual(snapshot["percent"], 30)
        snapshot["percent"] = 99
        self.assertEqual(job.snapshot()["percent"], 30, "snapshot 是拷贝，不能反写")

    def test_reset_restores_defaults(self):
        job = Job("demo")
        job.update(running=True, percent=80, error="boom")
        job.reset()
        self.assertEqual(job.snapshot(), JOB_STATUS_FIELDS)

    def test_update_publishes_event(self):
        bus = EventBus()
        job = Job("demo", bus)
        events = []
        job.subscribe(events.append)
        job.update(percent=10)
        job.update(percent=50)
        self.assertEqual([e["percent"] for e in events], [10, 50])
        self.assertEqual(bus.subscriber_count("job.demo"), 1)

    def test_subscribe_without_bus_raises(self):
        with self.assertRaises(RuntimeError):
            Job("demo").subscribe(lambda _p: None)

    def test_status_dict_is_live(self):
        """兼容点：外部拿到 status 字典直接改，snapshot 能读到（既有测试用法）。"""
        job = Job("demo")
        job.status["running"] = True
        self.assertTrue(job.snapshot()["running"])


class JobRegistryTest(unittest.TestCase):
    def test_same_name_returns_same_object(self):
        registry = JobRegistry()
        self.assertIs(registry.job("feedback"), registry.job("feedback"))

    def test_snapshot_and_names(self):
        registry = JobRegistry()
        registry.job("b").update(percent=5)
        registry.job("a").update(percent=1)
        self.assertEqual(registry.names(), ["a", "b"])
        self.assertEqual(registry.snapshot("a")["percent"], 1)

    def test_subscribe_through_registry(self):
        registry = JobRegistry()
        events = []
        registry.subscribe("job1", events.append)
        registry.job("job1").update(percent=42)
        self.assertEqual(events[0]["percent"], 42)

    def test_reset_all(self):
        registry = JobRegistry()
        registry.job("a").update(running=True, percent=50)
        registry.job("b").update(running=True, percent=70)
        registry.reset_all()
        self.assertFalse(registry.snapshot("a")["running"])
        self.assertEqual(registry.snapshot("b")["percent"], 0)


class FeedbackMigrationTest(unittest.TestCase):
    """feedback_service 迁移到 JobRegistry 后必须保持既有契约。"""

    def setUp(self):
        from backend.services import feedback_service as fs

        self.fs = fs
        self._saved = dict(fs.FEEDBACK_STATUS)
        self.addCleanup(self._restore)

    def _restore(self):
        self.fs.FEEDBACK_STATUS.clear()
        self.fs.FEEDBACK_STATUS.update(self._saved)

    def test_status_is_registry_job_state(self):
        self.assertIs(self.fs.FEEDBACK_STATUS,
                      job_registry.job("feedback").status,
                      "FEEDBACK_STATUS 必须是注册表 Job 的同一个字典（api 层再导出靠它）")

    def test_set_status_and_snapshot(self):
        self.fs.set_status(running=True, percent=42, current="压缩中")
        snapshot = self.fs.snapshot()
        self.assertTrue(snapshot["running"])
        self.assertEqual(snapshot["percent"], 42)
        self.assertEqual(snapshot["current"], "压缩中")
        snapshot["percent"] = 100
        self.assertEqual(self.fs.snapshot()["percent"], 42, "snapshot 是拷贝")

    def test_progress_publishes_job_event(self):
        events = []
        unsub = job_registry.subscribe("feedback", events.append)
        try:
            self.fs.set_status(percent=10)
            self.fs.set_status(percent=20)
        finally:
            unsub()
        self.assertEqual([e["percent"] for e in events], [10, 20])

    def test_direct_mutation_still_visible(self):
        """既有测试 `fs.FEEDBACK_STATUS.update(...)` / `.get(...)` 必须继续生效。"""
        self.fs.FEEDBACK_STATUS.update({"running": False, "error": ""})
        self.assertFalse(self.fs.snapshot()["running"])
        self.assertEqual(self.fs.FEEDBACK_STATUS.get("error"), "")

    def test_feedback_api_exports_same_object(self):
        from backend.api.utils import feedback as feedback_api

        # 注意：str 的 `is` 不可靠（不同模块的同值字符串未必同一对象），用 ==
        self.assertEqual(feedback_api._feedback_snapshot.__module__,
                         "backend.services.feedback_service")
        self.assertEqual(feedback_api._feedback_snapshot(), self.fs.snapshot())
        self.assertIs(feedback_api._do_feedback_package, self.fs.run_package)


class SingletonTest(unittest.TestCase):
    def test_process_singletons(self):
        self.assertIsInstance(event_bus, EventBus)
        self.assertIsInstance(job_registry, JobRegistry)
        self.assertIs(job_registry.bus, event_bus)


if __name__ == "__main__":
    unittest.main(verbosity=2)
