# -*- coding: utf-8 -*-
"""OCR 加速设备选择回归（2026-12-05）

背景（docs/optimization-plan-memory-ocr-adb.md §2）：`OnnxOcr` 过去固定传 `gpu_id=0`，
而 DirectML 的 `device_id` 是 **DXGI 枚举序**，0 通常是"接主显示/省电优先"的那块 ——
双显卡笔记本上一般就是核显；device_id 指到软件适配器时 onnxruntime 还会**静默回落 CPU**。
旧自检只看"包装里有没有 DmlExecutionProvider"，看不出选错设备。

本脚本（全部离线，不建真实 DirectML 会话、不写探测缓存）钉住：
1. 分类/推荐规则（独显 > 核显，虚拟/软件永不推荐）；
2. 设置解析（auto / cpu / 指定下标 / 低内存模式 / 关闭）；
3. 指定设备探测失败时回落 auto；没有可用适配器时回落 CPU；
4. `OnnxOcr` 真的把 `gpu_id` 透传给引擎，低内存模式走 CPU；
5. 共享单例的重建/状态上报，以及 `/api/utils/ocr-devices` 等端点已注册；
6. `DefaultSetting.ini` 里三个键齐全（老配置缺 key 时后端按默认值走）。
"""
import contextlib
import logging
import sys
import unittest
from pathlib import Path
from unittest import mock

logging.basicConfig(level=logging.CRITICAL)
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.runtime import gpu_adapters as gpu  # noqa: E402


def _adapter(index, vendor, vram_mb, name="GPU", flags=0):
    """构造带正确 kind 的适配器（与 list_adapters 一致：kind 由 classify 推导）。"""
    from dataclasses import replace
    base = gpu.GpuAdapter(
        index=index, name=name, vendor_id=vendor, device_id=0x1000 + index,
        dedicated_vram=vram_mb * 1024 * 1024, shared_system=8 * 1024 ** 3,
        flags=flags, kind=gpu.KIND_UNKNOWN)
    return replace(base, kind=gpu.classify(base))


class ClassifyTest(unittest.TestCase):

    def test_nvidia_with_vram_is_discrete(self):
        a = _adapter(1, gpu.VENDOR_NVIDIA, 10240, "NVIDIA GeForce RTX 3080")
        self.assertEqual(gpu.classify(a), gpu.KIND_DISCRETE)

    def test_intel_is_integrated(self):
        a = _adapter(0, gpu.VENDOR_INTEL, 128, "Intel UHD Graphics 630")
        self.assertEqual(gpu.classify(a), gpu.KIND_INTEGRATED)

    def test_amd_apu_small_vram_is_integrated(self):
        a = _adapter(0, gpu.VENDOR_AMD, 128, "AMD Radeon Graphics")
        self.assertEqual(gpu.classify(a), gpu.KIND_INTEGRATED)

    def test_microsoft_basic_render_is_software(self):
        # DXGI_ADAPTER_FLAG_SOFTWARE = 2（本机实测 device_id=4 就是它，DML 会静默回落 CPU）
        a = _adapter(4, gpu.VENDOR_MICROSOFT, 0, "Microsoft Basic Render Driver", flags=0x2)
        self.assertEqual(gpu.classify(a), gpu.KIND_SOFTWARE)

    def test_software_flag_wins_over_vendor(self):
        a = _adapter(2, gpu.VENDOR_NVIDIA, 8192, "NVIDIA", flags=0x2)
        self.assertEqual(gpu.classify(a), gpu.KIND_SOFTWARE)

    def test_virtual_display_adapters_are_virtual(self):
        for name in ("ToDesk Virtual Display Adapter", "GameViewer Virtual Display Adapter",
                     "MuMu Virtual Display Adapter", "Parsec Virtual Display"):
            with self.subTest(name=name):
                a = _adapter(3, gpu.VENDOR_NVIDIA, 4096, name)
                self.assertEqual(gpu.classify(a), gpu.KIND_VIRTUAL)


class RecommendTest(unittest.TestCase):

    def test_prefers_discrete_with_most_vram(self):
        adapters = [
            _adapter(0, gpu.VENDOR_INTEL, 128, "Intel UHD"),
            _adapter(1, gpu.VENDOR_NVIDIA, 8192, "RTX 3070"),
            _adapter(2, gpu.VENDOR_AMD, 12288, "RX 6800"),
        ]
        best = gpu.recommend(adapters)
        self.assertIsNotNone(best)
        self.assertEqual(best.index, 2, "应选显存最大的独显")

    def test_skips_software_and_virtual(self):
        adapters = [
            _adapter(0, gpu.VENDOR_MICROSOFT, 0, "Basic Render Driver", flags=0x2),
            _adapter(1, gpu.VENDOR_NVIDIA, 4096, "ToDesk Virtual Display Adapter"),
            _adapter(2, gpu.VENDOR_INTEL, 128, "Intel UHD"),
        ]
        best = gpu.recommend(adapters)
        self.assertIsNotNone(best)
        self.assertEqual(best.index, 2)

    def test_none_when_only_unusable(self):
        adapters = [
            _adapter(0, gpu.VENDOR_MICROSOFT, 0, "Basic Render Driver", flags=0x2),
            _adapter(1, gpu.VENDOR_NVIDIA, 4096, "MuMu Virtual Display Adapter"),
        ]
        self.assertIsNone(gpu.recommend(adapters))


class SettingsParseTest(unittest.TestCase):

    def test_normalize_device_pref(self):
        cases = {
            "": "auto", "AUTO": "auto", "自动": "auto", " 3 ": "3", "03": "3",
            "cpu": "cpu", "CPU": "cpu", "abc": "auto", "1.5": "auto",
        }
        for raw, expect in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(gpu.normalize_device_pref(raw), expect)

    def test_parse_bool(self):
        for raw in ("True", "true", "1", "yes", "on"):
            self.assertTrue(gpu.parse_bool(raw), raw)
        for raw in ("False", "false", "0", "no", "off"):
            self.assertFalse(gpu.parse_bool(raw), raw)
        self.assertTrue(gpu.parse_bool("", default=True))
        self.assertFalse(gpu.parse_bool("乱码", default=False))


class _ResolveBase(unittest.TestCase):
    """resolve_ocr_device 的公共打桩：不探测、不写缓存。"""

    ADAPTERS = [
        _adapter(0, gpu.VENDOR_INTEL, 128, "Intel UHD Graphics"),
        _adapter(1, gpu.VENDOR_NVIDIA, 10240, "NVIDIA GeForce RTX 3080"),
        _adapter(4, gpu.VENDOR_MICROSOFT, 0, "Microsoft Basic Render Driver", flags=0x2),
    ]

    def _resolve(self, settings, adapters=None, probe_ok=(True,)):
        adapters = self.ADAPTERS if adapters is None else adapters
        probe_calls = []
        parent_calls = []

        def _fake_probe(index, model_path=None):
            probe_calls.append(index)
            pos = len(probe_calls) - 1
            return probe_ok[pos] if pos < len(probe_ok) else probe_ok[-1]

        with mock.patch.object(gpu, "_read_settings", lambda: settings), \
                mock.patch.object(gpu, "list_adapters", lambda: list(adapters)), \
                mock.patch.object(gpu, "probe_dml", lambda index, **kw: parent_calls.append(index) or False), \
                mock.patch.object(gpu, "probe_dml_isolated", _fake_probe), \
                mock.patch.object(gpu, "_ocr_worker_explicit_off", lambda: False), \
                mock.patch.object(gpu, "_probe_map", lambda fp: {}), \
                mock.patch.object(gpu, "_remember_probe", lambda *a, **kw: None), \
                mock.patch.object(gpu, "_load_cache", lambda fp: None), \
                mock.patch.object(gpu, "_save_cache", lambda fp, ch: None):
            choice = gpu.resolve_ocr_device()
        self.assertEqual(parent_calls, [],
                         "auto/on 隔离探测失败不得回落父进程 probe_dml")
        return choice, probe_calls

    @staticmethod
    def _settings(pref="auto", enabled="True", low_mem="False"):
        return {gpu.KEY_ENABLED: enabled, gpu.KEY_DEVICE: pref,
                gpu.KEY_LOW_MEMORY: low_mem}


class ResolveTest(_ResolveBase):

    def test_auto_picks_discrete_not_index_zero(self):
        choice, calls = self._resolve(self._settings())
        self.assertTrue(choice.use_gpu)
        self.assertEqual(choice.index, 1, "auto 必须选独显（#1），而不是固定 0 的核显")
        self.assertEqual(choice.reason, "auto")
        self.assertEqual(calls[0], 1, "应先探测推荐项")

    def test_low_memory_forces_cpu(self):
        choice, calls = self._resolve(self._settings(low_mem="True"))
        self.assertFalse(choice.use_gpu)
        self.assertEqual(choice.reason, "low_memory")
        self.assertEqual(calls, [], "低内存模式不应探测 GPU")

    def test_disabled_forces_cpu(self):
        choice, calls = self._resolve(self._settings(enabled="False"))
        self.assertFalse(choice.use_gpu)
        self.assertEqual(choice.reason, "disabled_by_setting")
        self.assertEqual(calls, [])

    def test_user_cpu(self):
        choice, calls = self._resolve(self._settings(pref="cpu"))
        self.assertFalse(choice.use_gpu)
        self.assertEqual(choice.reason, "user_cpu")
        self.assertEqual(calls, [])

    def test_user_pick_honored(self):
        choice, calls = self._resolve(self._settings(pref="0"), probe_ok=(True,))
        self.assertTrue(choice.use_gpu)
        self.assertEqual(choice.index, 0)
        self.assertEqual(choice.reason, "user_pick")
        self.assertEqual(calls[0], 0)

    def test_invalid_pick_falls_back_to_auto(self):
        choice, calls = self._resolve(self._settings(pref="9"), probe_ok=(True,))
        self.assertTrue(choice.use_gpu)
        self.assertEqual(choice.index, 1, "指定的下标不存在时应回落到 auto（独显）")
        self.assertEqual(choice.reason, "auto")

    def test_probe_failure_falls_back(self):
        # #0 探测失败 → 继续试 #1
        choice, _ = self._resolve(self._settings(pref="0"), probe_ok=(False, True))
        self.assertTrue(choice.use_gpu)
        self.assertEqual(choice.index, 1)

    def test_all_probes_fail_goes_cpu(self):
        choice, _ = self._resolve(self._settings(), probe_ok=(False,))
        self.assertFalse(choice.use_gpu)
        self.assertEqual(choice.reason, "dml_probe_failed")

    def test_only_software_adapters_go_cpu(self):
        adapters = [_adapter(4, gpu.VENDOR_MICROSOFT, 0, "Basic Render", flags=0x2)]
        choice, calls = self._resolve(self._settings(), adapters=adapters)
        self.assertFalse(choice.use_gpu)
        self.assertEqual(choice.reason, "no_usable_adapter")
        self.assertEqual(calls, [], "软件适配器不应被探测")

    def test_enumerate_failure_keeps_old_behavior(self):
        choice, _ = self._resolve(self._settings(), adapters=[])
        self.assertTrue(choice.use_gpu)
        self.assertEqual(choice.index, 0, "枚举不到适配器时沿用 device_id=0（不比修复前差）")
        self.assertEqual(choice.reason, "enumerate_failed")


class OnnxOcrWiringTest(unittest.TestCase):
    """OnnxOcr 必须把 gpu_id 透传给引擎（旧实现永远 0）。"""

    def _build(self, **kwargs):
        import importlib

        module = importlib.import_module("backend.core.legacy.OnnxOcr")
        captured = {}

        class _FakeEngine:
            def __init__(self, **engine_kwargs):
                captured.update(engine_kwargs)

        with mock.patch.object(module, "ONNXPaddleOcr", _FakeEngine):
            engine = module.OnnxOcr(**kwargs)
        return engine, captured

    def test_gpu_id_passed_through(self):
        engine, captured = self._build(use_gpu=True, gpu_id=3)
        self.assertEqual(captured.get("gpu_id"), 3)
        self.assertTrue(captured.get("use_gpu"))
        self.assertEqual(engine.gpu_id, 3)

    def test_cpu_mode_has_no_gpu_id(self):
        _, captured = self._build(use_gpu=False)
        self.assertNotIn("gpu_id", captured)
        self.assertFalse(captured.get("use_gpu"))

    def test_signature_has_gpu_id(self):
        import inspect

        module = sys.modules.get("backend.core.legacy.OnnxOcr")
        if module is None:
            import importlib
            module = importlib.import_module("backend.core.legacy.OnnxOcr")
        params = inspect.signature(module.OnnxOcr.__init__).parameters
        self.assertIn("gpu_id", params)


class SharedEngineTest(unittest.TestCase):
    """共享单例：按解析结果建引擎、可重建、状态可上报。"""

    def setUp(self):
        import importlib
        self.module = importlib.import_module("backend.core.legacy.OnnxOcr")
        self.module.reset_shared_onnx_ocr()
        self.addCleanup(self.module.reset_shared_onnx_ocr)

    @contextlib.contextmanager
    def _install_fake_engine(self):
        built = []

        class _FakeOnnxOcr:
            def __init__(self, parent_logger=None, use_gpu=False, gpu_id=None):
                built.append({"use_gpu": use_gpu, "gpu_id": gpu_id})
                self.gpu_id = gpu_id

        with mock.patch.object(self.module, "OnnxOcr", _FakeOnnxOcr):
            yield built

    def test_uses_resolved_choice(self):
        choice = gpu.OcrDeviceChoice(True, 2, "RTX 3080", gpu.KIND_DISCRETE, "auto")
        with mock.patch.object(self.module, "_resolve_device_choice", lambda: choice):
            with self._install_fake_engine() as built:
                self.module.get_shared_onnx_ocr()
        self.assertEqual(built, [{"use_gpu": True, "gpu_id": 2}])
        status = self.module.get_ocr_device_status()
        self.assertTrue(status["engine_loaded"])
        self.assertEqual(status["choice"]["index"], 2)

    def test_resolve_failure_falls_back_to_cpu(self):
        def _boom():
            raise RuntimeError("枚举炸了")

        with mock.patch.object(self.module, "_resolve_device_choice", _boom):
            with self._install_fake_engine() as built:
                self.module.get_shared_onnx_ocr()
        self.assertEqual(len(built), 1)
        self.assertFalse(built[0]["use_gpu"], "解析失败必须回落 CPU，而不是阻断 OCR")

    def test_reset_drops_engine(self):
        choice = gpu.OcrDeviceChoice(False, None, "CPU", "cpu", "low_memory")
        with mock.patch.object(self.module, "_resolve_device_choice", lambda: choice):
            with self._install_fake_engine():
                self.module.get_shared_onnx_ocr()
        self.assertTrue(self.module.get_ocr_device_status()["engine_loaded"])
        self.module.reset_shared_onnx_ocr()
        status = self.module.get_ocr_device_status()
        self.assertFalse(status["engine_loaded"])
        self.assertIsNone(status["choice"])


class EndpointAndDefaultsTest(unittest.TestCase):

    def test_endpoints_registered(self):
        import backend.main as main_module
        paths = sorted(main_module.app.openapi()["paths"])
        self.assertIn("/api/utils/ocr-devices", paths)
        self.assertIn("/api/utils/ocr-engine/rebuild", paths)

    def test_inspect_adapters_shape(self):
        adapters = [_adapter(0, gpu.VENDOR_INTEL, 128, "Intel UHD"),
                    _adapter(1, gpu.VENDOR_NVIDIA, 10240, "RTX 3080")]
        # 必须打桩设置：真实 setting.ini 是**用户配置**（可能已经把 OCR 改成 cpu /
        # 开了低内存模式），用例不能依赖它，否则用户一改设置这里就红。
        settings = {gpu.KEY_ENABLED: "True", gpu.KEY_DEVICE: "auto",
                    gpu.KEY_LOW_MEMORY: "False"}
        isolated = mock.MagicMock(side_effect=lambda idx: idx == 1)
        # 隔离探测（A3）不依赖真实显卡/用户缓存；CI runner 无独显时
        # 也必须得到与离线规则一致的推荐结果，且不能写盘污染后续用例。
        with mock.patch.object(gpu, "_read_settings", lambda: settings), \
                mock.patch.object(gpu, "list_adapters", lambda: adapters), \
                mock.patch.object(gpu, "probe_dml_isolated", isolated), \
                mock.patch.object(gpu, "_load_probe_map", lambda fp: {}), \
                mock.patch.object(gpu, "_save_probe_map",
                                  lambda fp, probes: None), \
                mock.patch.dict(gpu._probe_mem, {}, clear=True), \
                mock.patch.object(gpu, "_load_cache", lambda fp: None), \
                mock.patch.object(gpu, "_save_cache", lambda fp, ch: None):
            info = gpu.inspect_adapters(probe=True)
        isolated.assert_called_once_with(1)
        self.assertEqual(info["recommended"], 1)
        self.assertEqual(len(info["adapters"]), 2)
        by_index = {a["index"]: a for a in info["adapters"]}
        self.assertTrue(by_index[1]["recommended"])
        # 只探测推荐项与用户指定项，其余为 None（避免逐块建 DirectML 设备）
        self.assertIsNone(by_index[0]["dml"])
        self.assertTrue(info["resolved"]["use_gpu"])

    def test_default_setting_has_ocr_device_keys(self):
        text = (_PROJECT_ROOT / "src" / "DefaultSetting.ini").read_text(encoding="utf-8")
        for key in (gpu.KEY_ENABLED, gpu.KEY_DEVICE, gpu.KEY_LOW_MEMORY):
            self.assertIn(f"{key} =", text, f"DefaultSetting.ini 缺少 {key}")

    def test_predict_base_still_uses_gpu_id(self):
        src = (_PROJECT_ROOT / "backend" / "core" / "legacy" / "OnnxOcr"
               / "predict_base.py").read_text(encoding="utf-8")
        self.assertIn('"device_id": gpu_id', src,
                      "device_id 必须来自参数，不能写死 0")

    def test_recognizer_refetches_shared_engine(self):
        src = (_PROJECT_ROOT / "backend" / "core" / "legacy" / "Recognizer.py").read_text(
            encoding="utf-8")
        self.assertNotIn("if self._onnx_ocr is None:", src,
                         "Recognizer 不能把旧引擎钉死（改设备后要能生效）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
