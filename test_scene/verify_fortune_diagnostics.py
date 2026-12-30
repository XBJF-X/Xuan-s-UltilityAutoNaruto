"""给两种离线诊断工具提供同一组虚拟 OCR 行，验证进度和通过率。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

with patch.dict(sys.modules, {
        "backend.core.legacy.OnnxOcr.onnx_paddleocr": SimpleNamespace(ONNXPaddleOcr=Mock)}):
    from scripts import ocr_model_bench as bench, ocr_task_check as check


class DiagnosticTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / "result.json"
        self.images = [self.root / "ok.png", self.root / "bad.png"]
        self.rows = [["投币：0/10", "第2/8轮"], ["投币：0/10", "第0/8轮"]]

    def test_task_check_uses_labels_and_rejects_invalid_round(self):
        for name in ("det.onnx", "rec.onnx", "dict.txt", "ok.png", "bad.png"):
            (self.root / name).touch()
        texts = [[check._Text(t, 0.9) for t in group] for group in self.rows]
        with patch.object(check, "_load_scene_areas", return_value={"已招财次数": ()}), \
                patch.object(check, "_read_image", return_value=True), \
                patch.object(check, "_recognize", side_effect=texts[::-1]):
            code = check.main(["--model-dir", str(self.root), "--images", str(self.root),
                               "--out", str(self.output)])
        self.assertEqual(code, 1)
        results = {i["image"]: i for i in json.loads(self.output.read_bytes())}
        self.assertEqual(results["ok.png"]["process_times"], 10)
        self.assertFalse(results["bad.png"]["ok"])

    def test_benchmark_rejects_two_pairs_with_invalid_round(self):
        args = SimpleNamespace(roi=["已招财次数=0,0,2,2"], digit_pair_check=True,
                               no_app_upscale=True, out=str(self.output))
        samples = [[{"text": t, "score": 0.9} for t in group] for group in self.rows]
        engine = SimpleNamespace(name="test", run=Mock(side_effect=samples))
        with patch.object(bench, "_read_image", return_value=True), \
                patch.object(bench, "_prepare_roi", return_value=(True, 1)):
            bench._run_roi_mode(args, self.images, [engine])
        self.assertEqual(json.loads(self.output.read_bytes())["summary"]["test"],
                         {"task_pass": 1, "images": 2, "rate": 0.5})


if __name__ == "__main__":
    unittest.main(verbosity=2)
