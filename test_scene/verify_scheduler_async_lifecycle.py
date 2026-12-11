# -*- coding: utf-8 -*-
"""调度器异步启停（v0.18 M4）回归。

后端 `POST /scheduler/start|stop` 已改成"受理 + 后台线程"，进度写进
`SchedulerState` 的生命周期字段（WS snapshot 与 `GET /status` 都能读到）。
这里钉住：

1. `SchedulerState` 的 8 个生命周期字段形状与互斥（starting/stopping 不会同时为真）；
2. `start_async/stop_async` 的**幂等**语义（重复点不产生第二个线程）；
3. 后台线程结束后生命周期必须**收敛**（不能永远显示"启动中/停止中"）；
4. 路由契约：`start/stop` 都是 `async def` 且返回 202（源码级断言，避免退回同步阻塞）。

不依赖 TestClient（当前 venv 没有 httpx）。
"""
import logging
import sys
import threading
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.core.scheduler.state import SchedulerState  # noqa: E402
from backend.services.scheduler_service import (  # noqa: E402
    SchedulerService, StartOutcome,
)


class _FakeStore:
    """只实现生命周期所需的两个接口（其余由服务层用不到）。"""

    def __init__(self) -> None:
        self.state = SchedulerState()
        self.pushes = 0

    def set_lifecycle(self, kind: str = "", phase: str = "", message: str = "",
                      error: str = "") -> None:
        self.state.set_lifecycle(kind, phase, message, error)

    def push_snapshot(self) -> None:
        self.pushes += 1


def _fake_service() -> tuple[SchedulerService, _FakeStore]:
    svc = object.__new__(SchedulerService)          # 绕过 __init__（不需要真配置）
    svc._life_lock = threading.Lock()
    svc._start_thread = None
    svc._stop_thread = None
    svc.running = False
    svc.logger = logging.getLogger("verify_scheduler_async_lifecycle")
    svc.logger.addHandler(logging.NullHandler())
    store = _FakeStore()
    # task_state_store 是只读 property（转发到协作者缓存），这里直接塞底层字段
    svc._task_state_store_instance = store
    svc._push_snapshot = store.push_snapshot
    return svc, store


class StateLifecycleTest(unittest.TestCase):

    def test_fields_present_and_exclusive(self):
        state = SchedulerState()
        status = state.get_status()
        for key in ("starting", "start_phase", "start_message", "start_error",
                    "stopping", "stop_phase", "stop_message", "stop_error"):
            self.assertIn(key, status)
        self.assertFalse(status["starting"] or status["stopping"])

        state.set_lifecycle("start", "start:device", "正在连接模拟器")
        status = state.get_status()
        self.assertTrue(status["starting"])
        self.assertFalse(status["stopping"])
        self.assertEqual(status["start_phase"], "start:device")
        self.assertEqual(status["start_message"], "正在连接模拟器")

        state.set_lifecycle("stop", "stop:release", "正在释放设备", error="")
        status = state.get_status()
        self.assertTrue(status["stopping"])
        self.assertFalse(status["starting"], "start/stop 状态必须互斥")
        self.assertEqual(status["stop_phase"], "stop:release")

    def test_snapshot_carries_lifecycle(self):
        state = SchedulerState()
        state.set_lifecycle("start", "start:failed", "", "设备未就绪")
        snap = state.get_snapshot()
        self.assertTrue(snap["starting"])
        self.assertEqual(snap["start_error"], "设备未就绪")


class AsyncStartTest(unittest.TestCase):

    def test_accepts_immediately_and_converges(self):
        svc, store = _fake_service()
        gate = threading.Event()
        seen = {}

        def _start():
            # 关键回归：进入 start_with_outcome 时 running 必须是 False。
            # 旧实现 start_async 先置 running=True，于是 start_with_outcome 入口的
            # `if self.running: return already_running` 立刻命中 → 每次启动都假失败
            # （用户反馈"模拟器已启动时点一键启动直接报已在运行中"）。
            seen["running_at_entry"] = svc.running
            gate.wait(3)
            svc.running = True
            return StartOutcome(ok=True)

        svc.start_with_outcome = _start

        outcome = svc.start_async()
        self.assertTrue(outcome.ok, "首次受理应成功")
        status = store.state.get_status()
        self.assertTrue(status["starting"], "受理后应处于 starting")
        self.assertTrue(store.pushes >= 1, "受理时应推过一次快照")

        thread = svc._start_thread
        gate.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertFalse(seen["running_at_entry"],
                         "start_async 不得预先置 running（会让启动流程自己撞 already_running）")
        status = store.state.get_status()
        self.assertFalse(status["starting"], "线程结束后必须收敛，不能一直显示启动中")

    def test_stop_before_running_is_accepted_as_cancel(self):
        svc, store = _fake_service()
        from backend.services.scheduler_service import START_CODE_CANCELLED

        gate = threading.Event()

        def _start():
            gate.wait(3)
            return StartOutcome(ok=False, code=START_CODE_CANCELLED,
                                detail="启动已被取消")

        svc.start_with_outcome = _start
        svc.stop = lambda reason="": setattr(svc, "running", False)
        self.assertTrue(svc.start_async().ok)
        stop_out = svc.stop_async("用户取消启动")
        self.assertTrue(stop_out.ok, "running 尚未置位时也必须受理取消")
        gate.set()
        start_thread = svc._start_thread
        start_thread.join(3)
        stop_thread = svc._stop_thread
        if stop_thread is not None:
            stop_thread.join(3)
        status = store.state.get_status()
        self.assertFalse(status["starting"])
        self.assertFalse(status["stopping"])

    def test_second_start_is_idempotent(self):
        svc, _store = _fake_service()
        gate = threading.Event()
        svc.start_with_outcome = lambda: (gate.wait(3), StartOutcome(ok=True))[1]
        self.assertTrue(svc.start_async().ok)
        thread = svc._start_thread
        second = svc.start_async()
        self.assertFalse(second.ok)
        self.assertTrue(second.already_running)
        gate.set()
        thread.join(3)

    def test_cancelled_start_is_not_reported_as_failure(self):
        svc, store = _fake_service()
        from backend.services.scheduler_service import START_CODE_CANCELLED

        svc.start_with_outcome = lambda: StartOutcome(
            ok=False, code=START_CODE_CANCELLED, detail="启动已被取消")
        self.assertTrue(svc.start_async().ok)
        thread = svc._start_thread
        thread.join(3)
        status = store.state.get_status()
        self.assertFalse(status["starting"])
        self.assertFalse(svc.running)
        self.assertEqual(status["start_error"], "",
                         "用户取消不能写成启动失败")

    def test_failure_converges_with_error(self):
        svc, store = _fake_service()
        svc.start_with_outcome = lambda: StartOutcome(
            ok=False, code="device_not_ready", detail="设备未就绪")
        self.assertTrue(svc.start_async().ok)
        thread = svc._start_thread
        thread.join(3)
        self.assertFalse(svc.running)
        status = store.state.get_status()
        self.assertFalse(status["starting"])
        self.assertIn("设备未就绪", store.state.get_status()["start_error"])

    def test_start_rejected_while_stopping(self):
        svc, _store = _fake_service()
        gate = threading.Event()
        stopper = threading.Thread(target=gate.wait, args=(3,), daemon=True)
        stopper.start()
        svc._stop_thread = stopper
        outcome = svc.start_async()
        self.assertFalse(outcome.ok)
        self.assertIn("正在停止", outcome.detail)
        gate.set()
        stopper.join(3)


class AsyncStopTest(unittest.TestCase):

    def test_not_running_is_idempotent(self):
        svc, _store = _fake_service()
        outcome = svc.stop_async()
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.code, "not_running")

    def test_accepts_and_converges(self):
        svc, store = _fake_service()
        svc.running = True
        gate = threading.Event()

        def _stop(reason: str = "") -> bool:
            gate.wait(3)
            svc.running = False
            return True

        svc.stop = _stop
        outcome = svc.stop_async("用户手动停止")
        self.assertTrue(outcome.ok)
        status = store.state.get_status()
        self.assertTrue(status["stopping"], "受理后应处于 stopping")
        self.assertEqual(status["stop_phase"], "stop:begin")

        thread = svc._stop_thread
        gate.set()
        thread.join(3)
        self.assertFalse(store.state.get_status()["stopping"],
                         "停止完成后不能一直显示停止中")

    def test_second_stop_is_idempotent(self):
        svc, _store = _fake_service()
        svc.running = True
        gate = threading.Event()
        svc.stop = lambda reason="": (gate.wait(3), setattr(svc, "running", False), True)[2]
        self.assertTrue(svc.stop_async().ok)
        thread = svc._stop_thread
        second = svc.stop_async()
        self.assertTrue(second.ok)
        self.assertEqual(second.code, "already_stopping")
        gate.set()
        thread.join(3)

    def test_watchdog_converges_stuck_stop(self):
        """停止卡住时看门狗要收敛状态，不能让界面永远停在"停止中"。"""
        svc, store = _fake_service()
        svc.running = True
        gate = threading.Event()
        svc._set_phase("stop", "stop:begin", "正在停止调度器…")
        stuck = threading.Thread(target=gate.wait, args=(3,), daemon=True)
        stuck.start()
        svc._stop_thread = stuck
        try:
            svc._stop_watchdog(timeout=0.3)
            status = store.state.get_status()
            self.assertFalse(status["stopping"], "看门狗必须把 stopping 收敛掉")
            self.assertIn("超时", status["stop_error"])
            self.assertFalse(svc.running)
        finally:
            gate.set()
            stuck.join(3)


class FrameworkStopLifecycleTest(unittest.TestCase):
    """2026-12-08 现场：框架级错误从扫描线程直接 stop()，卡片永远显示"停止中"。

    根因：``scan_loop.scan()`` 在框架级错误时直接 ``service.stop(reason)``，
    而清空 stopping 生命周期只在 ``_run_stop()`` 里做；``stop()`` 末尾只推快照，
    最后一条快照仍带 stopping=True。这里钉住 stop() 自己必须收敛生命周期。
    """

    def setUp(self):
        self.service_src = (
            _PROJECT_ROOT / "backend" / "services" / "scheduler_service.py"
        ).read_text(encoding="utf-8")
        self.scan_src = (
            _PROJECT_ROOT / "backend" / "services" / "scheduler" / "scan_loop.py"
        ).read_text(encoding="utf-8")

    def test_framework_error_calls_stop_directly(self):
        self.assertIn("service.stop(stop_reason)", self.scan_src,
                      "框架级错误是在扫描线程里直接 stop()（不能 join 自己）")

    def test_stop_clears_stopping_lifecycle(self):
        stop_block = self.service_src.split("    def stop(", 1)[1].split(
            "    def get_status", 1)[0]
        import inspect
        from backend.services.scheduler.stop_sequence import StopSequence
        stop_block = inspect.getsource(StopSequence._finish)
        self.assertIn('_finish_lifecycle("stop")', stop_block,
                      "直接调用 stop() 也必须清空 stopping，否则前端永远停在停止中")


class RouteContractTest(unittest.TestCase):

    def setUp(self):
        self.src = (_PROJECT_ROOT / "backend" / "api" / "scheduler.py").read_text(
            encoding="utf-8")

    def test_start_and_stop_are_async(self):
        self.assertIn("async def start_scheduler", self.src)
        self.assertIn("async def stop_scheduler", self.src)
        self.assertIn("sched.start_async()", self.src)
        self.assertIn("sched.stop_async(", self.src)
        self.assertNotIn("sched.start_with_outcome()\n", self.src,
                         "路由里不该再同步调用 start_with_outcome")

    def test_routes_return_202(self):
        self.assertIn("status_code=202", self.src)
        self.assertIn('"state": "starting"', self.src)
        self.assertIn('"state": "stopping"', self.src)

    def test_stop_uses_peek_to_avoid_creating_instance(self):
        stop_block = self.src.split("async def stop_scheduler", 1)[1]
        self.assertIn("peek_scheduler", stop_block,
                      "stop 用 peek 就够，避免给未启动的配置创建实例")


if __name__ == "__main__":
    unittest.main(verbosity=2)
