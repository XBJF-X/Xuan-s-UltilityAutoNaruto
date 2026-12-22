# -*- coding: utf-8 -*-
"""v0.18.1 内存优化 A 项回归：OCR 设备探测不再污染主进程（A1 跳过 / A2 缓存 / A3 子进程）。

纯离线：DXGI 枚举与 DML 探测全部打桩，不真的建会话。

覆盖：
1. A1：设置判定为 CPU（低内存模式 / 加速关 / 选 cpu）时，**一次探测都不做**；
2. A2：探测结论进内存 + 落盘（log/ocr_devices.json 同款结构），重启后仍复用；**不过期**；
3. A2：fingerprint 变化（换卡/换 pref/换 ORT）后缓存失效；
4. A3：子进程探测客户端对"超时 / 非零退出 / 输出不可解析 / 噪音输出"的处理（None vs True/False）；
5. A3：worker 的 --mode=probe 只往 stdout 输出一行 JSON。
"""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.runtime import gpu_adapters as gpu  # noqa: E402
from backend.runtime import gpu_probe_client as client  # noqa: E402
from backend.workers import ocr_worker  # noqa: E402


def _settings(low_memory="False", enabled="True", device="auto"):
    return {
        gpu.KEY_ENABLED: enabled,
        gpu.KEY_DEVICE: device,
        gpu.KEY_LOW_MEMORY: low_memory,
    }


class _Spy:
    def __init__(self, result=True):
        self.calls = []
        self.result = result

    def __call__(self, index, *a, **kw):
        self.calls.append(index)
        return self.result


class ProbeSkipTest(unittest.TestCase):
    """A1：CPU 模式一次都不探测。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "ocr_devices.json"
        self.iso = _Spy(True)
        self.inproc = _Spy(True)

    def tearDown(self):
        self.tmp.cleanup()
        gpu._probe_mem.clear()

    def _run(self, settings):
        with mock.patch.object(gpu, "_read_settings", return_value=settings), \
                mock.patch.object(gpu, "_cache_file", return_value=self.cache), \
                mock.patch.object(gpu, "probe_dml_isolated", self.iso), \
                mock.patch.object(gpu, "probe_dml", self.inproc):
            return gpu.inspect_adapters(probe=True)

    def test_low_memory_never_probes(self):
        info = self._run(_settings(low_memory="True"))
        self.assertEqual(self.iso.calls, [], "CPU 模式不得起探测子进程")
        self.assertEqual(self.inproc.calls, [], "CPU 模式不得进程内建会话")
        self.assertTrue(info["cpu_mode"])
        self.assertTrue(all(a["dml_skipped"] == "cpu_mode" for a in info["adapters"]))
        self.assertEqual(info["probes"], {})

    def test_accel_disabled_never_probes(self):
        info = self._run(_settings(enabled="False"))
        self.assertEqual(self.iso.calls + self.inproc.calls, [])
        self.assertTrue(info["cpu_mode"])

    def test_device_cpu_never_probes(self):
        info = self._run(_settings(device="cpu"))
        self.assertEqual(self.iso.calls + self.inproc.calls, [])
        self.assertTrue(info["cpu_mode"])


class ProbeCacheTest(unittest.TestCase):
    """A2：探测结论缓存（内存 + 落盘，永不过期）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "ocr_devices.json"
        self.iso = _Spy(True)
        gpu._probe_mem.clear()
        # 不依赖 CI runner 的 DXGI 适配器枚举结果：固定一张独显，保证 probe
        # targets 非空，测试只验证"一次探测 + 缓存/落盘"逻辑。
        self.adapter = gpu.GpuAdapter(
            index=0, name="Test GPU", vendor_id=0x10DE, device_id=1,
            dedicated_vram=1 << 30, shared_system=0, flags=0,
            kind=gpu.KIND_DISCRETE)
        self._patches = [
            mock.patch.object(gpu, "list_adapters", return_value=[self.adapter]),
            mock.patch.object(gpu, "recommend", return_value=self.adapter),
        ]
        for patch in self._patches:
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        self.tmp.cleanup()
        gpu._probe_mem.clear()

    def _run(self):
        with mock.patch.object(gpu, "_read_settings", return_value=_settings()), \
                mock.patch.object(gpu, "_cache_file", return_value=self.cache), \
                mock.patch.object(gpu, "probe_dml_isolated", self.iso):
            return gpu.inspect_adapters(probe=True)

    def test_probe_once_then_hit_memory_cache(self):
        first = self._run()
        second = self._run()
        self.assertEqual(len(self.iso.calls), 1, "同一进程内只探测一次")
        self.assertEqual(first["probes"], second["probes"])
        self.assertTrue(any(first["probes"].values()), "推荐项应为可用")

    def test_survives_restart_via_disk(self):
        self._run()
        self.assertTrue(self.cache.is_file(), "探测结论必须落盘")
        gpu._probe_mem.clear()          # 模拟进程重启
        self._run()
        self.assertEqual(len(self.iso.calls), 1, "重启后应直接命中落盘缓存")

    def test_probe_result_never_expires(self):
        self._run()
        data = json.loads(self.cache.read_text(encoding="utf-8"))
        data["at"] = 0.0                 # 很久以前（超过 7 天 TTL）
        data["choice"] = {"use_gpu": False}
        self.cache.write_text(json.dumps(data), encoding="utf-8")
        gpu._probe_mem.clear()
        self._run()
        self.assertEqual(len(self.iso.calls), 1, "探测结论不过期（只有换卡/重探才失效）")

    def test_fingerprint_change_invalidates(self):
        self._run()
        gpu._probe_mem.clear()
        # 换 pref → fingerprint 变化 → 必须重新探测
        with mock.patch.object(gpu, "_read_settings", return_value=_settings(device="1")), \
                mock.patch.object(gpu, "_cache_file", return_value=self.cache), \
                mock.patch.object(gpu, "probe_dml_isolated", self.iso), \
                mock.patch.object(gpu, "recommend", return_value=None):
            gpu.inspect_adapters(probe=True)
        self.assertEqual(len(self.iso.calls), 2, "指纹变化后必须重新探测")

    def test_clear_cache_drops_memory_and_disk(self):
        self._run()
        with mock.patch.object(gpu, "_cache_file", return_value=self.cache):
            gpu.clear_cache()
        self.assertEqual(gpu._probe_mem, {})
        self.assertFalse(self.cache.exists())


class ChoiceFromProbesTest(unittest.TestCase):
    def test_none_when_no_probe(self):
        self.assertIsNone(gpu._choice_from_probes([], "auto", {}))

    def test_gpu_when_probed_ok(self):
        adapters = gpu.list_adapters()
        if not adapters:
            self.skipTest("本机没有可枚举的 DXGI 适配器")
        best = gpu.recommend(adapters)
        if best is None:
            self.skipTest("本机只有虚拟/软件适配器，没有推荐 GPU")
        probes = {str(best.index): {"ok": True}}
        choice = gpu._choice_from_probes(adapters, "auto", probes)
        self.assertIsNotNone(choice)
        self.assertTrue(choice.use_gpu)

    def test_cpu_when_all_probes_failed(self):
        adapters = gpu.list_adapters()
        if not adapters:
            self.skipTest("本机没有可枚举的 DXGI 适配器")
        probes = {str(a.index): {"ok": False} for a in adapters}
        choice = gpu._choice_from_probes(adapters, "auto", probes)
        self.assertFalse(choice.use_gpu)
        self.assertEqual(choice.reason, "dml_probe_failed")

    def test_unprobed_choice_label(self):
        choice = gpu._cpu_choice("unprobed", "尚未探测")
        self.assertIn("未探测", choice.label())


class IsolatedClientTest(unittest.TestCase):
    """A3：子进程探测客户端的失败语义（None = 未探测，绝不冒充不可用）。"""

    def _fake_run(self, stdout=b"", returncode=0, exc=None):
        def run(*a, **kw):
            if exc is not None:
                raise exc
            return subprocess.CompletedProcess(args=a, returncode=returncode,
                                               stdout=stdout, stderr=b"")
        return run

    def test_ok_payload(self):
        payload = json.dumps({"dml": True, "providers": ["DmlExecutionProvider"]})
        with mock.patch.object(client.xp, "run_hidden", self._fake_run(payload.encode())):
            self.assertTrue(client.probe_dml_isolated(0))

    def test_dml_false_payload(self):
        payload = json.dumps({"dml": False, "providers": ["CPUExecutionProvider"]})
        with mock.patch.object(client.xp, "run_hidden", self._fake_run(payload.encode())):
            self.assertFalse(client.probe_dml_isolated(0))

    def test_noise_before_json(self):
        stdout = b"[Python Init] Model loaded\n" + json.dumps({"dml": True}).encode()
        with mock.patch.object(client.xp, "run_hidden", self._fake_run(stdout)):
            self.assertTrue(client.probe_dml_isolated(0), "应取最后一行 JSON")

    def test_timeout_returns_none(self):
        with mock.patch.object(client.xp, "run_hidden",
                               self._fake_run(exc=client.xp.subprocess.TimeoutExpired("x", 1))):
            self.assertIsNone(client.probe_dml_isolated(0))

    def test_nonzero_exit_returns_none(self):
        with mock.patch.object(client.xp, "run_hidden",
                               self._fake_run(b"boom", returncode=3)):
            self.assertIsNone(client.probe_dml_isolated(0))

    def test_garbage_output_returns_none(self):
        with mock.patch.object(client.xp, "run_hidden", self._fake_run(b"not json")):
            self.assertIsNone(client.probe_dml_isolated(0))

    def test_unattempted_payload_returns_none(self):
        payload = json.dumps({"dml": None, "attempted": False})
        with mock.patch.object(client.xp, "run_hidden", self._fake_run(payload.encode())):
            self.assertIsNone(client.probe_dml_isolated(0), "未尝试不能当不可用")


class WorkerProbeOutputTest(unittest.TestCase):
    """A3：worker 的 --mode=probe 只往 stdout 写一行 JSON。"""

    def test_prints_single_json_line(self):
        buf = io.StringIO()
        with mock.patch.object(gpu, "_probe_dml_session",
                               return_value=(True, ["DmlExecutionProvider", "CPUExecutionProvider"])), \
                mock.patch.object(sys, "stdout", buf):
            code = ocr_worker.main(["--mode=probe", "--index", "0"])
        self.assertEqual(code, 0)
        lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, "stdout 只允许一行 JSON")
        payload = json.loads(lines[0])
        self.assertTrue(payload["attempted"])
        self.assertTrue(payload["dml"])
        self.assertIn("DmlExecutionProvider", payload["providers"])

    def test_unattempted_when_model_missing(self):
        buf = io.StringIO()
        with mock.patch.object(gpu, "_probe_dml_session", return_value=(False, None)), \
                mock.patch.object(sys, "stdout", buf):
            ocr_worker.main(["--mode=probe"])
        payload = json.loads([ln for ln in buf.getvalue().splitlines() if ln.strip()][0])
        self.assertFalse(payload["attempted"])
        self.assertIsNone(payload["dml"])

    def test_serve_mode_not_implemented_yet(self):
        self.assertEqual(ocr_worker.main(["--mode=serve"]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
