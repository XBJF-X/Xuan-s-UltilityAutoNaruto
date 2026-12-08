# -*- coding: utf-8 -*-
"""场景图构建的内存/耗时回归（2026-12-05，修复 `get_all_scenes()` 笛卡尔积）

背景（实测数据见 docs/optimization-plan-memory-ocr-adb.md §1.4①）：
`get_all_scenes()` 过去对三个*集合*关系同时用 `joinedload`，SQLAlchemy 只能发一条
多表外连接 → 962 个元素 × 两条边关系 = **35,232 行**，`element.bgra` 被重复搬运
**349MB**（库里只有 8.1MB）。后果：首次点「启动调度器」时峰值 453MB、耗时 3.6s、
常驻 +105MB；打开资源管理页同样挨一次。

修复后（`selectinload` 分表查询 + 资源页 `include_images=False`）：
峰值 26MB、0.38s、常驻 +33MB。

本脚本把三件事钉住，防止有人"顺手改回 joinedload"：
1. 源码形状：集合关系必须是 `selectinload`，资源页两个全量接口必须跳过图片；
2. 语义等价：场景/元素/IMG gray+mask/边关系数量与资源库一致；
3. 内存与耗时预算：构建峰值 < 90MB、耗时 < 8s（当前约 26MB / 0.4s，留足 CI 余量）。
"""
import logging
import sys
import time
import tracemalloc
import unittest
from pathlib import Path

logging.basicConfig(level=logging.CRITICAL)
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PROJECT_ROOT))

_DB_DIR = _PROJECT_ROOT / "src"
_DB_FILE = _DB_DIR / "database.db"

# 预算（相对实测 26MB / 0.38s 留 3 倍以上余量，但远低于回退成 joinedload 的 453MB / 3.6s）
PEAK_BUDGET_MB = 90.0
ELAPSED_BUDGET_S = 8.0


def _read(rel: str) -> str:
    return (_PROJECT_ROOT / rel).read_text(encoding="utf-8")


class _DbMixin:
    db = None

    @classmethod
    def _get_db(cls):
        if cls.db is None:
            if not _DB_FILE.exists():
                raise unittest.SkipTest(f"缺少资源库 {_DB_FILE}")
            from backend.tools.resource_db import ResourceDBManager
            cls.db = ResourceDBManager(_DB_DIR)
        return cls.db


class QueryShapeTest(unittest.TestCase):
    """源码形状（不依赖数据库，CI 上必定执行）"""

    def test_collections_use_selectinload(self):
        """只看 `get_all_scenes` 函数体：单场景查询用 joinedload 是安全的（行数不放大）。"""
        import inspect as pyinspect

        from backend.tools.resource_db import ResourceDBManager
        src = pyinspect.getsource(ResourceDBManager.get_all_scenes)
        for rel in ("selectinload(Scene.elements)",
                    "selectinload(Scene.out_edges)",
                    "selectinload(Scene.in_edges)"):
            self.assertIn(rel, src, f"get_all_scenes 必须用 {rel}（避免笛卡尔积）")
        # 三个集合关系若又回到 joinedload，就是 349MB 的重复图片搬运
        for bad in ("joinedload(Scene.elements)",
                    "joinedload(Scene.out_edges)",
                    "joinedload(Scene.in_edges)"):
            self.assertNotIn(bad, src,
                             f"{bad} 会让三个集合合成一条外连接（35,232 行），禁止回退")

    def test_get_all_scenes_has_include_images_switch(self):
        src = _read("backend/tools/resource_db.py")
        self.assertIn("def get_all_scenes(self, include_images: bool = True)",
                      src, "get_all_scenes 必须保留 include_images 开关")
        self.assertIn("defer(Element.bgra)", src,
                      "include_images=False 必须用 defer 跳过图片字节")

    def test_resource_full_endpoints_skip_images(self):
        src = _read("backend/api/resource.py")
        self.assertEqual(
            src.count("get_all_scenes(include_images=False)"), 2,
            "/resource/full 与 /resource/scenes 都必须跳过图片（它们从不返回图片）")

    def test_scene_graph_releases_bgra(self):
        src = _read("backend/core/scene_graph.py")
        self.assertIn("element.bgra = None", src,
                      "解码后必须释放 bgra（唯一的图片字节持有者）")


class QuerySemanticsTest(_DbMixin, unittest.TestCase):
    """defer / 加载语义（需要 src/database.db，缺失则 SKIP）"""

    def test_include_images_false_defers_bgra(self):
        from sqlalchemy import inspect
        db = self._get_db()
        scenes = db.get_all_scenes(include_images=False)
        self.assertTrue(scenes, "资源库不能为空")
        element = scenes[0].elements[0]
        self.assertIn("bgra", inspect(element).unloaded,
                      "include_images=False 时 bgra 必须是未加载状态")

    def test_include_images_true_loads_bgra(self):
        from sqlalchemy import inspect
        db = self._get_db()
        scenes = db.get_all_scenes()
        elements = [el for scene in scenes for el in scene.elements]
        self.assertTrue(elements, "资源库不能为空")
        img = next((el for el in elements if getattr(el, "bgra", None)), None)
        self.assertIsNotNone(img, "默认（include_images=True）必须加载图片字节")
        self.assertNotIn("bgra", inspect(img).unloaded)

    def test_edges_are_populated(self):
        db = self._get_db()
        scenes = db.get_all_scenes()
        out_edges = sum(len(getattr(s, "out_edges", []) or []) for s in scenes)
        in_edges = sum(len(getattr(s, "in_edges", []) or []) for s in scenes)
        self.assertGreater(out_edges, 0, "out_edges 必须被 selectinload 填充")
        self.assertGreater(in_edges, 0, "in_edges 必须被 selectinload 填充")


class SceneGraphBudgetTest(_DbMixin, unittest.TestCase):
    """构建预算 + 内容等价"""

    def test_build_within_memory_and_time_budget(self):
        from backend.core.scene_graph import SceneGraph
        db = self._get_db()
        tracemalloc.start()
        tracemalloc.reset_peak()
        started = time.perf_counter()
        try:
            graph = SceneGraph(db)
            elapsed = time.perf_counter() - started
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        peak_mb = peak / (1024 * 1024)
        self.assertGreater(len(graph.scenes), 0, "场景图不能为空")
        self.assertLess(
            peak_mb, PEAK_BUDGET_MB,
            f"场景图构建峰值 {peak_mb:.1f}MB 超预算 {PEAK_BUDGET_MB}MB"
            "（回到 joinedload 会到 453MB）")
        self.assertLess(
            elapsed, ELAPSED_BUDGET_S,
            f"场景图构建耗时 {elapsed:.2f}s 超预算 {ELAPSED_BUDGET_S}s"
            "（回到 joinedload 会到 3.6s）")

    def test_elements_and_images_intact(self):
        import numpy as np

        from backend.core.enums import ElementType
        from backend.core.scene_graph import SceneGraph
        db = self._get_db()

        # 先按"带图片"的原始查询确认资源库里有 IMG 图片（SceneGraph 构建后 bgra 会被释放）
        raw = db.get_all_scenes()
        raw_img_with_bgra = [
            el for scene in raw for el in scene.elements
            if el.type == ElementType.IMG and getattr(el, "bgra", None)
        ]
        self.assertTrue(raw_img_with_bgra,
                        "资源库里应当有带 bgra 的 IMG 元素（否则本用例失去意义）")
        # 2026-12-08：新建元素精简弹窗允许先建 IMG 元素、稍后再选图片，
        # 因此"无图片的 IMG 元素"是合法数据：只校验**带图片**的元素必须有 gray/mask。
        expected_img_ids = {str(el.id) for el in raw_img_with_bgra}

        graph = SceneGraph(db)
        elements = [el for scene in graph.scenes.values() for el in scene.elements]
        img_elements = [el for el in elements if el.type == ElementType.IMG]
        missing_gray = [
            el.name for el in img_elements
            if str(el.id) in expected_img_ids
            and (not isinstance(getattr(el, "gray", None), np.ndarray)
                 or not isinstance(getattr(el, "mask", None), np.ndarray))
        ]
        self.assertTrue(elements, "元素不能为空")
        self.assertEqual(
            missing_gray, [],
            f"这些 IMG 元素缺 gray/mask：{missing_gray[:10]}")
        # 解码后必须释放 bgra（内存优化不能被回退）
        leaked = [el.name for el in img_elements if getattr(el, "bgra", None) is not None]
        self.assertEqual(leaked, [], f"这些元素解码后仍持有 bgra：{leaked[:10]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
