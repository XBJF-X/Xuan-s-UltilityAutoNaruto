# -*- coding: utf-8 -*-
"""回归：场景识别失败诊断 + 模板匹配热力图（2026-12-08 用户要求）。

覆盖：
* ``Recognizer.template_match_metrics``：最高相似度 / 阈值 / 命中 / 最高响应框；
* ``Recognizer.template_match_heatmap``：PNG 可解码、尺寸/响应区域正常；
* ``Recognizer.scene_failure_details``：无标志、模板低于阈值、SIFT/OCR 无热力图；
* API：``GET /scenes/{id}/match-heatmap/{element_id}`` 返回 PNG、非标志/非 IMG/非模板 400；
* API：``POST /scenes/{id}/match`` 失败时附带 failure（成功不带）。
"""
from __future__ import annotations

import logging
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cv2
import numpy as np

from backend.core.enums import ElementType, MatchType


def _recognizer():
    """不构建 SceneGraph 的纯算法实例（本文件只测模板匹配/诊断）。"""
    from backend.core.legacy.Recognizer import Recognizer

    instance = Recognizer.__new__(Recognizer)
    instance.logger = logging.getLogger("test.match_heatmap")
    instance.enable_debug_log = False
    return instance


def _fake_element(image: np.ndarray, *, threshold: float = 0.8,
                  match_type: MatchType = MatchType.TEMPLATE,
                  element_type: ElementType = ElementType.IMG,
                  symbol: bool = True,
                  roi: tuple[int, int, int, int] | None = None):
    h, w = image.shape[:2]
    roi_x, roi_y, roi_w, roi_h = roi or (0, 0, w, h)
    return types.SimpleNamespace(
        id="el-1", name="返回", gray=cv2.cvtColor(image, cv2.COLOR_BGR2GRAY),
        mask=np.full((h, w), 255, np.uint8),
        roi_x=roi_x, roi_y=roi_y, roi_width=roi_w,
        roi_height=roi_h, threshold=threshold,
        type=element_type, match_type=match_type, symbol=symbol,
    )


def _scene_and_template():
    rng = np.random.default_rng(7)
    scene = (rng.random((240, 320, 3)) * 255).astype(np.uint8)
    # 模板从底图裁出 → TM_CCOEFF_NORMED 最大值应接近 1.0
    template = scene[60:100, 80:150].copy()
    return scene, template


class TemplateHeatmapTest(unittest.TestCase):

    def test_metrics_perfect_match(self):
        scene, template = _scene_and_template()
        element = _fake_element(template, roi=(0, 0, scene.shape[1], scene.shape[0]))
        metrics = _recognizer().template_match_metrics(element, scene)
        self.assertGreaterEqual(metrics["max_val"], 0.99)
        self.assertTrue(metrics["hit"])
        self.assertEqual(len(metrics["best_box"]), 4)
        self.assertEqual(metrics["roi"][2:], [element.roi_width, element.roi_height])

    def test_metrics_below_threshold(self):
        scene, template = _scene_and_template()
        element = _fake_element(template, threshold=1.1,
                                roi=(0, 0, scene.shape[1], scene.shape[0]))  # 阈值 >1 必不命中
        metrics = _recognizer().template_match_metrics(element, scene)
        self.assertFalse(metrics["hit"])
        self.assertLess(metrics["max_val"], 1.1)
        self.assertIsNotNone(metrics["best_box"])

    def test_heatmap_png_decodable(self):
        scene, template = _scene_and_template()
        element = _fake_element(template, threshold=0.99,
                                roi=(0, 0, scene.shape[1], scene.shape[0]))
        png, metrics = _recognizer().template_match_heatmap(element, scene)
        self.assertIsNotNone(png)
        decoded = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded.shape[:2], (metrics["roi"][3], metrics["roi"][2]))
        # JET 色图：最高响应区域应是暖色（R 通道显著大于 B）；响应点对应模板左上角，
        # 因此不做单点断言，改为检查整张图确实存在暖色响应区。
        red_minus_blue = (decoded[:, :, 2].astype(int)
                          - decoded[:, :, 0].astype(int))
        self.assertGreater(int(red_minus_blue.max()), 15,
                           "热力图应存在明显暖色（高相似度）区域")

    def test_scene_failure_details_no_symbol(self):
        scene_img, _template = _scene_and_template()
        scene = types.SimpleNamespace(id="s1", name="主场景", elements=[])
        detail = _recognizer().scene_failure_details(scene, scene_img)
        self.assertEqual(detail["reason"], "no_symbol")
        self.assertEqual(detail["symbols"], [])

    def test_scene_failure_details_template_metrics(self):
        scene_img, template = _scene_and_template()
        element = _fake_element(template, threshold=1.1,
                                roi=(0, 0, scene_img.shape[1], scene_img.shape[0]))
        scene = types.SimpleNamespace(id="s1", name="主场景", elements=[element])
        detail = _recognizer().scene_failure_details(scene, scene_img)
        self.assertEqual(detail["reason"], "template_below_threshold")
        symbol = detail["symbols"][0]
        self.assertTrue(symbol["heatmap_available"])
        self.assertFalse(symbol["hit"])
        self.assertIsNotNone(symbol["max_score"])
        self.assertIsNotNone(symbol["roi"])
        self.assertIsNotNone(symbol["best_box"])

    def test_scene_failure_details_sift_and_ocr_no_heatmap(self):
        scene_img, template = _scene_and_template()
        sift = _fake_element(template, match_type=MatchType.SIFT)
        sift.symbol = False
        ocr = types.SimpleNamespace(
            id="el-2", name="体力", symbol=True,
            type=ElementType.OCR_AREA, match_type=MatchType.TEMPLATE,
            roi_x=0, roi_y=0, roi_width=50, roi_height=30,
            threshold=0.6)
        scene = types.SimpleNamespace(id="s1", name="主场景", elements=[sift, ocr])
        rec = _recognizer()
        with patch.object(rec, "_ocr_element_match", return_value=[]):
            detail = rec.scene_failure_details(scene, scene_img)
        self.assertEqual(len(detail["symbols"]), 1)
        symbol = detail["symbols"][0]
        self.assertFalse(symbol["heatmap_available"])
        self.assertIn("OCR", symbol["reason"])


class MissingImageSafetyTest(unittest.TestCase):
    """2026-12-08 现场：场景标志元素尚未上传图片时识别崩溃 → 调度器停止。

    ``Test`` 场景里把「3」勾成了标志但没选图片，识别扫描到它时
    ``AttributeError: 'Element' object has no attribute 'gray'``。这里钉住：
    缺图元素必须被当作"未命中/无法匹配"安全跳过，不能让整个调度器挂掉。
    """

    def _missing_gray_element(self):
        return types.SimpleNamespace(
            id="el-no-image", name="3", symbol=True,
            type=ElementType.IMG, match_type=MatchType.TEMPLATE,
            threshold=0.8, roi_x=0, roi_y=0, roi_width=100, roi_height=60,
        )

    def test_scene_match_returns_false_without_crash(self):
        scene_img, _template = _scene_and_template()
        element = self._missing_gray_element()
        scene = types.SimpleNamespace(name="Test", elements=[element])
        rec = _recognizer()
        self.assertFalse(rec.scene_match(scene_img, scene),
                         "缺图标志元素让该场景判定为不匹配，但不能抛异常")

    def test_template_match_returns_empty_and_metrics_explain(self):
        scene_img, _template = _scene_and_template()
        element = self._missing_gray_element()
        rec = _recognizer()
        self.assertEqual(rec.template_match(element, scene_img), [])
        self.assertEqual(rec.element_match(scene_img, element), [])
        metrics = rec.template_match_metrics(element, scene_img)
        self.assertIn("缺少图片", metrics["error"])
        png, _meta = rec.template_match_heatmap(element, scene_img)
        self.assertIsNone(png)

    def test_failure_details_marks_heatmap_unavailable(self):
        scene_img, _template = _scene_and_template()
        element = self._missing_gray_element()
        scene = types.SimpleNamespace(name="Test", elements=[element])
        detail = _recognizer().scene_failure_details(scene, scene_img)
        symbol = detail["symbols"][0]
        self.assertFalse(symbol["heatmap_available"])
        self.assertIn("缺少图片", symbol["reason"])


class MatchApiTest(unittest.TestCase):
    """直接调用路由函数（不启 uvicorn），钉住热力图/失败详情的接口契约。"""

    def setUp(self):
        from backend.api import resource as module

        self.module = module
        self.scene_img, template = _scene_and_template()
        self.template = template
        self.element = _fake_element(template, threshold=0.99,
                                     roi=(0, 0, self.scene_img.shape[1], self.scene_img.shape[0]))
        self.scene = types.SimpleNamespace(id="scene-a", name="主场景",
                                           elements=[self.element])
        self.db_scene = types.SimpleNamespace(id="scene-a", name="主场景")

    def _patched(self, recognizer):
        return (
            patch.object(self.module._db, "get_scene_by_id",
                         return_value=self.db_scene),
            patch.object(self.module, "_get_recognizer", return_value=recognizer),
            patch.object(self.module, "_find_scene_in_graph",
                         return_value=self.scene),
            patch.object(self.module, "_load_scene_image",
                         return_value=self.scene_img),
        )

    def test_heatmap_endpoint_returns_png(self):
        rec = _recognizer()
        patches = self._patched(rec)
        with patches[0], patches[1], patches[2], patches[3]:
            response = self.module.match_scene_heatmap("scene-a", "el-1")
        self.assertEqual(response.media_type, "image/png")
        decoded = cv2.imdecode(np.frombuffer(response.body, np.uint8),
                               cv2.IMREAD_COLOR)
        self.assertIsNotNone(decoded)

    def test_heatmap_rejects_non_symbol(self):
        from fastapi import HTTPException

        self.element.symbol = False
        rec = _recognizer()
        patches = self._patched(rec)
        with patches[0], patches[1], patches[2], patches[3]:
            with self.assertRaises(HTTPException) as ctx:
                self.module.match_scene_heatmap("scene-a", "el-1")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("标志元素", ctx.exception.detail)

    def test_heatmap_rejects_non_template(self):
        from fastapi import HTTPException

        self.element.match_type = MatchType.SIFT
        rec = _recognizer()
        patches = self._patched(rec)
        with patches[0], patches[1], patches[2], patches[3]:
            with self.assertRaises(HTTPException) as ctx:
                self.module.match_scene_heatmap("scene-a", "el-1")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_match_scene_failure_attaches_details(self):
        rec = _recognizer()
        rec.scene = lambda *_args, **_kwargs: "未知场景"
        rec.scene_failure_details = lambda *_args, **_kwargs: {
            "reason": "template_below_threshold",
            "symbols": [{"element_id": "el-1", "name": "返回",
                         "heatmap_available": True, "max_score": 0.4,
                         "threshold": 0.8, "roi": [0, 0, 10, 10]}],
        }
        patches = self._patched(rec)
        with patches[0], patches[1], patches[2], patches[3]:
            result = self.module.match_scene("scene-a")
        self.assertTrue(result["ok"])
        self.assertFalse(result["matched"])
        self.assertIn("failure", result)
        self.assertEqual(result["failure"]["reason"], "template_below_threshold")
        self.assertEqual(result["failure"]["recognized"], "未知场景")
        self.assertEqual(result["failure"]["symbols"][0]["element_id"], "el-1")

    def test_match_scene_success_has_no_failure(self):
        rec = _recognizer()
        rec.scene = lambda *_args, **_kwargs: self.scene
        patches = self._patched(rec)
        with patches[0], patches[1], patches[2], patches[3]:
            result = self.module.match_scene("scene-a")
        self.assertTrue(result["matched"])
        self.assertNotIn("failure", result)


if __name__ == "__main__":
    unittest.main(verbosity=2)
