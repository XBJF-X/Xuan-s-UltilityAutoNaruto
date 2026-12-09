# -*- coding: utf-8 -*-
"""回归：场景资源图轻量接口 `GET /api/resource/graph`（2026-12-08）。

背景（性能）：旧前端场景图每次要
* `GET /resource/full`（962 个元素全字段）
* `GET /resource/edges`、`GET /resource/transitions`
* 再对 200 个场景逐个 `GET /scenes/{id}/base_image` 只为判断"有没有底图"
  → 实测 199 张图共 608MB，后端 `get_scene_by_id` 295ms/次，是加载慢的第一主因。

新接口一次返回：场景 id/name/有标志/有底图 + 边 + 已实现跳转，**不读图片字节、不加载
元素字段**。本脚本钉住返回结构、底图判定（服务端 scandir）与旧接口兼容。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class ResourceGraphEndpointTest(unittest.TestCase):

    def setUp(self):
        from backend.api import resource as module

        self.module = module
        self.rows = {
            "scenes": [("scene-a", "主场景"), ("scene-b", "任务集会所"),
                       ("scene-c", "忍界指引")],
            "symbols": {"scene-a": True},
            "edges": [(1, "scene-a", "scene-b"), (2, "scene-b", "scene-c")],
        }

    def _call(self, rows=None):
        from backend.api import resource as module

        with patch.object(module._db, "get_scene_graph_rows",
                          return_value=rows if rows is not None else self.rows), \
                patch.object(module, "_implemented_transitions",
                             return_value=[{"source": "主场景", "target": "任务集会所"}]):
            return module.get_resource_graph()

    def test_payload_shape_has_no_element_fields(self):
        data = self._call()
        self.assertEqual(len(data["scenes"]), 3)
        self.assertEqual(len(data["edges"]), 2)
        self.assertEqual(len(data["transitions"]), 1)
        scene = data["scenes"][0]
        self.assertEqual(set(scene), {"id", "name", "hasSymbol", "hasBaseImage"},
                         "场景图接口不能带出元素字段（否则又变成 /full）")
        self.assertNotIn("elements", scene)
        edge = data["edges"][0]
        self.assertEqual(set(edge),
                         {"id", "source_scene_id", "target_scene_id", "kind"})
        self.assertEqual(edge["kind"], "nav")
        self.assertEqual(data["edges"][1]["kind"], "jump",
                         "没有 transition 的 DB 边是合法跳转边，不是错误")
        self.assertIn("learned_edges", data)

    def test_symbol_and_base_image_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "主场景.png").write_bytes(b"png")
            with patch.object(self.module, "_TEST_SCENE_DIR", tmp):
                data = self._call()
        flags = {scene["id"]: scene for scene in data["scenes"]}
        self.assertTrue(flags["scene-a"]["hasSymbol"])
        self.assertFalse(flags["scene-b"]["hasSymbol"])
        self.assertTrue(flags["scene-a"]["hasBaseImage"], "服务端应识别到 test_scene/主场景.png")
        self.assertFalse(flags["scene-b"]["hasBaseImage"])
        self.assertFalse(flags["scene-c"]["hasBaseImage"])

    def test_base_image_extensions_and_sanitizing(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "任务集会所.JPG").write_bytes(b"jpg")
            with patch.object(self.module, "_TEST_SCENE_DIR", tmp):
                data = self._call()
        flags = {scene["id"]: scene for scene in data["scenes"]}
        self.assertTrue(flags["scene-b"]["hasBaseImage"], "扩展名大小写不敏感")

    def test_missing_dir_is_tolerated(self):
        with patch.object(self.module, "_TEST_SCENE_DIR",
                          str(Path(tempfile.gettempdir()) / "_no_such_xuan_dir_")):
            data = self._call()
        self.assertEqual(len(data["scenes"]), 3)
        self.assertFalse(any(scene["hasBaseImage"] for scene in data["scenes"]))

    def test_empty_db_returns_empty_payload(self):
        data = self._call({"scenes": [], "symbols": {}, "edges": []})
        self.assertEqual(data, {"scenes": [], "edges": [], "transitions": [
            {"source": "主场景", "target": "任务集会所"}], "learned_edges": []})

    def test_route_registered(self):
        from backend.main import app

        paths = set(app.openapi().get("paths") or {})
        self.assertIn("/api/resource/graph", paths,
                      "OpenAPI 里必须能查到新接口（路由已注册）")


class SceneNameLookupTest(unittest.TestCase):
    """底图接口改用 get_scene_name_by_id（避免 joinedload，295ms → ~1ms）。"""

    def test_lookup_reads_real_db(self):
        import sqlite3

        from backend.tools.resource_db import ResourceDBManager

        db = ResourceDBManager()
        with sqlite3.connect(f"file:{ROOT / 'src' / 'database.db'}?mode=ro",
                             uri=True) as conn:
            row = conn.execute("SELECT id, name FROM scene LIMIT 1").fetchone()
        self.assertIsNotNone(row)
        scene_id, name = row
        self.assertEqual(db.get_scene_name_by_id(scene_id), name)

    def test_unknown_id_returns_none(self):
        from backend.tools.resource_db import ResourceDBManager

        self.assertIsNone(ResourceDBManager().get_scene_name_by_id("not-a-scene"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
