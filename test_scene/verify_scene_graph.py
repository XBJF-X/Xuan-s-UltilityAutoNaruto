# -*- coding: utf-8 -*-
"""回归：场景资源图（M7 S2.2b，对齐旧前端 ResourceGraph.vue）。

本脚本钉住：
* 力导向布局：旧前端参数（环形初始/种子 42/70 tick）、结果可复现、坐标有限；
* 画布：节点/边渲染、fitView、hitTest、选中高亮、双击进编辑器、拖拽节点、
  滚轮缩放 0.2~3、右键菜单信号；
* 页面：full+edges+transitions 并行加载、节点宽度公式、未实现跳转边标红、
  底图探测、新建场景节点、删除场景（有边刷新/无边本地移除）、连接/断开、
  右键菜单（复制名称/连接/断开/删除）、演示模式；
* 导航：顶栏→场景图→编辑器；编辑器/管理器返回场景图。
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt, Signal
    from PySide6.QtGui import QMouseEvent

    import PySide6.QtWidgets  # noqa: F401

    _HAS_QT = True
except Exception:                                   # pragma: no cover
    _HAS_QT = False


def _element(index: int, symbol: bool = False) -> dict:
    return {"id": f"el-{index}", "name": f"元素{index}", "symbol": symbol,
            "element_type": 0, "match_type": 0, "threshold": 0.8}


PAYLOAD = {
    "scenes": [
        {"id": "scene-a", "name": "主场景",
         "elements": [_element(1, symbol=True)]},
        {"id": "scene-b", "name": "任务集会所", "elements": []},
        {"id": "scene-c", "name": "忍界指引", "elements": []},
    ]
}
EDGES = [
    {"id": "edge-1", "source_scene_id": "scene-a", "target_scene_id": "scene-b"},
    {"id": "edge-2", "source_scene_id": "scene-b", "target_scene_id": "scene-c"},
]
TRANSITIONS = {"transitions": [{"source": "主场景", "target": "任务集会所"}]}


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class _FakeSignals(QObject):
    json_ready = Signal(str, object)
    bytes_ready = Signal(str, bytes)
    failed = Signal(str, str)


class _FakeHttp:
    def __init__(self):
        self.calls = []
        self._signals = _FakeSignals()

    @property
    def json_ready(self):
        return self._signals.json_ready

    @property
    def bytes_ready(self):
        return self._signals.bytes_ready

    @property
    def failed(self):
        return self._signals.failed

    def get(self, path, timeout=None):
        self.calls.append(("GET", path))

    def post(self, path, payload=None, timeout=None):
        self.calls.append(("POST", path, payload))

    def put(self, path, payload=None, timeout=None):
        self.calls.append(("PUT", path, payload))

    def delete(self, path, timeout=None):
        self.calls.append(("DELETE", path))

    def delete_body(self, path, payload=None, timeout=None):
        self.calls.append(("DELETE_BODY", path, payload))

    def post_file(self, path, file_path, field="file", timeout=None):
        self.calls.append(("POST_FILE", path, file_path))

    def get_bytes(self, path, timeout=None):
        self.calls.append(("BYTES", path))

    def emit_json(self, path, data):
        self._signals.json_ready.emit(path, data)

    def emit_bytes(self, path, data):
        self._signals.bytes_ready.emit(path, data)

    def emit_failed(self, path, message):
        self._signals.failed.emit(path, message)


def _writes(http, method):
    return [call for call in http.calls if call[0] == method]


def _mouse_event(event_type, x, y):
    point = QPointF(x, y)
    return QMouseEvent(event_type, point, point, Qt.MouseButton.LeftButton,
                       Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class ForceLayoutTest(unittest.TestCase):
    def _nodes(self):
        from ui.widgets.force_layout import node_height, node_width

        return {
            "a": {"id": "a", "name": "主场景", "width": node_width("主场景"),
                  "height": node_height(), "x": 0.0, "y": 0.0},
            "b": {"id": "b", "name": "任务集会所", "width": node_width("任务集会所"),
                  "height": node_height(), "x": 0.0, "y": 0.0},
            "c": {"id": "c", "name": "忍界指引", "width": node_width("忍界指引"),
                  "height": node_height(), "x": 0.0, "y": 0.0},
        }

    def test_node_width_formula(self):
        from ui.widgets.force_layout import node_width

        self.assertEqual(node_width("a"), 60.0, "短名取下限 60")
        self.assertEqual(node_width("主" * 30), 240.0, "长名取上限 240")
        self.assertAlmostEqual(node_width("主" * 10), 152.0, places=1)

    def test_layout_deterministic_and_finite(self):
        from ui.widgets.force_layout import run_force_layout

        nodes1 = self._nodes()
        nodes2 = self._nodes()
        edges = [{"source_scene_id": "a", "target_scene_id": "b"},
                 {"source_scene_id": "b", "target_scene_id": "c"}]
        run_force_layout(nodes1, edges)
        run_force_layout(nodes2, edges)
        for key in nodes1:
            self.assertTrue(abs(nodes1[key]["x"]) < 15000)
            self.assertTrue(abs(nodes1[key]["y"]) < 15000)
            self.assertAlmostEqual(nodes1[key]["x"], nodes2[key]["x"], places=3)
            self.assertAlmostEqual(nodes1[key]["y"], nodes2[key]["y"], places=3)

    def test_layout_spreads_nodes_apart(self):
        from ui.widgets.force_layout import run_force_layout

        nodes = self._nodes()
        run_force_layout(nodes, [])
        positions = [(node["x"], node["y"]) for node in nodes.values()]
        distances = []
        for i in range(len(positions)):
            for j in range(i + 1, len(positions)):
                distances.append(abs(positions[i][0] - positions[j][0])
                                 + abs(positions[i][1] - positions[j][1]))
        self.assertTrue(all(distance > 1.0 for distance in distances),
                        "节点不能堆在同一点")

    def test_empty_layout_is_noop(self):
        from ui.widgets.force_layout import run_force_layout

        nodes = {}
        run_force_layout(nodes, [])
        self.assertEqual(nodes, {})


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class SceneGraphCanvasTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _canvas(self):
        from ui.widgets.force_layout import node_height, node_width
        from ui.widgets.scene_graph_canvas import SceneGraphCanvas

        canvas = SceneGraphCanvas()
        canvas.resize(900, 600)
        self.addCleanup(canvas.deleteLater)
        nodes = {
            "a": {"id": "a", "name": "主场景", "x": 0.0, "y": 0.0,
                  "width": node_width("主场景"), "height": node_height(),
                  "hasBaseImage": True, "edges": []},
            "b": {"id": "b", "name": "任务集会所", "x": 300.0, "y": 120.0,
                  "width": node_width("任务集会所"), "height": node_height(),
                  "hasBaseImage": False, "edges": []},
        }
        edges = [{"source_scene_id": "a", "target_scene_id": "b",
                  "implemented": False}]
        canvas.set_data(nodes, edges)
        return canvas

    def _screen_of(self, canvas, scene_id):
        node = canvas.nodes()[scene_id]
        return (node["x"] * canvas.view_scale + canvas.view_tx,
                node["y"] * canvas.view_scale + canvas.view_ty)

    def test_fit_view_scales_and_centers(self):
        canvas = self._canvas()
        self.assertGreater(canvas.view_scale, 0)
        for scene_id in ("a", "b"):
            sx, sy = self._screen_of(canvas, scene_id)
            self.assertTrue(0 <= sx <= 900)
            self.assertTrue(0 <= sy <= 600)

    def test_hit_test(self):
        canvas = self._canvas()
        sx, sy = self._screen_of(canvas, "a")
        self.assertEqual(canvas.hit_test(sx, sy), "a")
        self.assertIsNone(canvas.hit_test(10, 10))

    def test_click_selects_node(self):
        canvas = self._canvas()
        received = []
        canvas.node_selected.connect(received.append)
        sx, sy = self._screen_of(canvas, "a")
        canvas.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, sx, sy))
        self.assertEqual(canvas.selected_id(), "a")
        self.assertEqual(received, ["a"])

    def test_double_click_opens_editor(self):
        canvas = self._canvas()
        received = []
        canvas.open_editor_requested.connect(received.append)
        sx, sy = self._screen_of(canvas, "b")
        canvas.mouseDoubleClickEvent(
            _mouse_event(QEvent.Type.MouseButtonDblClick, sx, sy))
        self.assertEqual(received, ["b"])

    def test_drag_moves_node(self):
        canvas = self._canvas()
        sx, sy = self._screen_of(canvas, "a")
        canvas.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, sx, sy))
        canvas.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, sx + 40, sy + 20))
        canvas.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease,
                                              sx + 40, sy + 20))
        self.assertGreater(canvas.nodes()["a"]["x"], 0)
        self.assertGreater(canvas.nodes()["a"]["y"], 0)

    def test_wheel_zoom_clamped(self):
        canvas = self._canvas()
        for _ in range(30):
            canvas.zoom_at(400, 300, 1.15)
        self.assertAlmostEqual(canvas.view_scale, 3.0, places=2)
        for _ in range(60):
            canvas.zoom_at(400, 300, 1 / 1.15)
        self.assertAlmostEqual(canvas.view_scale, 0.2, places=2)

    def test_render_does_not_crash(self):
        canvas = self._canvas()
        canvas.set_selected("a")
        canvas.grab()

    def test_right_click_emits_context_menu_signal(self):
        canvas = self._canvas()
        received = []
        canvas.context_menu_requested.connect(lambda sid, pos: received.append(sid))

        class _FakeContextEvent:
            def __init__(self, x, y):
                self._pos = QPoint(int(x), int(y))

            def pos(self):
                return self._pos

            def globalPos(self):  # noqa: N802 - Qt 命名
                return self._pos

            def accept(self):
                pass

            def ignore(self):
                pass

        sx, sy = self._screen_of(canvas, "a")
        canvas.contextMenuEvent(_FakeContextEvent(sx, sy))
        self.assertEqual(received, ["a"])


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class SceneGraphPageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _page(self, http=None):
        from ui.views.scene_graph import SceneGraphPage

        page = SceneGraphPage(http)
        page.resize(1100, 640)
        self.addCleanup(page.deleteLater)
        return page

    def _loaded(self):
        http = _FakeHttp()
        page = self._page(http)
        page.refresh()
        http.emit_json("/api/resource/full", PAYLOAD)
        http.emit_json("/api/resource/edges", {"edges": EDGES})
        http.emit_json("/api/resource/transitions", TRANSITIONS)
        return page, http

    # ---- 加载 ----
    def test_refresh_requests_three_endpoints(self):
        http = _FakeHttp()
        page = self._page(http)
        page.refresh()
        paths = [call[1] for call in http.calls if call[0] == "GET"]
        self.assertIn("/api/resource/full", paths)
        self.assertIn("/api/resource/edges", paths)
        self.assertIn("/api/resource/transitions", paths)

    def test_build_graph_nodes_and_status(self):
        page, _ = self._loaded()
        self.assertEqual(len(page._nodes), 3)
        self.assertIn("3 个场景", page.status_label.text())
        self.assertIn("2 条边", page.status_label.text())
        self.assertEqual(page.canvas.nodes().keys(), page._nodes.keys())

    def test_node_width_and_symbol_flag(self):
        page, _ = self._loaded()
        self.assertAlmostEqual(page._nodes["scene-a"]["width"],
                               max(60.0, min(240.0, len("主场景") * 14 + 12)), places=1)
        self.assertTrue(page._nodes["scene-a"]["hasSymbol"])

    def test_implemented_transition_flag(self):
        page, _ = self._loaded()
        by_pair = {(edge["source_scene_id"], edge["target_scene_id"]): edge
                   for edge in page._edges}
        self.assertTrue(by_pair[("scene-a", "scene-b")]["implemented"])
        self.assertFalse(by_pair[("scene-b", "scene-c")]["implemented"],
                         "TransitionManager 里没有的边必须标红")

    def test_base_image_probe(self):
        page, http = self._loaded()
        probes = [call[1] for call in http.calls if call[0] == "BYTES"]
        self.assertEqual(len(probes), 3, "每个场景探测一次底图")
        http.emit_bytes("/api/resource/scenes/scene-a/base_image", b"png")
        self.assertTrue(page._nodes["scene-a"]["hasBaseImage"])
        http.emit_failed("/api/resource/scenes/scene-b/base_image", "404")
        self.assertFalse(page._nodes["scene-b"]["hasBaseImage"])

    def test_transitions_failure_marks_all_missing(self):
        http = _FakeHttp()
        page = self._page(http)
        page.refresh()
        http.emit_json("/api/resource/full", PAYLOAD)
        http.emit_json("/api/resource/edges", {"edges": EDGES})
        http.emit_failed("/api/resource/transitions", "404")
        self.assertEqual(len(page._nodes), 3)
        self.assertFalse(any(edge["implemented"] for edge in page._edges))

    def test_demo_mode(self):
        page = self._page(None)
        page.refresh()
        self.assertEqual(len(page._nodes), 3)
        self.assertEqual(len(page._edges), 2)
        self.assertIn("演示模式", page.hint.text())

    # ---- 交互 ----
    def test_select_node_hint(self):
        page, _ = self._loaded()
        page.canvas.set_selected("scene-a")
        self.assertIn("已选中场景", page.hint.text())

    def test_open_editor_signal(self):
        page, _ = self._loaded()
        received = []
        page.open_editor.connect(lambda sid, name: received.append((sid, name)))
        page._on_open_editor("scene-b")
        self.assertEqual(received, [("scene-b", "任务集会所")])

    def test_copy_scene_name_to_clipboard(self):
        page, _ = self._loaded()
        page._on_copy_name("scene-b")
        self.assertEqual(QGuiApplicationCliboardText(), "任务集会所")

    def test_context_menu_structure(self):
        page, _ = self._loaded()
        menu = page.build_context_menu("scene-a")
        texts = [action.text() for action in menu.actions()]
        self.assertTrue(any("复制场景名称" in text for text in texts))
        self.assertIn("连接到场景", texts)
        self.assertIn("断开连接", texts)
        self.assertIn("删除场景", texts)
        connect_menu = next(action.menu() for action in menu.actions()
                            if action.text() == "连接到场景")
        # scene-a 已连接 scene-b，未连接 scene-c
        self.assertEqual([action.text() for action in connect_menu.actions()],
                         ["忍界指引"])

    def test_connect_and_disconnect(self):
        page, http = self._loaded()
        page._on_connect("scene-a", "scene-c")
        posts = _writes(http, "POST")
        self.assertEqual(posts[-1][1], "/api/resource/edges")
        self.assertEqual(posts[-1][2], {"source_scene_id": "scene-a",
                                        "target_scene_id": "scene-c"})
        page._on_disconnect("scene-a", "scene-b")
        deletes = _writes(http, "DELETE_BODY")
        self.assertEqual(deletes[-1][1], "/api/resource/edges")

    def test_connect_same_scene_blocked(self):
        page, http = self._loaded()
        page._on_connect("scene-a", "scene-a")
        self.assertEqual(_writes(http, "POST"), [])

    def test_edge_write_receipt_refreshes(self):
        page, http = self._loaded()
        http.emit_json("/api/resource/edges", {"ok": True})
        self.assertIn("跳转边已更新", page.hint.text())
        self.assertTrue(any(call[0] == "GET" and call[1] == "/api/resource/full"
                            for call in http.calls[2:]))

    # ---- 新建/删除 ----
    def test_create_scene_adds_node(self):
        from unittest.mock import patch

        page, http = self._loaded()
        with patch("ui.views.scene_graph.QInputDialog.getText",
                   return_value=("新场景", True)):
            page._on_create_scene()
        posts = _writes(http, "POST")
        self.assertEqual(posts[-1][1], "/api/resource/scenes")
        self.assertEqual(posts[-1][2], {"name": "新场景"})
        http.emit_json("/api/resource/scenes",
                       {"scene": {"id": "scene-new", "name": "新场景"}})
        self.assertIn("scene-new", page._nodes)
        self.assertIn("4 个场景", page.status_label.text())

    def test_delete_scene_with_edges_refreshes(self):
        from unittest.mock import patch

        from PySide6.QtWidgets import QMessageBox

        page, http = self._loaded()
        with patch("ui.views.scene_graph.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.Yes):
            page._on_delete_scene("scene-a")
        deletes = _writes(http, "DELETE")
        self.assertEqual(deletes[-1][1], "/api/resource/scenes/scene-a")
        http.calls.clear()
        http.emit_json("/api/resource/scenes/scene-a", {"ok": True})
        self.assertTrue(any(call[0] == "GET" and call[1] == "/api/resource/full"
                            for call in http.calls), "有边的场景删除后应全量刷新")

    def test_delete_scene_without_edges_removes_locally(self):
        from unittest.mock import patch

        from PySide6.QtWidgets import QMessageBox

        page, http = self._loaded()
        # 先删掉 scene-c 的边，制造无边场景（节点自身的 edges 也要清空）
        page._edges = [edge for edge in page._edges
                       if edge["source_scene_id"] != "scene-b"]
        page._nodes["scene-c"]["edges"] = []
        page.canvas.set_data(page._nodes, page._edges)
        page.canvas.set_selected("scene-c")
        with patch("ui.views.scene_graph.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.Yes):
            page._on_delete_scene("scene-c")
        http.emit_json("/api/resource/scenes/scene-c", {"ok": True})
        self.assertNotIn("scene-c", page._nodes)

    def test_demo_mode_writes_blocked(self):
        page = self._page(None)
        page.refresh()
        page._on_create_scene()
        page._on_connect("a", "b")
        self.assertIn("演示模式", page.hint.text())


def QGuiApplicationCliboardText() -> str:
    from PySide6.QtGui import QGuiApplication

    return QGuiApplication.clipboard().text()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class SceneGraphNavigationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _window(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        self.addCleanup(window.deleteLater)
        return window

    def test_topbar_opens_scene_graph(self):
        window = self._window()
        window.topbar.graph.emit()
        self.assertIs(window.stack.currentWidget(), window.scene_graph)
        self.assertEqual(len(window.scene_graph._nodes), 3, "演示模式加载示例图")

    def test_graph_double_click_opens_editor(self):
        window = self._window()
        window.open_scene_graph()
        window.scene_graph.open_editor.emit("demo-scene-1", "主场景")
        self.assertIs(window.stack.currentWidget(), window.scene_editor)
        self.assertIn("主场景", window.scene_editor.title.text())

    def test_editor_back_returns_graph(self):
        window = self._window()
        window.open_scene_editor("demo-scene-1", "主场景")
        window.scene_editor.back.emit()
        self.assertIs(window.stack.currentWidget(), window.scene_graph)

    def test_manager_back_returns_graph(self):
        window = self._window()
        window.open_resource()
        window.resource_page.back.emit()
        self.assertIs(window.stack.currentWidget(), window.scene_graph)

    def test_graph_back_returns_home(self):
        window = self._window()
        window.open_scene_graph()
        window.scene_graph.back.emit()
        self.assertIs(window.stack.currentWidget(), window._home)

    def test_graph_manager_button(self):
        window = self._window()
        window.open_scene_graph()
        window.scene_graph.open_manager.emit()
        self.assertIs(window.stack.currentWidget(), window.resource_page)


if __name__ == "__main__":
    unittest.main(verbosity=2)
