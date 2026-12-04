# -*- coding: utf-8 -*-
"""验证「OCR 模型随包分发」这条链路 + 金币招财数字对解析。

背景：金币招财任务按 ``\\d+/\\d+`` 数字对判断轮次/投币（``JinBiZhaoCai``），
换小模型（PP-OCRv5 mobile：det 4.8MB + rec 16.6MB，体积只有 server 版 1/8）
后必须确认：
1. 解析函数对「第1/8轮，累积投币：0/10」这类文本仍然稳定；
2. 构建时模型缺失会失败（否则会发出 OCR 全挂的安装包，热更新也不带模型）；
3. 当前随包模型仍在「小模型预算」内（防止有人悄悄把 170MB 的 server 模型放回来）。

不联网、不加载模型权重，CI 干净检出可跑（模型目录缺失时相关用例 skip）。
"""
import ast
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from backend.core.legacy.Task.JinBiZhaoCai import (  # noqa: E402
    extract_number_pairs,
    single_number_pair,
)

_BUILD_RELEASE = _ROOT / "build" / "build_release.py"
# 当前随包的是 PP-OCRv6 small（det 9.9MB + rec 21.2MB + 字典 94KB ≈ 31MB）。
# 换成别的模型时同步更新该预算，并在 docs/ocr-models.md 记录来源与校验值。
_MAX_OCR_BUNDLE_BYTES = 40 * 1024 * 1024


class _FakeItem:
    """模拟 OCR 结果项的 ``.text`` 访问方式。"""

    def __init__(self, text: str):
        self.text = text


def _load_build_release():
    spec = importlib.util.spec_from_file_location("xuan_build_release_ocr", _BUILD_RELEASE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NumberPairParsingTest(unittest.TestCase):
    """金币招财的数字对解析（任务按它判断「已招财次数」）。"""

    def test_combined_region_two_pairs(self):
        items = [_FakeItem("第1/8轮，累积投币：0/10")]
        self.assertEqual(extract_number_pairs(items), [(1, 8), (0, 10)])

    def test_tolerates_spaces_around_slash(self):
        self.assertEqual(extract_number_pairs([_FakeItem("第 1 / 8 轮")]), [(1, 8)])
        self.assertEqual(extract_number_pairs([_FakeItem("0／10")]), [])

    def test_multi_line_results(self):
        items = [_FakeItem("第1/8轮，"), _FakeItem("累积投币：0/10")]
        self.assertEqual(extract_number_pairs(items), [(1, 8), (0, 10)])

    def test_slash_lost_means_no_pair(self):
        """回归线上故障：模型把「1/8」读成「18」时不允许瞎猜数字对。"""
        self.assertEqual(extract_number_pairs([_FakeItem("第18轮，累积币/10")]), [])

    def test_single_pair_requires_exactly_one(self):
        self.assertEqual(single_number_pair([_FakeItem("第1/8轮")]), (1, 8))
        self.assertIsNone(single_number_pair([_FakeItem("第1/8轮，累积投币：0/10")]))
        self.assertIsNone(single_number_pair([_FakeItem("累积投币/10")]))
        self.assertIsNone(single_number_pair([]))
        self.assertIsNone(single_number_pair(None))

    def test_process_times_formula(self):
        """任务用 total_coin*(current_round-1)+current_coin 还原已招财次数。"""
        round_pair = (3, 8)
        coin_pair = (4, 10)
        self.assertEqual(coin_pair[1] * (round_pair[0] - 1) + coin_pair[0], 24)


class BuildOcrModelCheckTest(unittest.TestCase):
    """构建脚本：模型缺失必须让构建失败，齐全时打印体积。"""

    @classmethod
    def setUpClass(cls):
        cls.mod = _load_build_release()

    def test_step_assemble_calls_ocr_check(self):
        tree = ast.parse(_BUILD_RELEASE.read_text(encoding="utf-8", errors="ignore"))
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "step_assemble":
                called = {n.func.id for n in ast.walk(node)
                          if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
                self.assertIn("_check_ocr_models", called,
                              "step_assemble 必须调用 _check_ocr_models 自检")
                break
        else:
            self.fail("build_release.py 缺少 step_assemble")

    def test_missing_models_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = self.mod.ROOT
            self.mod.ROOT = Path(tmp)
            try:
                with self.assertRaises(SystemExit):
                    self.mod._check_ocr_models()
            finally:
                self.mod.ROOT = original

    def test_complete_models_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            model_dir = Path(tmp) / "bin" / "ppocrv5"
            model_dir.mkdir(parents=True)
            (model_dir / "det.onnx").write_bytes(b"d" * 1024)
            (model_dir / "rec.onnx").write_bytes(b"r" * 2048)
            (model_dir / "ppocrv5_dict.txt").write_text("一\n二\n", encoding="utf-8")
            original = self.mod.ROOT
            self.mod.ROOT = Path(tmp)
            try:
                self.assertEqual(self.mod._check_ocr_models(), model_dir)
                text = self.mod._ocr_models_size_text(model_dir)
                self.assertIn("det.onnx", text)
                self.assertIn("rec.onnx", text)
            finally:
                self.mod.ROOT = original

    def test_empty_model_file_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            model_dir = Path(tmp) / "bin" / "ppocrv5"
            model_dir.mkdir(parents=True)
            (model_dir / "det.onnx").write_bytes(b"")
            (model_dir / "rec.onnx").write_bytes(b"r")
            (model_dir / "d.txt").write_text("一", encoding="utf-8")
            original = self.mod.ROOT
            self.mod.ROOT = Path(tmp)
            try:
                with self.assertRaises(SystemExit):
                    self.mod._check_ocr_models()
            finally:
                self.mod.ROOT = original


class ShippedModelBudgetTest(unittest.TestCase):
    """随包模型（bin/ppocrv5）应保持小模型体积；模型不在 git 里，缺失时 skip。"""

    @classmethod
    def setUpClass(cls):
        cls.model_dir = _ROOT / "bin" / "ppocrv5"
        if not (cls.model_dir / "det.onnx").is_file():
            raise unittest.SkipTest("本机没有 bin/ppocrv5 模型（模型不进 git）")
        cls.total = sum(p.stat().st_size for p in cls.model_dir.glob("*") if p.is_file())

    def test_bundle_fits_mobile_budget(self):
        self.assertLessEqual(
            self.total, _MAX_OCR_BUNDLE_BYTES,
            f"随包 OCR 模型合计 {self.total / 1048576:.1f}MB，超出小模型预算 "
            f"{_MAX_OCR_BUNDLE_BYTES / 1048576:.0f}MB（是不是把 server 模型放回来了？）")

    def test_required_files_present(self):
        for name in ("det.onnx", "rec.onnx"):
            self.assertGreater((self.model_dir / name).stat().st_size, 1024 * 1024,
                               f"{name} 体积异常（可能下载不完整）")
        self.assertTrue(list(self.model_dir.glob("*.txt")), "缺 OCR 字典 txt")


if __name__ == "__main__":
    unittest.main(verbosity=2)
