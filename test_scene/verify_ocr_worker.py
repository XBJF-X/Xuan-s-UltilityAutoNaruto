# -*- coding: utf-8 -*-
"""v0.18.1 内存优化 B+F 回归：OCR 子进程客户端 + 资源生命周期（离线）。

覆盖：
1. IPC 端到端（worker --engine=fake）：起进程 → 一次 OCR → 关进程（含握手/日志回流）；
2. 开关 off：一次都不启 worker，直接走进程内兜底；
3. 单次调用失败：重启 + 重试 1 次；再失败回落进程内（不抛给上层）；
4. S2 熔断：连续 3 次启动失败 → circuit_open，后续调用不再尝试启动；
5. ocr_runtime：引用计数 / 忙碌不释放 / 宽限期不释放 / 到点释放（worker + 引擎）/
   force 忽略忙碌 / 事件与计数落账。
"""
import json
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

# 测试环境：不复制 ocr_worker.exe、worker 用假引擎（离线、秒级）
os.environ["XUAN_OCR_WORKER_NO_RENAME"] = "1"
os.environ["XUAN_OCR_WORKER_ENGINE"] = "fake"

import numpy as np  # noqa: E402

from backend.runtime import ocr_runtime as rt  # noqa: E402
from backend.runtime import ocr_worker_client as owc  # noqa: E402

MB = 1024 * 1024


class _StubEngine:
    """进程内兜底引擎替身。"""

    def __init__(self):
        self.calls = 0

    def ocr(self, image, box=None, image_size=(1600, 900), raw_json=False):
        self.calls += 1
        rows = [{"text": "INPROC", "score": 1.0, "box": [[0, 0], [1, 0], [1, 1], [0, 1]]}]
        return rows if raw_json else "INPROC"


class IpcEndToEndTest(unittest.TestCase):
    """真起一个 worker 子进程（假引擎），验证握手 + 一次推理 + 关闭。"""

    def setUp(self):
        owc.reset_for_tests()

    def tearDown(self):
        owc.reset_for_tests()

    def test_start_ocr_and_shutdown(self):
        client = owc.OcrWorkerClient()
        img = np.zeros((60, 120, 3), dtype=np.uint8)
        t0 = time.perf_counter()
        rows = client.ocr(img, None, image_size=(120, 60), raw_json=True)
        elapsed = time.perf_counter() - t0
        self.assertIsInstance(rows, list)
        self.assertEqual(rows[0]["text"], "FAKE")
        self.assertEqual(client.state, "alive")
        status = client.status()
        self.assertGreater(status["pid"], 0)
        self.assertLess(elapsed, 40.0, "冷启动（含进程+引擎）应在数十秒内")
        self.assertTrue(client.shutdown(), "shutdown 应真的停掉进程")
        self.assertEqual(client.state, "off")

    def test_second_call_reuses_worker(self):
        client = owc.OcrWorkerClient()
        img = np.zeros((30, 60, 3), dtype=np.uint8)
        client.ocr(img, None, image_size=(60, 30), raw_json=True)
        pid1 = client.status()["pid"]
        client.ocr(img, None, image_size=(60, 30), raw_json=True)
        self.assertEqual(client.status()["pid"], pid1, "第二次调用必须复用同一个 worker")
        client.shutdown()


class EventSampleTest(unittest.TestCase):
    """worker 就绪必须落一条 ocr:init（否则子进程化后 System.log 看不到"引擎已加载"）。"""

    def setUp(self):
        owc.reset_for_tests()

    def tearDown(self):
        owc.reset_for_tests()

    def test_worker_start_emits_ocr_init(self):
        events = []
        import backend.runtime.runtime_stats as stats_mod
        client = owc.OcrWorkerClient()
        img = np.zeros((20, 40, 3), dtype=np.uint8)
        with mock.patch.object(stats_mod, "emit_event",
                               side_effect=lambda tag, *a, **kw: events.append(tag) or True):
            client.ocr(img, None, image_size=(40, 20), raw_json=True)
        self.assertIn("ocr:init", events, "worker 就绪应触发 ocr:init 事件")
        client.shutdown()


class OrphanGuardTest(unittest.TestCase):
    """P0：父进程消失后 worker 必须自己退出（不能变成 365MB 的孤儿）。"""

    def _spawn(self, extra_args):
        import subprocess
        from backend.runtime.worker_launch import worker_argv
        args = ["--mode=serve", "--engine=fake", "--port", "0",
                "--authkey", "verify-orphan"] + extra_args
        proc = subprocess.Popen(worker_argv(os.environ.get("PYTHON", sys.executable), args),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        line = proc.stdout.readline()
        return proc, json.loads(line.decode("utf-8", "replace"))

    def test_exits_when_parent_pid_missing(self):
        # 传一个不存在的父 PID：看门狗应在数秒内让 worker 退出
        proc, handshake = self._spawn(["--parent-pid", "999999", "--reconnect-grace", "1"])
        try:
            proc.wait(timeout=25)
            self.assertIsNotNone(proc.returncode, "父进程不存在时 worker 必须退出")
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_exits_after_reconnect_grace(self):
        # 父进程（本测试）健在，但连接断开且不重连 → 宽限期到点自己走
        from multiprocessing.connection import Client
        proc, handshake = self._spawn(["--parent-pid", str(os.getpid()),
                                       "--reconnect-grace", "1"])
        try:
            conn = Client(("127.0.0.1", int(handshake["port"])), authkey=b"verify-orphan")
            conn.close()
            proc.wait(timeout=25)
            self.assertIsNotNone(proc.returncode, "断连后超过宽限必须退出")
        finally:
            if proc.poll() is None:
                proc.kill()


class SwitchAndFallbackTest(unittest.TestCase):
    def setUp(self):
        rt.reset_for_tests()
        owc.reset_for_tests()
        self.stub = _StubEngine()

    def tearDown(self):
        owc.reset_for_tests()

    def _client_with_stub(self):
        client = owc.OcrWorkerClient()
        client._in_process = lambda: self.stub   # type: ignore[method-assign]
        return client

    def test_switch_off_never_starts_worker(self):
        client = self._client_with_stub()
        with mock.patch.object(owc, "_read_switch", return_value="off"), \
                mock.patch.object(client, "_ensure_started_locked") as ensure:
            out = client.ocr(np.zeros((10, 10, 3), dtype=np.uint8))
        self.assertEqual(out, "INPROC")
        ensure.assert_not_called()
        self.assertEqual(self.stub.calls, 1)

    def test_call_failure_restarts_then_raises_without_inproc_fallback(self):
        client = self._client_with_stub()
        down = owc._WorkerDown("boom")
        with mock.patch.object(owc, "_read_switch", return_value="auto"), \
                mock.patch.object(client, "_ensure_started_locked", return_value=True), \
                mock.patch.object(client, "_call_locked", side_effect=[down, down]) as call, \
                mock.patch.object(client, "_teardown_locked") as teardown:
            with self.assertRaises(owc.OcrWorkerError) as cm:
                client.ocr(np.zeros((10, 10, 3), dtype=np.uint8))
        self.assertIn("boom", str(cm.exception))
        self.assertEqual(self.stub.calls, 0, "auto/on 不得回落进程内 DML")
        self.assertEqual(call.call_count, 2, "首次 + 重试 1 次")
        self.assertGreaterEqual(teardown.call_count, 1, "失败后必须清理进程")

    def test_start_failure_counter_opens_circuit(self):
        client = self._client_with_stub()
        for _ in range(owc.MAX_START_FAILURES):
            client._note_start_failure()
        self.assertTrue(client.status()["circuit"], "连续 3 次启动失败必须熔断")
        self.assertEqual(client.state, "circuit_open")

    def test_circuit_breaker_after_three_real_spawn_failures(self):
        client = self._client_with_stub()
        bad = [["definitely-not-a-real-exe-xyz"]]
        with mock.patch.object(owc, "_read_switch", return_value="auto"), \
                mock.patch.object(client, "_candidate_cmds", return_value=bad), \
                mock.patch.object(client, "_ensure_started_locked",
                                  wraps=client._ensure_started_locked) as ensure:
            for _ in range(owc.MAX_START_FAILURES):
                with self.assertRaises(owc.OcrWorkerError):
                    client.ocr(np.zeros((10, 10, 3), dtype=np.uint8))
            self.assertEqual(self.stub.calls, 0,
                             "auto/on 启动失败不得回落进程内引擎")
            self.assertTrue(client.status()["circuit"], "真实启动失败 3 次后必须熔断")
            before = ensure.call_count
            with self.assertRaises(owc.OcrWorkerError) as cm:
                client.ocr(np.zeros((10, 10, 3), dtype=np.uint8))
        self.assertIn("熔断", str(cm.exception))
        self.assertEqual(self.stub.calls, 0)
        self.assertEqual(ensure.call_count, before, "熔断后不得再尝试启动")

    def test_success_resets_failure_counter(self):
        client = self._client_with_stub()
        client._start_failures = 2
        with mock.patch.object(owc, "_read_switch", return_value="auto"), \
                mock.patch.object(client, "_ensure_started_locked", return_value=True), \
                mock.patch.object(client, "_call_locked", return_value="OK"):
            self.assertEqual(client.ocr(np.zeros((10, 10, 3), dtype=np.uint8)), "OK")
        self.assertEqual(client._start_failures, 0, "启动成功后计数必须清零")


class PrewarmTest(unittest.TestCase):
    """启动调度器时后台预热：不阻塞、失败不抛、off 模式不启动。"""

    def setUp(self):
        owc.reset_for_tests()

    def tearDown(self):
        owc.reset_for_tests()

    def test_ensure_started_starts_worker(self):
        client = owc.OcrWorkerClient()
        self.assertTrue(client.ensure_started(), "预热应能启动 worker")
        self.assertEqual(client.state, "alive")
        client.shutdown()

    def test_ensure_started_warms_first_frame(self):
        client = owc.OcrWorkerClient()
        self.assertTrue(client.ensure_started(warm_frame=True))
        self.assertEqual(client.state, "alive")
        # 预热帧之后，worker 仍然是同一个进程（没有重启）
        pid = client.status()["pid"]
        self.assertTrue(client.ensure_started(warm_frame=False))
        self.assertEqual(client.status()["pid"], pid)
        client.shutdown()

    def test_ensure_started_respects_switch_off(self):
        client = owc.OcrWorkerClient()
        with mock.patch.object(owc, "_read_switch", return_value="off"):
            self.assertFalse(client.ensure_started())
        self.assertEqual(client.state, "off")

    def test_prewarm_helper_never_raises(self):
        from backend.services.scheduler_service import SchedulerService
        fake_self = SimpleNamespace(logger=mock.Mock())
        with mock.patch.object(owc, "get_ocr_client", side_effect=RuntimeError("boom")):
            SchedulerService._prewarm_ocr_worker(fake_self)   # 不抛即可


class IdleStopTest(unittest.TestCase):
    """worker 空闲自动停止：任务间长等待时释放约 260MB。"""

    def setUp(self):
        from backend.runtime import ocr_runtime
        ocr_runtime.reset_for_tests()

    def _client(self):
        client = owc.OcrWorkerClient()
        client._proc = SimpleNamespace(poll=lambda: None)
        client._state_enum = owc.OcrWorkerState.ALIVE
        return client

    def test_idle_after_threshold_stops_worker(self):
        client = self._client()
        client._last_activity = time.monotonic() - (owc.IDLE_STOP_SECONDS + 1)
        stopped = []
        with mock.patch.object(client, "_teardown_locked",
                               side_effect=lambda **kw: stopped.append(kw) or True):
            self.assertTrue(client._maybe_stop_idle_worker())
        self.assertEqual(len(stopped), 1)

    def test_running_scheduler_uses_longer_idle_threshold(self):
        from backend.runtime import ocr_runtime

        client = self._client()
        client._last_activity = time.monotonic() - (owc.IDLE_STOP_SECONDS + 1)
        with mock.patch.object(ocr_runtime, "has_running_scheduler",
                               return_value=True), \
                mock.patch.object(client, "_teardown_locked",
                                  side_effect=lambda **kw: True) as teardown:
            self.assertFalse(client._maybe_stop_idle_worker(),
                             "调度器在跑时 180s 不应触发回收（避免 3 分钟一次重启）")
            teardown.assert_not_called()
            client._last_activity = time.monotonic() - (
                owc.ACTIVE_SCHEDULER_IDLE_STOP_SECONDS + 1)
            self.assertTrue(client._maybe_stop_idle_worker())
            self.assertEqual(teardown.call_count, 1)

    def test_recent_activity_keeps_worker(self):
        client = self._client()
        client._last_activity = time.monotonic()
        with mock.patch.object(client, "_teardown_locked") as teardown:
            self.assertFalse(client._maybe_stop_idle_worker())
        teardown.assert_not_called()

    def test_ocr_call_refreshes_activity(self):
        client = self._client()
        client._last_activity = 0.0
        with mock.patch.object(owc, "_read_switch", return_value="off"), \
                mock.patch.object(client, "_in_process",
                                  return_value=SimpleNamespace(ocr=lambda *a, **k: [])):
            client.ocr(np.zeros((4, 4, 3), dtype=np.uint8), raw_json=True)
        self.assertGreater(client._last_activity, 0.0)


class RuntimeReleaseTest(unittest.TestCase):
    def setUp(self):
        rt.reset_for_tests()
        self.freed = []
        self.events = []
        self.worker_stopped = []

    def _patchers(self, worker=True, engine=True, rss=(400.0, 100.0)):
        import backend.runtime.ocr_worker_client as client_mod
        import backend.runtime.runtime_stats as stats_mod
        return [
            mock.patch.object(client_mod, "shutdown_ocr_worker",
                              side_effect=lambda *a, **kw: self.worker_stopped.append(1) or worker),
            mock.patch.object(rt, "_drop_in_process_engine", return_value=engine),
            mock.patch.object(rt, "_rss_mb", side_effect=list(rss)),
            mock.patch.object(stats_mod, "note_release",
                              side_effect=lambda reason, freed: self.freed.append((reason, freed))),
            mock.patch.object(stats_mod, "emit_event",
                              side_effect=lambda tag, *a, **kw: self.events.append((tag, kw))),
        ]

    def _run(self, patchers, fn):
        for p in patchers:
            p.start()
        try:
            return fn()
        finally:
            for p in patchers:
                p.stop()

    def test_busy_blocks_release(self):
        rt.acquire("sched:A")
        patchers = self._patchers()
        result = self._run(patchers, lambda: rt.maybe_release("sched:stop"))
        self.assertFalse(result["released"])
        self.assertEqual(result["why"], "busy")
        self.assertEqual(self.worker_stopped, [], "忙碌时不得杀 worker")

    def test_running_scheduler_blocks_release(self):
        rt.note_scheduler("Config_1", True)
        patchers = self._patchers()
        result = self._run(patchers, lambda: rt.maybe_release("periodic"))
        self.assertFalse(result["released"])
        self.assertEqual(result["why"], "busy")

    def test_grace_blocks_release(self):
        rt.acquire("sched:A")
        rt.release("sched:A")
        patchers = self._patchers()
        with mock.patch.object(rt, "GRACE_SECONDS", 600.0):
            result = self._run(patchers, lambda: rt.maybe_release("periodic"))
        self.assertFalse(result["released"])
        self.assertEqual(result["why"], "grace")
        self.assertGreater(result["wait_seconds"], 0)

    def test_release_after_grace(self):
        rt.acquire("sched:A")
        rt.release("sched:A")
        patchers = self._patchers()
        with mock.patch.object(rt, "GRACE_SECONDS", 0.0):
            result = self._run(patchers, lambda: rt.maybe_release("periodic"))
        self.assertTrue(result["released"])
        self.assertTrue(result["worker"])
        self.assertTrue(result["engine"])
        self.assertEqual(result["freed_mb"], 300.0)
        self.assertEqual(self.freed, [("periodic", 300 * MB)])
        self.assertEqual(self.events[0][0], "resources:release")

    def test_force_ignores_busy(self):
        rt.acquire("sched:A")
        rt.note_scheduler("Config_1", True)
        patchers = self._patchers()
        result = self._run(patchers, lambda: rt.maybe_release("exit", force=True))
        self.assertTrue(result["released"], "退出路径必须强放")

    def test_release_noop_when_nothing_loaded(self):
        patchers = self._patchers(worker=False, engine=False)
        with mock.patch.object(rt, "GRACE_SECONDS", 0.0):
            result = self._run(patchers, lambda: rt.maybe_release("periodic"))
        self.assertFalse(result["released"])
        self.assertEqual(result["why"], "nothing_to_release")
        self.assertEqual(result["freed_mb"], 0.0)
        self.assertEqual(self.events, [], "没有可释放的东西时不得落 resources:release")
        self.assertEqual(self.freed, [], "也不得累计释放量")

    def test_drop_engine_only_when_loaded(self):
        fake = SimpleNamespace(
            get_ocr_device_status=lambda: {"engine_loaded": False},
            reset_shared_onnx_ocr=lambda: None)
        with mock.patch.dict(sys.modules, {"backend.core.legacy.OnnxOcr": fake}):
            self.assertFalse(rt._drop_in_process_engine(), "没建过引擎不应调用 reset")
        fake2 = SimpleNamespace(
            get_ocr_device_status=lambda: {"engine_loaded": True},
            reset_shared_onnx_ocr=lambda: None)
        with mock.patch.dict(sys.modules, {"backend.core.legacy.OnnxOcr": fake2}):
            self.assertTrue(rt._drop_in_process_engine(), "建过引擎必须 reset")


class WiringTest(unittest.TestCase):
    """调度器与退出路径的接线（不真启调度器，只验证调用语义）。"""

    def setUp(self):
        rt.reset_for_tests()

    def test_scheduler_note_and_acquire(self):
        fake_self = SimpleNamespace(
            config=SimpleNamespace(config_path=Path("/tmp/Config_9.json")),
            logger=mock.Mock())
        from backend.services.scheduler_service import SchedulerService
        SchedulerService._note_ocr_running(fake_self, True)
        snap = rt.snapshot()
        self.assertEqual(snap["running_schedulers"], ["Config_9"])
        self.assertEqual(snap["owners"].get("sched:Config_9"), 1)
        SchedulerService._note_ocr_running(fake_self, False)
        snap = rt.snapshot()
        self.assertEqual(snap["running_schedulers"], [])
        self.assertEqual(snap["owners"].get("sched:Config_9"), None)

    def test_main_exposes_force_release(self):
        import backend.main as main
        self.assertTrue(callable(getattr(main, "_release_ocr_resources", None)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
