# -*- coding: utf-8 -*-
"""批 1 回归：UI 请求票据 / 场景图删除守卫 / 截图超限 WS 接线。

2026-12 架构审阅 A3：
- 场景图只按 path 子串猜回执，PUT 改名 / POST 换底图的 {"ok": true} 会被当删除；
- screenshot.limit 已映射成 screenshot_limit，但 Qt 端没有任何 handler 接线。
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from PySide6.QtWidgets import QApplication  # noqa: F401
    _HAS_QT = True
except Exception:
    _HAS_QT = False


def _node(sid: str) -> dict:
    return {
        "id": sid, "name": sid, "x": 0.0, "y": 0.0,
        "width": 120.0, "height": 40.0,
        "hasSymbol": False, "hasBaseImage": False, "edges": [],
    }


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 用例")
class SceneGraphDeleteGuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_rename_response_does_not_delete_selected_node(self):
        from ui.views.scene_graph import SceneGraphPage

        page = SceneGraphPage(http=None)
        try:
            page._nodes = {"s1": _node("s1")}
            page._selected_id = "s1"
            page._deleting_scene = ""
            # PUT 改名 / POST 换底图的成功回执：只有 ok，没有删除标记
            page._on_json("/api/resource/scenes/s1", {"ok": True})
            self.assertIn("s1", page._nodes, "改名/换底图回执不得误删节点")
        finally:
            page.close()
            page.deleteLater()

    def test_explicit_delete_response_removes_node(self):
        from ui.views.scene_graph import SceneGraphPage

        page = SceneGraphPage(http=None)
        try:
            page._nodes = {"s1": _node("s1")}
            page._selected_id = "s1"
            page._deleting_scene = "s1"
            page._on_json("/api/resource/scenes/s1", {"ok": True})
            self.assertNotIn("s1", page._nodes, "显式删除回执必须移除节点")
        finally:
            page.close()
            page.deleteLater()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 用例")
class HttpClientTagTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_tagged_json_signal_carries_tag(self):
        from PySide6.QtCore import QCoreApplication

        from ui.api.client import HttpClient

        class _Resp:
            content = b"{}"

            def raise_for_status(self):
                return None

            def json(self):
                return {"ok": True}

        http = HttpClient(port=1)
        seen = []
        http.json_tagged.connect(lambda path, tag, data: seen.append((path, tag, data)))
        with patch("requests.request", return_value=_Resp()):
            http.get("/api/x", tag="scene.delete")
            deadline = time.time() + 2.0
            while not seen and time.time() < deadline:
                QCoreApplication.processEvents()
                time.sleep(0.01)
        self.assertEqual(seen, [("/api/x", "scene.delete", {"ok": True})])
        http.deleteLater()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 用例")
class WsScreenshotLimitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_screenshot_limit_reaches_queue(self):
        from ui.app import MainWindow

        win = MainWindow(demo=True)
        try:
            win._show_next_limit = lambda: None
            win._on_parsed({"kind": "message", "message": {
                "type": "screenshot_limit",
                "config_id": "Config_1",
                "data": {"run_count": 10, "limit": 10},
            }})
            self.assertEqual(len(win._limit_queue), 1)
            self.assertEqual(win._limit_queue[0]["config_id"], "Config_1")
        finally:
            win.close()
            win.deleteLater()

    def test_unknown_ws_type_is_counted(self):
        from ui.app import MainWindow

        win = MainWindow(demo=True)
        try:
            win._on_parsed({"kind": "message", "message": {"type": "future.type"}})
            self.assertEqual(win._unknown_ws_types.get("future.type"), 1)
        finally:
            win.close()
            win.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
