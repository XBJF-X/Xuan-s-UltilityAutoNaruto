# -*- coding: utf-8 -*-
"""P6 回归：OCR worker 预热握手/父进程看门狗、auto/on 隔离语义、设置轮换、
GPU 完整探测/驱动缓存/ORT CPU 回落、L08 摘要与 L10 路径。"""
from __future__ import annotations

import ast
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.runtime import gpu_adapters as gpu  # noqa: E402
from backend.runtime import ocr_worker_client as owc  # noqa: E402
from backend.workers import ocr_worker  # noqa: E402


def _adapter(index, vendor=gpu.VENDOR_NVIDIA, vram=1 << 30, name="GPU"):
    kind = gpu.classify(gpu.GpuAdapter(
        index=index, name=name, vendor_id=vendor, device_id=1,
        dedicated_vram=vram, shared_system=0, flags=0, kind=gpu.KIND_UNKNOWN))
    return gpu.GpuAdapter(
        index=index, name=name, vendor_id=vendor, device_id=1,
        dedicated_vram=vram, shared_system=0, flags=0, kind=kind)


class WorkerWarmAndWatchdogTest(unittest.TestCase):
    def test_warm_runs_before_listener_handshake(self):
        events = []

        class _Engine:
            def __init__(self):
                self.calls = 0

            def ocr(self, image, box=None, image_size=(1600, 900), raw_json=False):
                self.calls += 1
                events.append("warm")
                return []

        class _Listener:
            def __init__(self, addr, authkey=None):
                events.append("listener")
                self.address = ("127.0.0.1", 45678)

            def accept(self):
                raise OSError("stop-test")

        args = SimpleNamespace(
            authkey="k", engine="fake", port=0, parent_pid=0,
            warm_timeout=2.0, reconnect_grace=0.0,
            parent_watch_interval=0.5)
        buf = io.StringIO()
        with mock.patch.object(ocr_worker, "_build_engine",
                               return_value=_Engine()) as build, \
                mock.patch("multiprocessing.connection.Listener", _Listener), \
                mock.patch.object(sys, "stdout", buf):
            code = ocr_worker._cmd_serve(args)
        self.assertEqual(code, 0)
        self.assertEqual(events, ["warm", "listener"],
                         "必须先完成模型+warm，再创建 Listener/报告 ready")
        build.assert_called_once()
        line = buf.getvalue().strip().splitlines()[0]
        payload = json.loads(line)
        self.assertEqual(payload["port"], 45678)
        self.assertEqual(payload["engine"], "fake")

    def test_warm_timeout_does_not_report_ready(self):
        class _Slow:
            def ocr(self, *a, **kw):
                time.sleep(0.25)
                return []

        t0 = time.monotonic()
        self.assertFalse(ocr_worker._warm_engine(_Slow(), timeout=0.05))
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_parent_watch_started_before_engine_build(self):
        events = []

        class _Stop(Exception):
            pass

        def fake_watch(pid, interval=0.5):
            events.append(("watch", pid))

        def fake_build(kind):
            events.append(("build", kind))
            raise _Stop()

        args = SimpleNamespace(authkey="k", engine="fake", port=0,
                               parent_pid=12345, warm_timeout=1.0,
                               reconnect_grace=0.0,
                               parent_watch_interval=0.5)
        with mock.patch.object(ocr_worker, "_watch_parent",
                               side_effect=fake_watch), \
                mock.patch.object(ocr_worker, "_build_engine",
                                  side_effect=fake_build):
            with self.assertRaises(_Stop):
                ocr_worker._cmd_serve(args)
        self.assertEqual(events, [("watch", 12345), ("build", "fake")],
                         "看门狗必须在 _build_engine 之前启动（覆盖慢初始化）")

    def test_watch_parent_exits_when_parent_dead(self):
        class _ExitCalled(Exception):
            pass

        fired = threading.Event()

        def fake_exit(code=0):
            fired.set()
            raise SystemExit(code)

        with mock.patch.object(ocr_worker, "_parent_create_time", return_value=1.0), \
                mock.patch.object(ocr_worker, "_parent_alive", return_value=False), \
                mock.patch.object(ocr_worker.os, "_exit", side_effect=fake_exit):
            ocr_worker._watch_parent(999999, interval=0.05)
            self.assertTrue(fired.wait(1.0), "父进程消失后看门狗必须触发退出")


class ClientIsolationSemanticsTest(unittest.TestCase):
    def test_auto_and_on_never_fallback_to_inproc_on_start_failure(self):
        for switch in ("auto", "on"):
            with self.subTest(switch=switch):
                client = owc.OcrWorkerClient()
                inproc = mock.Mock()
                client._in_process = lambda: inproc
                with mock.patch.object(owc, "_read_switch", return_value=switch), \
                        mock.patch.object(client, "_ensure_started_locked",
                                          return_value=False):
                    with self.assertRaises(owc.OcrWorkerError) as cm:
                        client.ocr(object())
                self.assertIn("启动失败", str(cm.exception))
                inproc.ocr.assert_not_called()

    def test_auto_and_on_circuit_raise_without_inproc(self):
        client = owc.OcrWorkerClient()
        client._circuit = True
        inproc = mock.Mock()
        client._in_process = lambda: inproc
        with mock.patch.object(owc, "_read_switch", return_value="on"):
            with self.assertRaises(owc.OcrWorkerError):
                client.ocr(object())
        inproc.ocr.assert_not_called()

    def test_off_uses_inproc_without_starting_worker(self):
        client = owc.OcrWorkerClient()
        stub = SimpleNamespace(ocr=lambda *a, **k: "INPROC")
        client._in_process = lambda: stub
        with mock.patch.object(owc, "_read_switch", return_value="off"), \
                mock.patch.object(client, "_ensure_started_locked") as ensure:
            self.assertEqual(client.ocr(object()), "INPROC")
        ensure.assert_not_called()

    def test_first_call_budget_then_normal_timeout_budget(self):
        client = owc.OcrWorkerClient()
        seen = []

        def fake_call(image, box, image_size, raw_json):
            seen.append(client._active_call_timeout)
            return "OK"

        with mock.patch.object(owc, "_read_switch", return_value="auto"), \
                mock.patch.object(client, "_ensure_started_locked", return_value=True), \
                mock.patch.object(client, "_call_locked", side_effect=fake_call):
            self.assertEqual(client.ocr(object()), "OK")
            self.assertEqual(client.ocr(object()), "OK")
        self.assertEqual(seen, [owc.FIRST_CALL_TIMEOUT, owc.CALL_TIMEOUT])

    def test_timeout_is_explicit_error_without_retry_loop(self):
        client = owc.OcrWorkerClient()
        down = owc._WorkerDown("推理超时（30s）")
        with mock.patch.object(owc, "_read_switch", return_value="auto"), \
                mock.patch.object(client, "_ensure_started_locked", return_value=True), \
                mock.patch.object(client, "_call_locked", side_effect=down) as call, \
                mock.patch.object(client, "_teardown_locked", return_value=True) as td:
            with self.assertRaises(owc.OcrWorkerError) as cm:
                client.ocr(object())
        self.assertIn("推理超时", str(cm.exception))
        self.assertEqual(call.call_count, 1, "超时不得循环重启重试")
        td.assert_called_once()

    def test_ensure_started_waits_warm_handshake_without_extra_client_frame(self):
        client = owc.OcrWorkerClient()
        with mock.patch.object(owc, "_read_switch", return_value="auto"), \
                mock.patch.object(client, "_ensure_started_locked",
                                  return_value=True) as ensure, \
                mock.patch.object(client, "_call_locked") as call:
            self.assertTrue(client.ensure_started(warm_frame=True))
        ensure.assert_called_once_with("auto", reason="prewarm")
        call.assert_not_called()


class RotationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.client = owc.OcrWorkerClient()
        self.switch = {"value": "auto"}
        self.events = []
        self.inproc_calls = []
        self.stub = SimpleNamespace(
            ocr=lambda *a, **k: self.inproc_calls.append("inproc") or "INPROC")
        self.client._in_process = lambda: self.stub

        def fake_teardown(*, wait=3.0, graceful=False):
            self.events.append("teardown")
            return True

        self.client._teardown_locked = fake_teardown

    def _patch_common(self):
        return mock.patch.multiple(
            owc, _read_switch=lambda: self.switch["value"],
            _reset_switch_cache=lambda: self.events.append("reset_switch"),
            ROTATE_GRACE_SECONDS=0.5,
        ), mock.patch.object(self.client, "_reset_after_settings",
                             side_effect=lambda: self.events.append("reset_client")), \
            mock.patch("backend.core.legacy.OnnxOcr.reset_shared_onnx_ocr",
                       side_effect=lambda: self.events.append("reset_engine")), \
            mock.patch.object(gpu, "clear_cache",
                              side_effect=lambda: self.events.append("clear_gpu")), \
            mock.patch("backend.core.legacy.OnnxOcr.get_shared_onnx_ocr",
                       side_effect=lambda: self.events.append("build_inproc") or object())

    def test_rotation_waits_inflight_queues_new_reads_new_setting_and_releases(self):
        p1, p2, p3, p4, p5 = self._patch_common()
        with p1, p2, p3, p4, p5:
            call_entered = threading.Event()
            call_release = threading.Event()
            call_log = []
            new_call_started = threading.Event()
            self.client._ensure_started_locked = lambda *a, **k: True

            def fake_call(image, box, image_size, raw_json):
                idx = len(call_log) + 1
                call_log.append(("call", idx))
                if idx == 1:
                    call_entered.set()
                    call_release.wait(2.0)
                    return "OLD"
                return "UNEXPECTED"

            self.client._call_locked = fake_call
            old_result = []
            old_thread = threading.Thread(
                target=lambda: old_result.append(self.client.ocr(object())))
            old_thread.start()
            self.assertTrue(call_entered.wait(1.0))
            self.switch["value"] = "off"
            rotation_result = []
            rot = threading.Thread(
                target=lambda: rotation_result.append(self.client.apply_settings("test")))
            rot.start()
            time.sleep(0.05)
            self.assertTrue(self.client._rotating)
            new_result = []

            def queued_call():
                new_call_started.set()
                new_result.append(self.client.ocr(object()))

            new_thread = threading.Thread(target=queued_call)
            new_thread.start()
            self.assertTrue(new_call_started.wait(1.0))
            time.sleep(0.05)
            self.assertEqual(self.inproc_calls, [],
                             "轮换期间新请求必须排队，不得进入旧/新引擎")
            call_release.set()
            old_thread.join(1.0)
            rot.join(2.0)
            new_thread.join(2.0)
        self.assertEqual(old_result, ["OLD"], "在途请求自然完成")
        self.assertEqual(rotation_result, [True])
        self.assertEqual(new_result, ["INPROC"],
                         "排队请求在轮换结束后读取新配置 off 走进程内引擎")
        self.assertEqual(self.events.count("teardown"), 1)
        self.assertIn("reset_engine", self.events)
        self.assertIn("clear_gpu", self.events)
        self.assertLess(self.events.index("teardown"), self.events.index("reset_engine"))

    def test_rotation_timeout_kills_old_worker_and_errors_inflight_and_waiters(self):
        p1, p2, p3, p4, p5 = self._patch_common()
        with p1, p2, p3, p4, p5, mock.patch.object(owc, "ROTATE_GRACE_SECONDS", 0.08):
            entered = threading.Event()
            release = threading.Event()
            self.client._ensure_started_locked = lambda *a, **k: True
            self.client.ensure_started = lambda **k: self.events.append("ensure") or True
            self.client._reset_after_settings = lambda: self.events.append("reset_client")

            def slow_call(*args, **kwargs):
                entered.set()
                release.wait(2.0)
                return "SLOW_RESULT"

            self.client._call_locked = slow_call
            first = []
            errs = []

            def first_call():
                try:
                    first.append(self.client.ocr(object()))
                except Exception as e:  # noqa: BLE001
                    errs.append(e)

            t1 = threading.Thread(target=first_call)
            t1.start()
            self.assertTrue(entered.wait(1.0))
            rot_result = []
            rot = threading.Thread(
                target=lambda: rot_result.append(self.client.apply_settings("slow")))
            rot.start()
            time.sleep(0.05)
            waiter_errors = []

            def waiter():
                try:
                    self.client.ocr(object())
                except Exception as e:  # noqa: BLE001
                    waiter_errors.append(e)

            tw = threading.Thread(target=waiter)
            tw.start()
            rot.join(2.0)
            tw.join(2.0)
            self.assertEqual(rot_result, [False], "超时轮换必须返回失败")
            self.assertTrue(waiter_errors, "失败轮换时排队请求收到明确错误")
            self.assertIsInstance(waiter_errors[0], owc.OcrWorkerError)
            self.assertIn("轮换", str(waiter_errors[0]))
            self.assertIn("teardown", self.events)
            release.set()
            t1.join(2.0)
            self.assertEqual(first, [], "被强杀的旧在途调用不能静默成功")
            self.assertTrue(errs and isinstance(errs[0], owc.OcrWorkerError))
            self.assertIn("轮换中止", str(errs[0]))

    def test_concurrent_apply_settings_serialized_and_off_on_off_roundtrip(self):
        p1, p2, p3, p4, p5 = self._patch_common()
        active = {"n": 0, "max": 0}
        count = {"ensure": 0}
        lock = threading.Lock()

        def slow_teardown(*, wait=3.0, graceful=False):
            with lock:
                active["n"] += 1
                active["max"] = max(active["max"], active["n"])
            time.sleep(0.08)
            with lock:
                active["n"] -= 1
            self.events.append("teardown")
            return True

        self.client._teardown_locked = slow_teardown
        self.client._ensure_started_locked = lambda *a, **k: (
            count.__setitem__("ensure", count["ensure"] + 1) or True)
        self.client.ensure_started = lambda **k: (
            count.__setitem__("ensure", count["ensure"] + 1) or True)
        self.switch["value"] = "on"
        self.client._reset_after_settings = lambda: None
        with p1, p2, p3, p4, p5:
            results = []
            threads = [threading.Thread(
                target=lambda: results.append(self.client.apply_settings("par")))
                for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(2.0)
            self.assertEqual(results, [True, True])
            self.assertEqual(active["max"], 1, "连续保存/重建必须串行轮换")
            self.assertEqual(count["ensure"], 2, "on 每次轮换后启动一次新 worker")
            self.switch["value"] = "off"
            count["before"] = count["ensure"]
            self.assertTrue(self.client.apply_settings("off"))
            self.assertEqual(count["ensure"], count["before"],
                             "off 轮换不启动 worker")
            self.switch["value"] = "on"
            self.assertTrue(self.client.apply_settings("on-again"))
            self.assertEqual(count["ensure"], count["before"] + 1,
                             "off→on 重新启动 worker")

    def test_settings_api_triggers_rotation_and_reports_failure(self):
        from fastapi import HTTPException
        from backend.api import settings as api
        import asyncio
        fake_service = mock.Mock()
        fake_service.set.return_value = True
        req = SimpleNamespace(section="助手设置", key="OCR子进程", value="auto")
        with mock.patch.object(api, "settings_service", fake_service), \
                mock.patch("backend.runtime.ocr_worker_client.apply_settings",
                           return_value=True) as rotate:
            res = asyncio.run(api.set_setting(req))
        self.assertTrue(res["ok"])
        rotate.assert_called_once()
        with mock.patch.object(api, "settings_service", fake_service), \
                mock.patch("backend.runtime.ocr_worker_client.apply_settings",
                           return_value=False):
            with self.assertRaises(HTTPException) as cm:
                asyncio.run(api.set_setting(req))
        self.assertEqual(cm.exception.status_code, 500)
        # 非 OCR 设置不触发轮换
        other = SimpleNamespace(section="助手设置", key="启动提示", value="True")
        with mock.patch.object(api, "settings_service", fake_service), \
                mock.patch("backend.runtime.ocr_worker_client.apply_settings") as rot3:
            asyncio.run(api.set_setting(other))
        rot3.assert_not_called()
        # 保存失败不触发轮换
        fake_service.set.return_value = False
        with mock.patch.object(api, "settings_service", fake_service), \
                mock.patch("backend.runtime.ocr_worker_client.apply_settings") as rot4:
            with self.assertRaises(HTTPException):
                asyncio.run(api.set_setting(req))
        rot4.assert_not_called()


class GpuPolicyTest(unittest.TestCase):
    def test_choice_from_probes_requires_complete_order(self):
        discrete = _adapter(1, gpu.VENDOR_NVIDIA, 4 << 30, "RTX")
        integrated = _adapter(0, gpu.VENDOR_INTEL, 128 << 20, "UHD")
        adapters = [integrated, discrete]
        # 推荐独显失败，但核显还没探测 → 未确定（交给 _pick_and_probe）
        self.assertIsNone(gpu._choice_from_probes(
            adapters, "auto", {"1": {"ok": False}}))
        # 双显卡：独显失败、核显可用的回退
        choice = gpu._choice_from_probes(
            adapters, "auto", {"1": {"ok": False}, "0": {"ok": True}})
        self.assertIsNotNone(choice)
        self.assertTrue(choice.use_gpu)
        self.assertEqual(choice.index, 0)
        # 所有可用适配器都明确失败 → CPU dml_probe_failed
        choice2 = gpu._choice_from_probes(
            adapters, "auto", {"1": {"ok": False}, "0": {"ok": False}})
        self.assertIsNotNone(choice2)
        self.assertFalse(choice2.use_gpu)
        self.assertEqual(choice2.reason, "dml_probe_failed")

    def test_isolated_none_does_not_create_parent_dml_session_or_cache_failure(self):
        adapter = _adapter(1)
        parent_calls = []
        remember_calls = []
        isolated_calls = []
        with mock.patch.object(gpu, "list_adapters", return_value=[adapter]), \
                mock.patch.object(gpu, "recommend", return_value=adapter), \
                mock.patch.object(gpu, "probe_dml_isolated",
                                  side_effect=lambda i, **k: isolated_calls.append(i) or None), \
                mock.patch.object(gpu, "probe_dml", side_effect=lambda i, **k: parent_calls.append(i) or False), \
                mock.patch.object(gpu, "_ocr_worker_explicit_off", return_value=False), \
                mock.patch.object(gpu, "_remember_probe", side_effect=lambda *a, **k: remember_calls.append(a)), \
                mock.patch.object(gpu, "_probe_map", return_value={}), \
                mock.patch.object(gpu, "_save_cache") as save:
            choice = gpu._pick_and_probe([adapter], "auto")
        self.assertFalse(choice.use_gpu)
        self.assertEqual(choice.reason, "probe_unavailable")
        self.assertEqual(parent_calls, [], "默认 auto 不得在父进程 probe_dml")
        self.assertEqual(remember_calls, [], "None 不是失败结论，不得永久写入探测缓存")
        self.assertEqual(isolated_calls, [1])
        save.assert_not_called()

    def test_inspect_none_unknown_not_remembered_and_retries(self):
        adapter = _adapter(1)
        isolated = []
        parent = []
        remembered = []
        with mock.patch.object(gpu, "list_adapters", return_value=[adapter]), \
                mock.patch.object(gpu, "recommend", return_value=adapter), \
                mock.patch.object(gpu, "_read_settings", return_value={
                    gpu.KEY_ENABLED: "True", gpu.KEY_DEVICE: "auto",
                    gpu.KEY_LOW_MEMORY: "False"}), \
                mock.patch.object(gpu, "fingerprint", return_value="fp_test"), \
                mock.patch.object(gpu, "_probe_map", return_value={}), \
                mock.patch.object(gpu, "probe_dml_isolated",
                                  side_effect=lambda i, **k: isolated.append(i) or None), \
                mock.patch.object(gpu, "probe_dml", side_effect=lambda i, **k: parent.append(i) or False), \
                mock.patch.object(gpu, "_ocr_worker_explicit_off", return_value=False), \
                mock.patch.object(gpu, "_remember_probe", side_effect=lambda *a, **k: remembered.append(a)), \
                mock.patch.object(gpu, "_record_probe") as rec, \
                mock.patch.object(gpu, "resolve_ocr_device",
                                  return_value=gpu._cpu_choice("unprobed")):
            first = gpu.inspect_adapters(probe=True)
            second = gpu.inspect_adapters(probe=True)
        self.assertEqual(parent, [])
        self.assertEqual(remembered, [])
        rec.assert_not_called()
        self.assertEqual(isolated, [1, 1], "未知结论不落失败缓存，下次仍可重探")
        self.assertIsNone(first["adapters"][0]["dml"])
        self.assertIsNone(second["adapters"][0]["dml"])

    def test_failure_probe_ttl_and_success_not_expire(self):
        now = time.time()
        records = {
            "0": {"ok": False, "at": now - 10},
            "1": {"ok": True, "at": now - 1e9},
            "2": {"ok": False, "at": now - gpu.PROBE_FAILURE_TTL_SECONDS - 1},
        }
        filtered = gpu._filter_probe_records(records)
        self.assertIn("0", filtered)
        self.assertIn("1", filtered, "成功探测结论不过期")
        self.assertNotIn("2", filtered, "失败结论超过 TTL 自动重探")

    def test_fingerprint_driver_change_and_old_cache_schema_invalidated(self):
        adapters = [_adapter(0)]
        with mock.patch.object(gpu, "_driver_fingerprint", return_value="driver-A"):
            fp_a = gpu.fingerprint(adapters, "auto")
        with mock.patch.object(gpu, "_driver_fingerprint", return_value="driver-B"):
            fp_b = gpu.fingerprint(adapters, "auto")
        self.assertNotEqual(fp_a, fp_b, "驱动版本变化必须改变 fingerprint")
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "ocr_devices.json"
            old_payload = {
                "fingerprint": fp_b, "at": time.time(),
                "choice": {"use_gpu": True, "index": 0, "name": "GPU",
                           "kind": "discrete", "reason": "auto"},
                "dml_probe": {"0": {"ok": True, "at": time.time()}},
            }
            cache.write_text(json.dumps(old_payload), encoding="utf-8")
            with mock.patch.object(gpu, "_cache_file", return_value=cache), \
                    mock.patch.object(gpu, "_driver_fingerprint", return_value="driver-B"):
                self.assertIsNone(gpu._load_cache(fp_b),
                                  "旧版无驱动/缓存 schema 必须视为不兼容失效")
                self.assertEqual(gpu._load_probe_map(fp_b), {})

    def test_actual_port_cpu_providers_feed_back_to_shared_status(self):
        from backend.core.legacy import OnnxOcr as ocr_mod
        from backend.runtime.gpu_adapters import OcrDeviceChoice

        class _Session:
            def get_providers(self):
                return ["CPUExecutionProvider"]

        class _Engine:
            def __init__(self, **kwargs):
                self.det_onnx_session = _Session()

        requested = OcrDeviceChoice(True, 0, "GPU0", gpu.KIND_DISCRETE, "auto")
        with mock.patch.object(ocr_mod, "_resolve_device_choice", return_value=requested), \
                mock.patch.object(ocr_mod, "ONNXPaddleOcr", _Engine), \
                mock.patch.object(ocr_mod, "_shared_onnx_ocr", None), \
                mock.patch.object(ocr_mod, "_shared_device_choice", None):
            engine = ocr_mod.get_shared_onnx_ocr()
            status = ocr_mod.get_ocr_device_status()
            self.assertEqual(engine.actual_providers, ["CPUExecutionProvider"])
            self.assertTrue(engine._cpu_fallback)
            self.assertFalse(status["choice"]["use_gpu"],
                             "ORT session 回落 CPU 时共享状态不能仍显示 GPU 成功")
            self.assertEqual(status["choice"]["reason"], "ort_cpu_fallback")
            self.assertEqual(status["providers"], ["CPUExecutionProvider"])
        ocr_mod.reset_shared_onnx_ocr()

    def test_gpu_session_build_failure_falls_back_cpu_and_logs_status(self):
        from backend.core.legacy import OnnxOcr as ocr_mod
        from backend.runtime.gpu_adapters import OcrDeviceChoice
        requested = OcrDeviceChoice(True, 0, "GPU0", gpu.KIND_DISCRETE, "auto")
        builds = []

        class _Engine:
            def __init__(self, **kwargs):
                builds.append(kwargs)
                if kwargs.get("use_gpu"):
                    raise RuntimeError("DML init boom")
                self.rec_onnx_session = SimpleNamespace(
                    get_providers=lambda: ["CPUExecutionProvider"])

        with mock.patch.object(ocr_mod, "_resolve_device_choice", return_value=requested), \
                mock.patch.object(ocr_mod, "ONNXPaddleOcr", _Engine), \
                mock.patch.object(ocr_mod, "_shared_onnx_ocr", None), \
                mock.patch.object(ocr_mod, "_shared_device_choice", None):
            engine = ocr_mod.get_shared_onnx_ocr()
            status = ocr_mod.get_ocr_device_status()
            self.assertEqual(len(builds), 2)
            self.assertFalse(builds[0].get("use_gpu") is False)
            self.assertFalse(builds[1].get("use_gpu"))
            self.assertFalse(status["choice"]["use_gpu"])
            self.assertEqual(status["choice"]["reason"], "session_build_failed")
            self.assertTrue(engine._cpu_fallback)
        ocr_mod.reset_shared_onnx_ocr()


class SummaryAndPathsTest(unittest.TestCase):
    def test_deps_summary_honors_ocr_accel_disabled_and_settings(self):
        from backend.api.utils import deps
        adapter = _adapter(1)

        def summary_with(enabled, device="auto", low="False"):
            values = {
                gpu.KEY_ENABLED: enabled, gpu.KEY_DEVICE: device,
                gpu.KEY_LOW_MEMORY: low,
            }
            with mock.patch.object(deps, "_read_ocr_setting",
                                   side_effect=lambda key, default="": values.get(key, default)), \
                    mock.patch.object(gpu, "list_adapters", return_value=[adapter]), \
                    mock.patch.object(gpu, "recommend", return_value=adapter):
                return deps._ocr_device_summary()

        off = summary_with("False")
        self.assertFalse(off["predicted"]["use_gpu"],
                         "OCR加速=False 时 predicted 不得再报 GPU")
        self.assertEqual(off["predicted"]["reason"], "disabled_by_setting")
        auto = summary_with("True")
        self.assertTrue(auto["predicted"]["use_gpu"])
        self.assertEqual(auto["predicted"]["index"], 1)
        low = summary_with("True", low="True")
        self.assertFalse(low["predicted"]["use_gpu"])
        self.assertEqual(low["predicted"]["reason"], "low_memory")

    def test_schema_hint_and_generated_ui_match_new_semantics(self):
        from backend.core import config_schema as cs
        from ui.views import settings_schema_generated as gen
        hint = cs.SETTING_SCHEMA["OCR子进程"].hint
        self.assertIn("auto=使用隔离子进程", hint)
        self.assertIn("on=强制使用隔离子进程", hint)
        self.assertIn("off=进程内引擎", hint)
        self.assertEqual(gen.HINTS["OCR子进程"], hint)

    def test_worker_paths_use_app_paths_app_root(self):
        from backend.runtime import worker_launch, gpu_probe_client
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"XUAN_APP_DIR": td}):
                self.assertEqual(worker_launch.project_root(), str(Path(td)))
                self.assertEqual(gpu_probe_client._project_root(), Path(td))
                cmd = worker_launch.worker_argv("py.exe", ["--mode=probe"])
        self.assertIn(repr(str(Path(td))), cmd[2])

    def test_p6_modules_have_no_direct_subprocess_calls(self):
        for rel in ("backend/runtime/gpu_probe_client.py",
                    "backend/runtime/ocr_worker_client.py",
                    "backend/runtime/worker_launch.py"):
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            bad = []
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                if (isinstance(fn, ast.Attribute)
                        and isinstance(fn.value, ast.Name)
                        and fn.value.id == "subprocess"
                        and fn.attr in ("run", "Popen", "call", "check_output",
                                        "check_call")):
                    bad.append((rel, node.lineno, fn.attr))
            self.assertEqual(bad, [], f"{rel} 仍直接调用 subprocess: {bad}")

    def test_packaged_ocr_script_uses_v18_runtime_layout(self):
        src = (ROOT / "scripts" / "verify_packaged_ocr_worker.py").read_text(encoding="utf-8")
        self.assertIn('"runtime" / "python.exe"', src)
        self.assertIn("app/versions", src)
        self.assertIn("--mode=serve", src)
        build_src = (ROOT / "build" / "build_release.py").read_text(encoding="utf-8")
        self.assertIn("verify_packaged_ocr_worker.py", build_src)
        self.assertIn("step_verify_ocr", build_src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
