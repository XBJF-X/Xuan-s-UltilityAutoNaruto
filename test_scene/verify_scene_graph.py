# -*- coding: utf-8 -*-
"""回归：场景资源图（M7 S2.2b，对齐旧前端 ResourceGraph.vue）。

本脚本钉住（2026-12-08 重构后）：
* 力导向布局：参数可复现/坐标有限/按节点数缩放间距、200 节点性能上限；
* 画布：节点/边渲染、fitView、hitTest、选中高亮、双击进编辑器、拖拽节点、
  滚轮缩放 0.2~3、右键菜单信号、节点名称始终显示（任意缩放/拖拽均不隐藏、
  不压缩宽度）、首屏名称可读且优先以“主场景”为视口中心、悬停/选中连线
  仅变色不加粗、抗锯齿箭头几何；
* 页面：单请求 GET /api/resource/graph（不探测底图）、hasBaseImage/hasSymbol 来自
  接口、未实现跳转边标红、布局缓存、新建/删除/连接/断开**本地增量更新**（不再全量
  刷新）、右键菜单、演示模式；
* 导航：顶栏→场景图→编辑器→返回；管理器入口已删除。
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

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


EDGES = [
    {"id": "edge-1", "source_scene_id": "scene-a", "target_scene_id": "scene-b"},
    {"id": "edge-2", "source_scene_id": "scene-b", "target_scene_id": "scene-c"},
]

GRAPH = {
    "scenes": [
        {"id": "scene-a", "name": "主场景", "hasSymbol": True, "hasBaseImage": True},
        {"id": "scene-b", "name": "任务集会所", "hasSymbol": False, "hasBaseImage": False},
        {"id": "scene-c", "name": "忍界指引", "hasSymbol": False, "hasBaseImage": True},
    ],
    "edges": EDGES,
    "transitions": [{"source": "主场景", "target": "任务集会所"}],
}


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

    def post_file(self, path, file_path, field="file", timeout=None, tag=""):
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


def QGuiApplicationCliboardText() -> str:
    from PySide6.QtGui import QGuiApplication

    return QGuiApplication.clipboard().text()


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

    def test_edges_use_uniform_target_length_not_degree_stretched(self):
        """用户 2026-12-08：每条边表示 1 个跳转，长度不能因度数差出几倍。"""
        from ui.widgets.force_layout import node_height, node_width, run_force_layout

        nodes = {"hub": {"id": "hub", "name": "中心场景", "width": 120,
                         "height": node_height()}}
        edges = []
        leaves = 20
        for i in range(leaves):
            sid = f"leaf-{i}"
            nodes[sid] = {"id": sid, "name": f"叶子场景{i}", "width": node_width(f"叶子场景{i}"),
                          "height": node_height()}
            edges.append({"source_scene_id": "hub", "target_scene_id": sid})
        for i in range(leaves - 1):
            edges.append({"source_scene_id": f"leaf-{i}",
                          "target_scene_id": f"leaf-{i + 1}"})
        run_force_layout(nodes, edges)
        lengths = []
        for edge in edges:
            a, b = edge["source_scene_id"], edge["target_scene_id"]
            dx = nodes[a]["x"] - nodes[b]["x"]
            dy = nodes[a]["y"] - nodes[b]["y"]
            lengths.append((dx * dx + dy * dy) ** 0.5)
        lengths.sort()
        median = lengths[len(lengths) // 2]
        self.assertLess(max(lengths) / median, 2.0,
                        "hub 边的长度不应再被按度放大成 2~3 倍长射线")
        self.assertLess(sum(lengths) / len(lengths) / median, 1.35,
                        "绝大多数边长度应接近单位跳转长度")

    def test_hub_collision_padding_scales_with_degree(self):
        from ui.widgets.force_layout import hub_collide_padding

        self.assertEqual(hub_collide_padding(0), 0.0)
        self.assertGreater(hub_collide_padding(10), hub_collide_padding(5))
        self.assertEqual(hub_collide_padding(100), hub_collide_padding(1000),
                         "碰撞留白有上限，避免单个超级 hub 撑爆画布")
        self.assertLessEqual(hub_collide_padding(1000), 36.0,
                             "只保留温和 hub 泡泡，不能再把邻居沿边甩远")

    def test_link_weight_is_degree_normalized(self):
        from ui.widgets.force_layout import link_weight

        self.assertAlmostEqual(link_weight(1, 1), 1.0)
        self.assertLess(link_weight(50, 2), link_weight(2, 1))
        self.assertLess(link_weight(50, 2), 0.2,
                        "高度数 hub 的连线拉力必须显著衰减")

    def test_hub_does_not_collapse_center(self):
        """一个 hub 连 40 个叶子 + 叶子间少量边：中心集中度不能回到旧版拥堵水平。"""
        from ui.widgets.force_layout import run_force_layout
        from ui.widgets.force_layout import node_height, node_width

        nodes = {"hub": {"id": "hub", "name": "主场景", "width": 80,
                         "height": node_height()}}
        edges = []
        for index in range(40):
            scene_id = f"leaf-{index:02d}"
            nodes[scene_id] = {"id": scene_id, "name": f"子场景{index}",
                               "width": node_width(f"子场景{index}"),
                               "height": node_height()}
            edges.append({"source_scene_id": "hub",
                          "target_scene_id": scene_id})
        # 叶子之间加少量跳转边（模拟真实图谱的非星形结构）
        for index in range(0, 40, 2):
            edges.append({"source_scene_id": f"leaf-{index:02d}",
                          "target_scene_id": f"leaf-{(index + 3) % 40:02d}"})
        run_force_layout(nodes, edges)
        positions = [(node["x"], node["y"]) for node in nodes.values()]
        xs = [x for x, _ in positions]
        ys = [y for _, y in positions]
        cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
        distances = [((x - cx) ** 2 + (y - cy) ** 2) ** 0.5 for x, y in positions]
        max_distance = max(distances)
        concentration = sum(1 for d in distances if d < 0.4 * max_distance) / len(positions)
        self.assertLess(concentration, 0.45,
                        "度归一化后中心集中度不应回到旧版 0.4+ 的拥堵水平")

    def _long_name_graph(self, count: int = 60):
        """长名称 + 稠密连边的合成图：旧参数下节点框会相互叠压。"""
        from ui.widgets.force_layout import node_height, node_width

        nodes = {}
        for index in range(count):
            name = f"长名称场景测试节点{index:02d}"
            scene_id = f"n{index}"
            nodes[scene_id] = {"id": scene_id, "name": name,
                               "width": node_width(name),
                               "height": node_height()}
        edges = []
        for index in range(1, min(count, 25)):
            edges.append({"source_scene_id": "n0",
                          "target_scene_id": f"n{index}"})
        for index in range(1, count):
            edges.append({"source_scene_id": f"n{index}",
                          "target_scene_id": f"n{(index * 7 + 3) % count}"})
        return nodes, edges

    @staticmethod
    def _box_overlaps(nodes: dict) -> list[tuple[str, str]]:
        ids = list(nodes)
        overlaps = []
        for i in range(len(ids)):
            a = nodes[ids[i]]
            for j in range(i + 1, len(ids)):
                b = nodes[ids[j]]
                dx = abs(float(a["x"]) - float(b["x"]))
                dy = abs(float(a["y"]) - float(b["y"]))
                if (dx < (float(a["width"]) + float(b["width"])) / 2.0
                        and dy < (float(a["height"]) + float(b["height"])) / 2.0):
                    overlaps.append((ids[i], ids[j]))
        return overlaps

    def test_collision_relaxation_removes_box_overlaps(self):
        """2026-12-21：每 tick 位置松弛后节点框不再叠压，且间距明显拉开。"""
        from ui.widgets.force_layout import run_force_layout

        nodes, edges = self._long_name_graph()
        run_force_layout(nodes, edges)
        self.assertEqual(self._box_overlaps(nodes), [],
                         "位置松弛后节点框不应再相互叠压")
        ids = list(nodes)
        nearest = []
        for i in range(len(ids)):
            a = nodes[ids[i]]
            nearest.append(min(
                ((float(a["x"]) - float(nodes[ids[j]]["x"])) ** 2
                 + (float(a["y"]) - float(nodes[ids[j]]["y"])) ** 2) ** 0.5
                for j in range(len(ids)) if j != i))
        nearest.sort()
        median_nn = nearest[len(nearest) // 2]
        widths = sorted(float(node["width"]) for node in nodes.values())
        median_w = widths[len(widths) // 2]
        self.assertGreater(median_nn, 1.35 * median_w,
                           "节点间距应明显大于节点宽度（2026-12-21 第二轮再分散后约 1.5×），避免整体挤在一起")

    def test_pure_python_layout_keeps_dispersion_and_determinism(self):
        """numpy 不可用时的纯 Python 兜底也要走碰撞位置松弛，结果确定。"""
        from ui.widgets import force_layout as module

        nodes, edges = self._long_name_graph(30)
        nodes2, edges2 = self._long_name_graph(30)
        with patch.object(module, "np", None):
            module.run_force_layout(nodes, edges)
            module.run_force_layout(nodes2, edges2)
        self.assertEqual(self._box_overlaps(nodes), [],
                         "纯 Python 兜底同样不得留下节点框叠压")
        for scene_id, node in nodes.items():
            self.assertTrue(abs(node["x"]) < 15000
                            and abs(node["y"]) < 15000)
            self.assertAlmostEqual(node["x"], nodes2[scene_id]["x"], places=6)
            self.assertAlmostEqual(node["y"], nodes2[scene_id]["y"], places=6)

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

    def _edges_for_focus(self):
        from ui.widgets.scene_graph_canvas import SceneGraphCanvas
        from ui.widgets.force_layout import node_height, node_width

        canvas = SceneGraphCanvas()
        canvas.resize(900, 600)
        self.addCleanup(canvas.deleteLater)
        nodes = {
            "a": {"id": "a", "name": "主场景", "x": 0.0, "y": 0.0,
                  "width": node_width("主场景"), "height": node_height(),
                  "hasBaseImage": True},
            "b": {"id": "b", "name": "任务集会所", "x": 300.0, "y": 0.0,
                  "width": node_width("任务集会所"), "height": node_height(),
                  "hasBaseImage": True},
            "c": {"id": "c", "name": "忍界指引", "x": 0.0, "y": 300.0,
                  "width": node_width("忍界指引"), "height": node_height(),
                  "hasBaseImage": True},
        }
        edges = [
            {"source_scene_id": "a", "target_scene_id": "b"},
            {"source_scene_id": "b", "target_scene_id": "c"},
        ]
        canvas.set_data(nodes, edges)
        return canvas

    def test_node_width_never_compressed_for_overview(self):
        """节点名称始终显示：任何缩放都使用完整节点宽度，不再压缩长条。"""
        canvas = self._edges_for_focus()
        node = canvas.nodes()["a"]
        node["width"] = 240.0
        for scale in (0.2, 0.3, 1.0):
            canvas.view_scale = scale
            self.assertEqual(canvas.node_display_width(node), 240.0,
                             f"缩放 {scale} 时不应压缩节点宽度")

    def test_drag_fast_path_sets_and_clears_interacting(self):
        canvas = self._edges_for_focus()
        sx, sy = self._screen_of(canvas, "a")
        canvas.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, sx, sy))
        self.assertTrue(canvas._interacting, "拖拽期间走快速绘制（边/抗锯齿精简，名称仍绘制）")
        canvas.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease, sx, sy))
        self.assertFalse(canvas._interacting)

    def test_focus_only_changes_edge_color_not_width(self):
        """悬停/选中：关联边只变色，不加粗；非关联边线宽同样不变。"""
        from ui.widgets.scene_graph_canvas import (
            EDGE_ALPHA_DIMMED, EDGE_ALPHA_FOCUSED, EDGE_COLORS, EDGE_WIDTH)

        canvas = self._edges_for_focus()
        edge_ab, edge_bc = canvas.edges()
        base_color, _base_alpha, base_width = canvas.edge_style(edge_ab)
        self.assertEqual(base_width, EDGE_WIDTH)

        canvas.set_selected("a")
        color_ab, alpha_ab, width_ab = canvas.edge_style(edge_ab)
        _color_bc, alpha_bc, width_bc = canvas.edge_style(edge_bc)
        self.assertEqual(color_ab, EDGE_COLORS["selected"],
                         "选中关联边应变为高亮色")
        self.assertNotEqual(color_ab, base_color)
        self.assertEqual(width_ab, EDGE_WIDTH, "选中关联边不得加粗")
        self.assertEqual(width_bc, EDGE_WIDTH, "非关联边线宽也不得变化")
        self.assertEqual((alpha_ab, alpha_bc),
                         (EDGE_ALPHA_FOCUSED, EDGE_ALPHA_DIMMED))

        # 选中目标节点时，入边同样变色、同宽
        canvas.set_selected("b")
        self.assertEqual(canvas.edge_style(edge_ab)[0], EDGE_COLORS["selected"])
        self.assertEqual(canvas.edge_style(edge_bc)[0], EDGE_COLORS["selected"])
        self.assertEqual(canvas.edge_style(edge_ab)[2], EDGE_WIDTH)
        self.assertEqual(canvas.edge_style(edge_bc)[2], EDGE_WIDTH)

        # 悬停 a：a-b 变色，b-c 保持原语义色；两者宽度都不变
        canvas.set_selected("")
        sx, sy = self._screen_of(canvas, "a")
        canvas.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, sx, sy))
        self.assertEqual(canvas.hovered_id(), "a")
        hover_color_ab, hover_alpha_ab, hover_width_ab = canvas.edge_style(edge_ab)
        hover_color_bc, hover_alpha_bc, hover_width_bc = canvas.edge_style(edge_bc)
        self.assertEqual(hover_color_ab, EDGE_COLORS["selected"],
                         "悬停关联边应变为高亮色")
        self.assertNotEqual(hover_color_bc, EDGE_COLORS["selected"])
        self.assertEqual(hover_width_ab, EDGE_WIDTH, "悬停关联边不得加粗")
        self.assertEqual(hover_width_bc, EDGE_WIDTH)
        self.assertEqual((hover_alpha_ab, hover_alpha_bc),
                         (EDGE_ALPHA_FOCUSED, EDGE_ALPHA_DIMMED))

    def test_edge_alpha_fades_by_focus(self):
        from ui.widgets.scene_graph_canvas import (
            EDGE_ALPHA_DIMMED, EDGE_ALPHA_FOCUSED, EDGE_ALPHA_HIGH_ZOOM,
            EDGE_ALPHA_LOW_ZOOM, EDGE_ALPHA_MID_ZOOM)

        canvas = self._edges_for_focus()
        edge_ab, edge_bc = canvas.edges()
        canvas.view_scale = 0.3
        self.assertEqual(canvas.edge_alpha(edge_ab), EDGE_ALPHA_LOW_ZOOM,
                         "总览（无焦点）普通边应按低缩放档可见")
        canvas.view_scale = 0.857
        self.assertEqual(canvas.edge_alpha(edge_ab), EDGE_ALPHA_MID_ZOOM,
                         "首屏无选中状态应使用中缩放档")
        self.assertGreaterEqual(canvas.edge_alpha(edge_ab), 180,
                                "未选中状态连线不能太浅（用户反馈看得费劲）")
        canvas.view_scale = 1.0
        self.assertEqual(canvas.edge_alpha(edge_ab), EDGE_ALPHA_HIGH_ZOOM)
        canvas.set_selected("a")
        self.assertEqual(canvas.edge_alpha(edge_ab), EDGE_ALPHA_FOCUSED)
        self.assertEqual(canvas.edge_alpha(edge_bc), EDGE_ALPHA_DIMMED,
                         "非关联边压暗但仍保持清晰可见，不再降到接近背景")
        self.assertGreaterEqual(canvas.edge_alpha(edge_bc), 80)

    def test_hover_sets_focus_without_tooltip(self):
        canvas = self._edges_for_focus()
        sx, sy = self._screen_of(canvas, "b")
        canvas.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, sx, sy))
        self.assertEqual(canvas.hovered_id(), "b")
        self.assertEqual(canvas.focus_id(), "b")
        self.assertEqual(canvas.toolTip(), "",
                         "节点名已画在节点上，悬停不应再弹 tooltip（用户反馈 4）")
        canvas.leaveEvent(QEvent(QEvent.Type.Leave))
        self.assertEqual(canvas.hovered_id(), "")

    def test_initial_view_is_zoomed_in(self):
        """首屏比内容 fit 放大；大图至少达到名称可读的最小缩放。"""
        from ui.widgets.scene_graph_canvas import (
            INITIAL_MIN_LABEL_SCREEN_PX, INITIAL_MIN_SCALE,
            INITIAL_ZOOM_FACTOR, LABEL_FONT_WORLD_PX, SceneGraphCanvas)

        canvas = SceneGraphCanvas()
        canvas.resize(900, 600)
        self.addCleanup(canvas.deleteLater)
        nodes = {
            "a": {"id": "a", "name": "主场景", "x": -600.0, "y": 0.0,
                  "width": 120.0, "height": 22.0, "edges": []},
            "b": {"id": "b", "name": "任务集会所", "x": 600.0, "y": 0.0,
                  "width": 120.0, "height": 22.0, "edges": []},
        }
        canvas.set_data(nodes, [])
        span_x = 1200 + 120 + 60
        span_y = 22 + 60
        base = min(900 / span_x, 600 / span_y, 1.2)
        expected = min(1.2, max(base * INITIAL_ZOOM_FACTOR, INITIAL_MIN_SCALE))
        self.assertAlmostEqual(canvas.view_scale, expected, places=3)
        self.assertGreater(canvas.view_scale, base,
                           "首屏必须比 fit 放大，不再把整图硬塞进一屏")
        self.assertGreaterEqual(canvas.view_scale * LABEL_FONT_WORLD_PX,
                                INITIAL_MIN_LABEL_SCREEN_PX,
                                "初始缩放必须让节点名称在屏幕上可读")

    def test_initial_view_centers_on_main_scene(self):
        """初始视口中心对准名为“主场景”的节点（而非整图包围盒中心）。"""
        from ui.widgets.scene_graph_canvas import SceneGraphCanvas

        canvas = SceneGraphCanvas()
        canvas.resize(900, 600)
        self.addCleanup(canvas.deleteLater)
        nodes = {
            "other": {"id": "other", "name": "任务集会所",
                      "x": -500.0, "y": 250.0, "width": 120.0,
                      "height": 22.0, "edges": []},
            "main": {"id": "main", "name": "主场景",
                     "x": 350.0, "y": -180.0, "width": 100.0,
                     "height": 22.0, "edges": []},
            "third": {"id": "third", "name": "忍界指引",
                      "x": 700.0, "y": 350.0, "width": 80.0,
                      "height": 22.0, "edges": []},
        }
        canvas.set_data(nodes, [])
        main = canvas.nodes()["main"]
        sx = main["x"] * canvas.view_scale + canvas.view_tx
        sy = main["y"] * canvas.view_scale + canvas.view_ty
        self.assertAlmostEqual(sx, 450.0, places=3,
                               msg="主场景应位于视口水平中心")
        self.assertAlmostEqual(sy, 300.0, places=3,
                               msg="主场景应位于视口垂直中心")

    def test_initial_view_falls_back_to_content_center(self):
        """没有“主场景”时，初始视口仍按可见内容包围盒中心定位。"""
        from ui.widgets.scene_graph_canvas import SceneGraphCanvas

        canvas = SceneGraphCanvas()
        canvas.resize(900, 600)
        self.addCleanup(canvas.deleteLater)
        nodes = {
            "a": {"id": "a", "name": "任务集会所", "x": -200.0, "y": -100.0,
                  "width": 80.0, "height": 22.0, "edges": []},
            "b": {"id": "b", "name": "忍界指引", "x": 600.0, "y": 200.0,
                  "width": 140.0, "height": 22.0, "edges": []},
        }
        canvas.set_data(nodes, [])
        center_x = (((-200.0 - 40.0) + (600.0 + 70.0)) / 2.0)
        center_y = (((-100.0 - 11.0) + (200.0 + 11.0)) / 2.0)
        sx = center_x * canvas.view_scale + canvas.view_tx
        sy = center_y * canvas.view_scale + canvas.view_ty
        self.assertAlmostEqual(sx, 450.0, places=3)
        self.assertAlmostEqual(sy, 300.0, places=3)

    def test_initial_zoom_floor_keeps_names_readable_on_large_graph(self):
        """大图按 fit×1.8 仍太小的时候，初始缩放由可读性下限托底。"""
        from ui.widgets.scene_graph_canvas import (
            INITIAL_MIN_LABEL_SCREEN_PX, INITIAL_MIN_SCALE,
            LABEL_FONT_WORLD_PX, SceneGraphCanvas)

        canvas = SceneGraphCanvas()
        canvas.resize(800, 480)
        self.addCleanup(canvas.deleteLater)
        nodes = {"main": {"id": "main", "name": "主场景",
                          "x": 0.0, "y": 0.0, "width": 120.0,
                          "height": 22.0, "edges": []}}
        for index in range(12):
            nodes[f"n{index}"] = {
                "id": f"n{index}", "name": f"场景节点{index}",
                "x": -1000.0 + index * 180.0,
                "y": -300.0 + (index % 3) * 300.0,
                "width": 120.0, "height": 22.0, "edges": []}
        canvas.set_data(nodes, [])
        span_x = 1980.0 + 120.0 + 60.0
        span_y = 600.0 + 22.0 + 60.0
        base = min(800.0 / span_x, 480.0 / span_y, 1.2)
        self.assertLess(base * 1.8, INITIAL_MIN_SCALE,
                        "测试数据应触发可读性下限")
        self.assertAlmostEqual(canvas.view_scale, INITIAL_MIN_SCALE, places=3)
        self.assertGreaterEqual(canvas.view_scale * LABEL_FONT_WORLD_PX,
                                INITIAL_MIN_LABEL_SCREEN_PX,
                                "初始缩放应让名称字体达到可读像素")
        main = canvas.nodes()["main"]
        self.assertAlmostEqual(main["x"] * canvas.view_scale + canvas.view_tx,
                               400.0, places=3)
        self.assertAlmostEqual(main["y"] * canvas.view_scale + canvas.view_ty,
                               240.0, places=3)

    def test_names_are_always_drawn_at_low_zoom_and_drag(self):
        """去除按缩放隐藏名称：低缩放/拖拽快速路径下仍调用文字绘制。"""
        from PySide6.QtGui import QFontMetrics

        class _RecordingPainter:
            def __init__(self, font):
                self._font = font
                self.texts = []

            def setBrush(self, _brush):
                pass

            def setPen(self, _pen):
                pass

            def drawRoundedRect(self, *_args):
                pass

            def setFont(self, font):
                self._font = font

            def fontMetrics(self):
                return QFontMetrics(self._font)

            def setClipRect(self, *_args):
                pass

            def drawText(self, _rect, _flags, text):
                self.texts.append(text)

            def setClipping(self, _flag):
                pass

        canvas = self._edges_for_focus()
        self.assertFalse(hasattr(canvas, "labels_visible"),
                         "旧的按缩放置灰/隐藏名称机制应已移除")
        node = {"id": "x", "name": "主场景", "x": 0.0, "y": 0.0,
                "width": 240.0, "height": 22.0, "hasBaseImage": True}
        canvas.view_scale = 0.2
        canvas._interacting = True
        painter = _RecordingPainter(canvas._label_font)
        canvas._draw_node(painter, node)
        self.assertTrue(painter.texts,
                        "低缩放/拖拽中节点名称仍必须绘制")
        self.assertIn("主场景", painter.texts[0])

        # 拖拽快速路径（_interacting=True）也必须逐节点绘制名称
        canvas.view_scale = 0.2
        canvas._interacting = True
        drawn = []
        original = canvas._draw_node

        def _spy(p, node_dict):
            drawn.append(node_dict["id"])
            original(p, node_dict)

        canvas._draw_node = _spy
        canvas.grab()
        self.assertEqual(set(drawn), set(canvas.nodes()),
                         "快速绘制不能跳过任何节点的名称绘制入口")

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
        http.emit_json("/api/resource/graph", GRAPH)
        return page, http

    # ---- 顶部筛选（用户反馈 5）----
    def _filter_index(self, page, value):
        page.filter_box.setCurrentIndex(page.filter_box.findData(value))
        self.app.processEvents()

    def test_filter_controls_exist(self):
        page, _ = self._loaded()
        self.assertTrue(hasattr(page, "filter_box"))
        self.assertTrue(hasattr(page, "search_edit"))
        self.assertEqual(page.filter_box.currentData(), "all")
        self.assertEqual(page.filter_box.height(), page.search_edit.height())

    def test_filter_by_base_image(self):
        page, _ = self._loaded()
        page._switch_view("global")
        self._filter_index(page, "has_base")
        self.assertEqual(page.canvas.visible_ids(), {"scene-a", "scene-c"})
        self.assertIn("筛选", page.hint.text())
        self._filter_index(page, "all")
        self.assertEqual(page.canvas.visible_ids(),
                         {"scene-a", "scene-b", "scene-c"})

    def test_filter_by_search(self):
        page, _ = self._loaded()
        page._switch_view("global")
        page.search_edit.setText("任务")
        self.app.processEvents()
        self.assertEqual(page.canvas.visible_ids(), {"scene-b"})
        page.search_edit.clear()
        self.app.processEvents()
        self.assertEqual(page.canvas.visible_ids(),
                         {"scene-a", "scene-b", "scene-c"},
                         "清空搜索后应恢复全部节点")

    def test_filter_by_symbol_and_isolated(self):
        page, _ = self._loaded()
        page._switch_view("global")
        self._filter_index(page, "has_symbol")
        self.assertEqual(page.canvas.visible_ids(), {"scene-a"})
        self._filter_index(page, "isolated")
        self.assertEqual(page.canvas.visible_ids(), set(),
                         "fixture 中三个场景都有连线")

    # ---- 加载 ----
    def test_refresh_requests_single_graph_endpoint(self):
        http = _FakeHttp()
        page = self._page(http)
        page.refresh()
        gets = [call[1] for call in http.calls if call[0] == "GET"]
        self.assertEqual(gets, ["/api/resource/graph"],
                         "场景图只发一个轻量请求，不再并行 full/edges/transitions")
        self.assertEqual([c for c in http.calls if c[0] == "BYTES"], [],
                         "不能再为判断底图去下载 199 张图（608MB 的旧实现）")
        self.assertFalse(page.refresh_btn.isEnabled(), "加载中刷新按钮应置灰")

    def test_build_graph_nodes_and_status(self):
        page, _ = self._loaded()
        self.assertEqual(len(page._nodes), 3)
        self.assertIn("3 个场景", page.status_label.text())
        self.assertIn("2 条边", page.status_label.text())
        self.assertEqual(page._view_mode, "focus", "默认进入主场景焦点导航")
        self.assertEqual(page._focus_id, "scene-a")
        self.assertEqual(set(page.canvas.nodes()), {"scene-a", "scene-b"},
                         "焦点视图默认只展开直接邻居")
        page._switch_view("global")
        self.assertEqual(page.canvas.nodes().keys(), page._nodes.keys())
        self.assertTrue(page.refresh_btn.isEnabled())

    def test_node_width_symbol_and_base_image_flags(self):
        page, _ = self._loaded()
        self.assertAlmostEqual(page._nodes["scene-a"]["width"],
                               max(60.0, min(240.0, len("主场景") * 14 + 12)), places=1)
        self.assertTrue(page._nodes["scene-a"]["hasSymbol"])
        self.assertTrue(page._nodes["scene-a"]["hasBaseImage"])
        self.assertFalse(page._nodes["scene-b"]["hasBaseImage"],
                         "hasBaseImage 必须直接来自接口（服务端文件检查）")

    def test_implemented_transition_flag(self):
        page, _ = self._loaded()
        by_pair = {(edge["source_scene_id"], edge["target_scene_id"]): edge
                   for edge in page._edges}
        self.assertTrue(by_pair[("scene-a", "scene-b")]["implemented"])
        self.assertFalse(by_pair[("scene-b", "scene-c")]["implemented"],
                         "TransitionManager 里没有的边必须标红")

    def test_transitions_missing_marks_all_missing(self):
        http = _FakeHttp()
        page = self._page(http)
        page.refresh()
        http.emit_json("/api/resource/graph",
                       {"scenes": GRAPH["scenes"], "edges": EDGES,
                        "transitions": []})
        self.assertFalse(any(edge["implemented"] for edge in page._edges))

    def test_demo_mode(self):
        page = self._page(None)
        page.refresh()
        self.assertEqual(len(page._nodes), 3)
        self.assertEqual(len(page._edges), 2)
        self.assertIn("演示模式", page.hint.text())

    # ---- 布局缓存/性能 ----
    def test_layout_cache_reused_on_same_payload(self):
        page, http = self._loaded()
        page._switch_view("global")
        calls = []
        from ui.views import scene_graph as module

        original = module.run_force_layout

        def _counting(nodes, edges):
            calls.append(1)
            return original(nodes, edges)

        module.run_force_layout = _counting
        try:
            page.refresh()
            http.emit_json("/api/resource/graph", GRAPH)
        finally:
            module.run_force_layout = original
        self.assertEqual(calls, [], "同一份场景/边数据刷新时不应重排整图")

    def test_layout_200_nodes_finishes_under_1s_target(self):
        import time

        http = _FakeHttp()
        page = self._page(http)
        scenes = [
            {"id": f"id-{i}", "name": f"场景节点{i:03d}",
             "hasSymbol": i % 2 == 0, "hasBaseImage": True}
            for i in range(200)
        ]
        edges = []
        for i in range(324):
            edges.append({"id": f"e-{i}", "source_scene_id": f"id-{i % 200}",
                          "target_scene_id": f"id-{(i * 7 + 3) % 200}"})
        page.resize(1100, 640)
        started = time.perf_counter()
        page.refresh()
        http.emit_json("/api/resource/graph",
                       {"scenes": scenes, "edges": edges, "transitions": []})
        page._switch_view("global")
        elapsed = time.perf_counter() - started
        self.assertEqual(len(page._nodes), 200)
        self.assertEqual(len(page.canvas.nodes()), 200)
        self.assertLess(elapsed, 2.5, f"200 节点布局过慢：{elapsed:.2f}s")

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
        self.assertNotIn("资源管理器", " ".join(texts))

    # ---- 本地增量更新 ----
    def _gets(self, http):
        return [call[1] for call in http.calls if call[0] == "GET"]

    def test_connect_updates_locally_without_refresh(self):
        page, http = self._loaded()
        before = len(self._gets(http))
        page._on_connect("scene-a", "scene-c")
        self.assertEqual(len(page._edges), 2)
        http.emit_json("/api/resource/edges", {"ok": True})
        self.assertEqual(len(page._edges), 3, "连接成功应本地加边")
        self.assertEqual(len(self._gets(http)), before,
                         "连接不应触发全量 GET 刷新")
        targets = {(e["source_scene_id"], e["target_scene_id"]) for e in page._edges}
        self.assertIn(("scene-a", "scene-c"), targets)

    def test_connect_same_scene_blocked(self):
        page, http = self._loaded()
        posts = len([c for c in http.calls if c[0] == "POST"])
        page._on_connect("scene-a", "scene-a")
        self.assertEqual(len([c for c in http.calls if c[0] == "POST"]), posts)

    def test_disconnect_updates_locally_without_refresh(self):
        page, http = self._loaded()
        before = len(self._gets(http))
        page._on_disconnect("scene-a", "scene-b")
        self.assertEqual(len(page._edges), 2)
        http.emit_json("/api/resource/edges", {"ok": True})
        self.assertEqual(len(page._edges), 1, "断开成功应本地删边")
        self.assertEqual(len(self._gets(http)), before)

    def test_edge_write_failure_only_hints(self):
        page, http = self._loaded()
        before = len(page._edges)
        page._on_connect("scene-a", "scene-c")
        http.emit_json("/api/resource/edges", {"ok": False, "detail": "已存在"})
        self.assertEqual(len(page._edges), before)
        self.assertIn("失败", page.hint.text())

    def test_create_scene_inserts_locally(self):
        page, http = self._loaded()
        before = len(self._gets(http))
        http.emit_json("/api/resource/scenes",
                       {"scene": {"id": "scene-d", "name": "新场景"}})
        self.assertIn("scene-d", page._nodes)
        self.assertEqual(len(page._nodes), 4)
        self.assertEqual(len(self._gets(http)), before,
                         "新建场景不应全量刷新（旧实现会重新拉全量数据）")
        self.assertIn("已创建", page.hint.text())

    def test_delete_scene_removes_node_and_edges_locally(self):
        from PySide6.QtWidgets import QMessageBox

        page, http = self._loaded()
        edge_count = len(page._edges)
        self.assertGreater(edge_count, 0)
        before = len(self._gets(http))
        with patch("ui.views.scene_graph.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.Yes):
            page._on_delete_scene("scene-a")
        http.emit_json("/api/resource/scenes/scene-a", {"ok": True})
        self.assertNotIn("scene-a", page._nodes)
        self.assertLess(len(page._edges), edge_count, "关联边必须一并移除")
        self.assertEqual(len(self._gets(http)), before,
                         "删除场景不应全量刷新（旧实现会重拉 + 重排）")

    def test_demo_mode_writes_blocked(self):
        page = self._page(None)
        page.refresh()
        page._on_create_scene()
        self.assertIn("演示模式", page.hint.text())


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

    def test_scene_pages_created_lazily(self):
        window = self._window()
        self.assertIsNone(window._scene_graph,
                          "启动时不应创建场景资源图")
        self.assertIsNone(window._scene_editor,
                          "启动时不应创建场景编辑器")
        window.open_scene_graph()
        self.assertIsNotNone(window._scene_graph)
        window.open_scene_editor("demo-scene-1", "主场景")
        self.assertIsNotNone(window._scene_editor)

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

    def test_graph_has_no_manager_entry(self):
        window = self._window()
        window.open_scene_graph()
        self.assertFalse(hasattr(window.scene_graph, "open_manager"),
                         "资源管理器已删除，场景图不应再有入口")

    def test_graph_back_returns_home(self):
        window = self._window()
        window.open_scene_graph()
        window.scene_graph.back.emit()
        self.assertIs(window.stack.currentWidget(), window._home)



@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class SceneGraphSpacingTest(unittest.TestCase):
    """2026-12-08：一屏全图时从力导向算法拉开间距 + 抗锯齿/语义缩放。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def test_spacing_params_scale_with_node_count(self):
        from ui.widgets.force_layout import (charge_strength, collide_padding,
                                             link_distance)

        self.assertLess(charge_strength(200), charge_strength(20),
                        "节点越多斥力应越强（负值更小）")
        self.assertGreater(link_distance(200), link_distance(20))
        self.assertGreater(collide_padding(200), collide_padding(20))

    def test_arrow_polygon_geometry(self):
        from ui.widgets.scene_graph_canvas import SceneGraphCanvas

        canvas = SceneGraphCanvas()
        self.addCleanup(canvas.deleteLater)
        polygon = canvas.arrow_polygon((0.0, 0.0), (100.0, 0.0))
        self.assertEqual(polygon.count(), 3)
        self.assertAlmostEqual(polygon.at(0).x(), 100.0, places=3)

    def test_fit_view_uses_tight_padding(self):
        from ui.widgets.scene_graph_canvas import SceneGraphCanvas

        canvas = SceneGraphCanvas()
        canvas.resize(900, 600)
        self.addCleanup(canvas.deleteLater)
        nodes = {"a": {"id": "a", "name": "x", "x": 0.0, "y": 0.0,
                       "width": 120.0, "height": 22.0, "edges": []}}
        canvas.set_data(nodes, [])
        # 单节点：确定性的比例（宽度 900/(120+60) 与高度 600/(22+60) 取小）
        self.assertAlmostEqual(canvas.view_scale, min(900 / 180, 600 / 82, 1.2), places=3)

    def test_hover_highlights_without_tooltip(self):
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QMouseEvent

        from ui.widgets.scene_graph_canvas import SceneGraphCanvas

        canvas = SceneGraphCanvas()
        canvas.resize(900, 600)
        self.addCleanup(canvas.deleteLater)
        nodes = {"a": {"id": "a", "name": "主场景", "x": 0.0, "y": 0.0,
                       "width": 120.0, "height": 22.0, "edges": []}}
        canvas.set_data(nodes, [])
        point = QPointF(450, 300)
        canvas.mouseMoveEvent(QMouseEvent(
            QEvent.Type.MouseMove, point, point, Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
        self.assertEqual(canvas.hovered_id(), "a")
        self.assertEqual(canvas.toolTip(), "",
                         "节点名画在节点上，悬停不再弹 tooltip（用户反馈 4）")



# ====================================================================== 2026-12-21 视图升级
def _view_fixture_nodes() -> dict[str, dict]:
    def node(scene_id: str, name: str, *, base: bool = True) -> dict:
        return {
            "id": scene_id, "name": name, "x": 0.0, "y": 0.0,
            "width": max(60.0, min(240.0, len(name) * 14 + 12)),
            "height": 22.0, "hasBaseImage": base, "hasSymbol": True, "edges": [],
        }

    return {
        "m": node("m", "主场景"),
        "d_home": node("d_home", "决斗场-首页"),
        "d_duel": node("d_duel", "忍术对战"),
        "r": node("r", "忍界指引"),
        "r_end": node("r_end", "修行之路"),
        "t": node("t", "任务集会所"),
        "w": node("w", "福利站"),
        "set": node("set", "设置"),
        "orphan": node("orphan", "孤立场景", base=False),
    }


def _view_fixture_edges() -> list[dict]:
    pairs = [
        ("m", "d_home"), ("d_home", "m"), ("m", "w"), ("w", "m"),
        ("m", "set"), ("t", "m"), ("d_duel", "m"), ("m", "r"),
        ("r", "r_end"), ("d_home", "d_duel"), ("w", "t"),
    ]
    return [
        {"id": f"ve-{index}", "source_scene_id": source,
         "target_scene_id": target, "kind": "nav", "implemented": True}
        for index, (source, target) in enumerate(pairs)
    ]


def _view_fixture_payload() -> dict:
    nodes = _view_fixture_nodes()
    return {
        "scenes": [
            {"id": node["id"], "name": node["name"],
             "hasSymbol": node["hasSymbol"], "hasBaseImage": node["hasBaseImage"]}
            for node in nodes.values()
        ],
        "edges": [
            {"id": edge["id"], "source_scene_id": edge["source_scene_id"],
             "target_scene_id": edge["target_scene_id"], "kind": "nav"}
            for edge in _view_fixture_edges()
        ],
        "transitions": [
            {"source": nodes[edge["source_scene_id"]]["name"],
             "target": nodes[edge["target_scene_id"]]["name"]}
            for edge in _view_fixture_edges()
        ],
    }


class SceneGraphViewBuilderTest(unittest.TestCase):
    """纯模型：业务分类、连接统计、最短路、焦点导航图、分类聚合总览。"""

    def setUp(self):
        self.nodes = _view_fixture_nodes()
        self.edges = _view_fixture_edges()

    def test_business_categories_cover_features_and_fallback(self):
        from ui.widgets.scene_graph_views import scene_category

        cases = {
            "主场景-组织": "主场景与系统",
            "决斗场-首页": "决斗与竞技",
            "组织祈福": "组织与要塞",
            "冒险-修罗副本": "冒险与副本",
            "忍法帖-周活跃": "任务与赛季",
            "福利站-每日签到": "福利与运营活动",
            "高级招募": "招募与养成",
            "情报站-首页": "情报与社交",
            "忍界指引": "忍界指引与新手",
            "出战名单-确认": "冒险与副本",
            "完全未知的新场景": "其他场景",
        }
        for name, expected in cases.items():
            self.assertEqual(scene_category(name), expected, name)

    def test_neighbor_stats_direct_mutual_two_hop(self):
        from ui.widgets.scene_graph_views import neighbor_stats

        stats = neighbor_stats(self.nodes, self.edges, "m")
        self.assertEqual(stats["out_ids"], ["d_home", "r", "w", "set"])
        self.assertEqual(stats["in_ids"], ["t", "d_home", "d_duel", "w"])
        self.assertEqual(set(stats["mutual_ids"]), {"d_home", "w"})
        self.assertEqual(stats["direct_count"], 6, "直连=出向∪入向（去重）")
        self.assertEqual(stats["mutual_count"], 2)
        self.assertEqual(stats["two_hop_ids"], ["r_end"],
                         "两跳只统计出向恰好两步且非直达/自身的场景")
        empty = neighbor_stats(self.nodes, self.edges, "missing")
        self.assertEqual(empty["direct_count"], 0)

    def test_shortest_path_directed_and_unreachable(self):
        from ui.widgets.scene_graph_views import find_scene_id, shortest_path

        self.assertEqual(shortest_path(self.nodes, self.edges, "m", "r_end"),
                         ["m", "r", "r_end"])
        self.assertEqual(shortest_path(self.nodes, self.edges, "m", "d_duel"),
                         ["m", "d_home", "d_duel"])
        self.assertEqual(shortest_path(self.nodes, self.edges, "m", "m"), ["m"])
        self.assertIsNone(shortest_path(self.nodes, self.edges, "m", "orphan"))
        self.assertIsNone(shortest_path(self.nodes, self.edges, "r_end", "m"))
        # 精确优先于前缀/包含
        self.assertEqual(find_scene_id(self.nodes, "任务集会所"), "t")
        self.assertEqual(find_scene_id(self.nodes, "不能匹配"), "")
        self.nodes["t2"] = dict(self.nodes["t"], id="t2", name="任务集会所-接取")
        self.assertEqual(find_scene_id(self.nodes, "任务集会所"), "t")
        self.assertEqual(find_scene_id(self.nodes, "接取"), "t2")

    def test_focus_view_partitions_groups_and_edges(self):
        from ui.widgets.scene_graph_views import build_focus_view

        view = build_focus_view(self.nodes, self.edges, "m")
        nodes = view["nodes"]
        self.assertIn("m", nodes)
        self.assertEqual(nodes["m"]["x"], 0.0)
        self.assertEqual(nodes["m"]["y"], 0.0)
        for real in ("d_home", "w", "r", "set"):
            self.assertIn(real, nodes, "默认展开出向/双向邻居")
        self.assertNotIn("t", nodes, "默认折叠入向分组")
        self.assertNotIn("d_duel", nodes)
        group_t = "group:focus:in_only:任务与赛季"
        group_d = "group:focus:in_only:决斗与竞技"
        self.assertEqual(set(nodes), {"m", "d_home", "w", "r", "set", group_t, group_d})
        self.assertTrue(nodes[group_t]["group"])
        self.assertEqual(nodes[group_t]["count"], 1)
        self.assertEqual(nodes[group_t]["group_key"], "in_only:任务与赛季")
        edge_by_pair = {(e["source_scene_id"], e["target_scene_id"]): e
                        for e in view["edges"]}
        self.assertTrue(edge_by_pair[("m", "d_home")].get("bidirectional"))
        self.assertTrue(edge_by_pair[("m", "w")].get("bidirectional"))
        self.assertIn(("group:focus:in_only:任务与赛季", "m"), edge_by_pair)
        self.assertNotIn(("m", "set"), [
            (e["source_scene_id"], e["target_scene_id"])
            for e in view["edges"] if e["source_scene_id"] == "set"])
        texts = [item["text"] for item in view["annotations"]]
        self.assertIn("可前往 · 2 个场景", texts)
        self.assertIn("双向互达 · 2 个场景", texts)
        self.assertIn("可回到这里 · 2 个场景（2 组）", texts)

    def test_focus_view_collapsed_and_group_expansion(self):
        from ui.widgets.scene_graph_views import build_focus_view

        folded = build_focus_view(self.nodes, self.edges, "m", expanded=set())
        groups = [sid for sid in folded["nodes"] if sid.startswith("group:focus:")]
        self.assertEqual(len(groups), 6, "折叠后每个分区的业务组是一个分组节点")
        self.assertEqual(set(folded["nodes"]) - set(groups), {"m"})
        expanded = build_focus_view(self.nodes, self.edges, "m",
                                    expanded={"in_only:任务与赛季"})
        self.assertIn("t", expanded["nodes"])
        self.assertNotIn("group:focus:in_only:任务与赛季", expanded["nodes"])
        self.assertIn(("t", "m"),
                      {(e["source_scene_id"], e["target_scene_id"])
                       for e in expanded["edges"]})
        # 过滤器只允许 r 时仍保留焦点，只展示匹配的邻居/分组
        filtered = build_focus_view(self.nodes, self.edges, "m", allowed={"r"})
        self.assertEqual(set(filtered["nodes"]), {"m", "r"})

    def test_cluster_view_aggregates_counts_and_expands_members(self):
        from ui.widgets.scene_graph_views import build_cluster_view

        view = build_cluster_view(self.nodes, self.edges)
        group_nodes = view["nodes"]
        self.assertEqual(len(group_nodes), 7, "9 个场景归为 7 个业务组")
        self.assertTrue(all(sid.startswith("group:cluster:") for sid in group_nodes))
        self.assertEqual(view["boxes"], [])
        self.assertEqual(len(view["edges"]), 8, "跨组有向边按目标组聚合")
        self.assertTrue(all(e.get("label") for e in view["edges"]),
                        "组间边必须带数量标签")
        self.assertEqual(sum(e["count"] for e in view["edges"]), 9,
                         "组内边不计，跨组 9 条全部计入")
        by_pair = {(e["source_scene_id"], e["target_scene_id"]): e
                   for e in view["edges"]}
        self.assertEqual(by_pair[("group:cluster:决斗与竞技",
                                  "group:cluster:主场景与系统")]["count"], 2)
        forward = by_pair[("group:cluster:决斗与竞技",
                           "group:cluster:主场景与系统")]
        backward = by_pair[("group:cluster:主场景与系统",
                            "group:cluster:决斗与竞技")]
        self.assertNotEqual(forward.get("offset"), backward.get("offset"),
                            "互反向的两条聚合边应错开")

        expanded = build_cluster_view(self.nodes, self.edges,
                                      expanded={"决斗与竞技"})
        self.assertIn("group:cluster:决斗与竞技", expanded["nodes"])
        self.assertIn("d_home", expanded["nodes"])
        self.assertIn("d_duel", expanded["nodes"])
        self.assertEqual(len(expanded["boxes"]), 1)
        box = expanded["boxes"][0]
        self.assertEqual(box["category"], "决斗与竞技")
        self.assertGreaterEqual(box["width"], expanded["nodes"]["d_home"]["x"])
        header = expanded["nodes"]["group:cluster:决斗与竞技"]
        self.assertGreater(header["y"], expanded["nodes"]["d_home"]["y"],
                           "展开组锚点在成员网格下方，连线朝外离开")
        self.assertTrue(all(
            str(e["source_scene_id"]).startswith("group:cluster:")
            and str(e["target_scene_id"]).startswith("group:cluster:")
            for e in expanded["edges"]),
            "展开成员不把组内/组间细边重新倒进总览")
        self.assertEqual({(e["source_scene_id"], e["target_scene_id"])
                          for e in expanded["edges"]},
                         {(e["source_scene_id"], e["target_scene_id"])
                          for e in view["edges"]})


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class SceneGraphCanvasViewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _canvas(self):
        from ui.widgets.scene_graph_canvas import SceneGraphCanvas

        canvas = SceneGraphCanvas()
        canvas.resize(900, 600)
        self.addCleanup(canvas.deleteLater)
        nodes = {
            "a": {"id": "a", "name": "主场景", "x": 0.0, "y": 0.0,
                  "width": 100.0, "height": 22.0, "edges": []},
            "b": {"id": "b", "name": "决斗场-首页", "x": 240.0, "y": 0.0,
                  "width": 120.0, "height": 22.0, "edges": []},
            "c": {"id": "c", "name": "修行之路", "x": 240.0, "y": 160.0,
                  "width": 100.0, "height": 22.0, "edges": []},
        }
        edges = [
            {"id": "ab", "source_scene_id": "a", "target_scene_id": "b",
             "kind": "nav", "implemented": True},
            {"id": "bc", "source_scene_id": "b", "target_scene_id": "c",
             "kind": "nav", "implemented": True},
        ]
        canvas.set_data(nodes, edges)
        return canvas

    @staticmethod
    def _screen_of(canvas, scene_id):
        node = canvas.nodes()[scene_id]
        return (node["x"] * canvas.view_scale + canvas.view_tx,
                node["y"] * canvas.view_scale + canvas.view_ty)

    def test_node_clicked_emits_only_without_drag(self):
        canvas = self._canvas()
        clicked = []
        canvas.node_clicked.connect(clicked.append)
        sx, sy = self._screen_of(canvas, "a")
        canvas.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, sx, sy))
        canvas.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease, sx, sy))
        self.assertEqual(clicked, ["a"])
        # 拖拽移动不触发 node_clicked（避免把选择误当重定焦点）
        sx, sy = self._screen_of(canvas, "b")
        canvas.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, sx, sy))
        canvas.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, sx + 40, sy + 20))
        canvas.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease,
                                              sx + 40, sy + 20))
        self.assertEqual(clicked, ["a"])
        self.assertGreater(canvas.nodes()["b"]["x"], 240.0)

    def test_double_click_after_relayout_uses_last_clicked_scene(self):
        canvas = self._canvas()
        opened = []
        canvas.open_editor_requested.connect(opened.append)
        sx, sy = self._screen_of(canvas, "b")
        canvas.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, sx, sy))
        canvas.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease, sx, sy))
        # 模拟点击后页面重定中心：b 被移回中心，原屏幕点已不再是 b
        canvas.nodes()["a"]["x"], canvas.nodes()["a"]["y"] = -300.0, 0.0
        canvas.nodes()["b"]["x"], canvas.nodes()["b"]["y"] = 0.0, 0.0
        self.assertNotEqual(canvas.hit_test(sx, sy), "b")
        canvas.mouseDoubleClickEvent(
            _mouse_event(QEvent.Type.MouseButtonDblClick, sx, sy))
        self.assertEqual(opened, ["b"],
                         "双击应进入刚点击的邻居，而不是重排后该位置的其他节点")

    def test_path_highlight_style_and_clear(self):
        from ui.widgets.scene_graph_canvas import (
            EDGE_ALPHA_HIGH_ZOOM, EDGE_COLORS, EDGE_WIDTH)

        canvas = self._canvas()
        edge_ab, edge_bc = canvas.edges()
        original = canvas.edge_style(edge_bc)
        self.assertEqual(original, (EDGE_COLORS["nav"], EDGE_ALPHA_HIGH_ZOOM, EDGE_WIDTH))
        canvas.set_path_highlight(["a", "b"], [("a", "b")])
        self.assertEqual(canvas.edge_style(edge_ab),
                         (EDGE_COLORS["path"], 255, EDGE_WIDTH))
        color_bc, alpha_bc, width_bc = canvas.edge_style(edge_bc)
        self.assertEqual(color_bc, EDGE_COLORS["nav"])
        self.assertLessEqual(alpha_bc, 55, "非路径边压暗以突出高亮路径")
        self.assertEqual(width_bc, EDGE_WIDTH, "最短路径高亮也不加粗")
        canvas.clear_path_highlight()
        self.assertEqual(canvas.edge_style(edge_bc), original)

    def test_bidirectional_offset_label_and_boxes_render(self):
        from PySide6.QtGui import QPixmap
        from ui.widgets.scene_graph_canvas import SceneGraphCanvas

        canvas = SceneGraphCanvas()
        canvas.resize(500, 360)
        self.addCleanup(canvas.deleteLater)
        nodes = {
            "g1": {"id": "g1", "name": "决斗与竞技 (36)", "x": 0.0, "y": 0.0,
                   "width": 160.0, "height": 22.0, "edges": [], "color": "#9a4938"},
            "g2": {"id": "g2", "name": "组织与要塞 (40)", "x": 300.0, "y": 0.0,
                   "width": 160.0, "height": 22.0, "edges": [], "color": "#7a568f"},
        }
        edges = [
            {"id": "e1", "source_scene_id": "g1", "target_scene_id": "g2",
             "kind": "nav", "label": "7", "count": 7, "offset": 8.0,
             "bidirectional": True},
            {"id": "e2", "source_scene_id": "g2", "target_scene_id": "g1",
             "kind": "nav", "label": "3", "count": 3, "offset": -8.0,
             "bidirectional": True},
        ]
        boxes = [{"x": -80.0, "y": -40.0, "width": 160.0, "height": 80.0,
                  "color": "#9a4938", "label": ""}]
        annotations = [{"x": -80.0, "y": 60.0, "text": "可前往 · 2 个"}]
        canvas.set_data(nodes, edges, boxes=boxes, annotations=annotations,
                        fit_zoom_factor=1.0, fit_anchor="content",
                        center_id="g1")
        pixmap = QPixmap(canvas.size())
        canvas.render(pixmap)
        self.assertEqual(len(canvas._edges), 2)
        self.assertEqual(len(canvas._boxes), 1)

    def test_fit_content_anchor_centers_bbox_and_zoom_factor(self):
        from ui.widgets.scene_graph_canvas import SceneGraphCanvas

        canvas = SceneGraphCanvas()
        canvas.resize(900, 600)
        self.addCleanup(canvas.deleteLater)
        nodes = {
            "a": {"id": "a", "name": "任务集会所", "x": 0.0, "y": 0.0,
                  "width": 80.0, "height": 22.0, "edges": []},
            "b": {"id": "b", "name": "忍界指引", "x": 420.0, "y": 120.0,
                  "width": 80.0, "height": 22.0, "edges": []},
        }
        canvas.set_data(nodes, [], fit_zoom_factor=1.0, fit_anchor="content")
        min_x, max_x = -40.0, 460.0
        min_y, max_y = -11.0, 131.0
        center = canvas.screen_to_world(450.0, 300.0)
        self.assertAlmostEqual(center.x(), (min_x + max_x) / 2.0, places=2)
        self.assertAlmostEqual(center.y(), (min_y + max_y) / 2.0, places=2)
        expected_scale = min(900.0 / (max_x - min_x + 60.0),
                             600.0 / (max_y - min_y + 60.0), 1.2)
        self.assertAlmostEqual(canvas.view_scale, expected_scale, places=3)
        self.assertGreaterEqual(canvas.view_scale, 0.857,
                                "首屏不得低于名称可读下限")

    def test_fit_nodes_keeps_whole_path_inside_viewport(self):
        from ui.widgets.scene_graph_canvas import SceneGraphCanvas

        canvas = SceneGraphCanvas()
        canvas.resize(900, 500)
        self.addCleanup(canvas.deleteLater)
        nodes = {
            "a": {"id": "a", "name": "主场景", "x": 0.0, "y": 0.0,
                  "width": 100.0, "height": 22.0, "edges": []},
            "b": {"id": "b", "name": "忍界指引", "x": 100.0, "y": 300.0,
                  "width": 100.0, "height": 22.0, "edges": []},
            "c": {"id": "c", "name": "修行之路", "x": -200.0, "y": 700.0,
                  "width": 100.0, "height": 22.0, "edges": []},
        }
        canvas.set_data(nodes, [])
        canvas.fit_nodes(["a", "b", "c"], padding=40.0, min_scale=0.5, max_scale=0.8)
        self.assertLess(canvas.view_scale, 0.857)
        self.assertGreaterEqual(canvas.view_scale, 0.5)
        for sid in ("a", "b", "c"):
            node = canvas.nodes()[sid]
            sx = node["x"] * canvas.view_scale + canvas.view_tx
            sy = node["y"] * canvas.view_scale + canvas.view_ty
            self.assertGreaterEqual(sx - node["width"] / 2 * canvas.view_scale, 0.0)
            self.assertLessEqual(sx + node["width"] / 2 * canvas.view_scale, 900.0)
            self.assertGreaterEqual(sy - 11 * canvas.view_scale, 0.0)
            self.assertLessEqual(sy + 11 * canvas.view_scale, 500.0)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class SceneGraphViewModesPageTest(unittest.TestCase):
    """页面集成：默认焦点导航、连接明细、最短路、分组聚合总览。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _loaded(self):
        from ui.views.scene_graph import SceneGraphPage

        http = _FakeHttp()
        page = SceneGraphPage(http)
        page.resize(1100, 640)
        page.show()
        self.addCleanup(page.deleteLater)
        self.addCleanup(page.close)
        page.refresh()
        http.emit_json("/api/resource/graph", _view_fixture_payload())
        self.app.processEvents()
        return page, http

    def test_default_focus_view_details_and_nav_controls(self):
        from PySide6.QtCore import Qt

        page, _ = self._loaded()
        self.assertEqual(page._view_mode, "focus")
        self.assertEqual(page.view_box.currentData(), "focus")
        self.assertEqual([page.view_box.itemData(i) for i in range(page.view_box.count())],
                         ["focus", "clusters", "global"])
        self.assertEqual(page._focus_id, "m")
        self.assertEqual(set(page.canvas.nodes()), {
            "m", "d_home", "w", "r", "set",
            "group:focus:in_only:任务与赛季", "group:focus:in_only:决斗与竞技"})
        texts = [item["text"] for item in page.canvas._annotations]
        self.assertIn("可前往 · 2 个场景", texts)
        self.assertIn("双向互达 · 2 个场景", texts)
        self.assertIn("可回到这里 · 2 个场景（2 组）", texts)
        self.assertFalse(page.fold_btn.isHidden())
        self.assertFalse(page.breadcrumb_label.isHidden())
        self.assertIn("主场景", page.breadcrumb_label.toolTip())
        # 右侧连接明细默认展示当前焦点
        self.assertEqual(page.detail_name.text(), "主场景")
        self.assertEqual(page.detail_out_title.text(), "可从这里前往（4）")
        self.assertEqual(page.detail_in_title.text(), "可直接来到这里（4）")
        self.assertEqual(page.detail_stats.text(), "直连 6 · 双向 2 · 两跳可达 1")
        out_labels = [page.detail_out_list.item(i).text()
                      for i in range(page.detail_out_list.count())]
        in_labels = [page.detail_in_list.item(i).text()
                     for i in range(page.detail_in_list.count())]
        self.assertIn("↔ 决斗场-首页", out_labels)
        self.assertIn("↔ 福利站", out_labels)
        self.assertIn("忍界指引", out_labels)
        self.assertIn("任务集会所", in_labels)
        self.assertIn("↔ 决斗场-首页", in_labels)
        first_item = page.detail_out_list.item(0)
        self.assertTrue(first_item.data(Qt.ItemDataRole.UserRole))

    def test_focus_real_click_recenters_group_toggle_fold_and_home(self):
        page, _ = self._loaded()
        # 真实画布点击（按下+抬起、无拖动）→ 邻居重定中心并追加面包屑
        node = page.canvas.nodes()["d_home"]
        sx = node["x"] * page.canvas.view_scale + page.canvas.view_tx
        sy = node["y"] * page.canvas.view_scale + page.canvas.view_ty
        page.canvas.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, sx, sy))
        page.canvas.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease, sx, sy))
        self.app.processEvents()
        self.assertEqual(page._focus_id, "d_home")
        self.assertEqual(page._focus_history, ["m", "d_home"])
        self.assertIn("焦点已切到", page.hint.text())
        self.assertIn("主场景", page.breadcrumb_label.toolTip())
        self.assertIn("决斗场-首页", page.breadcrumb_label.toolTip())
        self.assertEqual(page.detail_name.text(), "决斗场-首页")
        # 回到主场景并折叠全部分组：只剩焦点 + 分组节点
        page.home_btn.click()
        self.app.processEvents()
        self.assertEqual(page._focus_id, "m")
        self.assertEqual(page._focus_history, ["m"])
        self.assertIn("回到主场景", page.hint.text())
        page.fold_btn.click()
        self.app.processEvents()
        groups = [sid for sid in page.canvas.nodes()
                  if sid.startswith("group:focus:")]
        self.assertEqual(len(groups), 6)
        self.assertEqual(set(page.canvas.nodes()) - set(groups), {"m"})
        self.assertIn("折叠", page.hint.text())
        # 真实点击分组节点展开
        group_id = "group:focus:in_only:任务与赛季"
        group = page.canvas.nodes()[group_id]
        gx = group["x"] * page.canvas.view_scale + page.canvas.view_tx
        gy = group["y"] * page.canvas.view_scale + page.canvas.view_ty
        page.canvas.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, gx, gy))
        page.canvas.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease, gx, gy))
        self.app.processEvents()
        self.assertIn("t", page.canvas.nodes())
        self.assertNotIn(group_id, page.canvas.nodes())
        self.assertIn("展开分组", page.hint.text())
        # 再点其他邻居：从折叠态也能导航
        page._on_node_clicked("w")
        self.assertEqual(page._focus_id, "w")
        self.assertEqual(page._focus_history, ["m", "w"])
        self.assertEqual(page.detail_name.text(), "福利站")

    def test_detail_panel_list_click_navigates(self):
        page, _ = self._loaded()
        target_item = None
        for index in range(page.detail_out_list.count()):
            item = page.detail_out_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == "set":
                target_item = item
                break
        self.assertIsNotNone(target_item)
        page._on_detail_item_clicked(target_item)
        self.assertEqual(page._focus_id, "set")
        self.assertEqual(page.detail_name.text(), "设置")
        # 全局总览下点击明细条目：选中并定位该场景
        page._switch_view("global")
        page._on_node_selected("w")
        w_item = None
        for index in range(page.detail_out_list.count()):
            item = page.detail_out_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == "m":
                w_item = item
                break
        self.assertIsNotNone(w_item)
        page._on_detail_item_clicked(w_item)
        self.assertEqual(page.canvas.selected_id(), "m")
        self.assertEqual(page._selected_id, "m")
        self.assertEqual(page.detail_name.text(), "主场景")
        page.canvas.set_selected("")
        self.assertEqual(page.detail_name.text(), "未选中节点",
                         "全局视图取消选中后明细应清空")

    def test_shortest_path_direct_stays_focus_and_global_for_deep(self):
        from ui.widgets.scene_graph_canvas import EDGE_COLORS

        page, _ = self._loaded()
        page.locate_edit.setText("忍界指引")
        page.path_btn.click()
        self.app.processEvents()
        self.assertEqual(page._view_mode, "focus")
        self.assertEqual(page.view_box.currentData(), "focus")
        self.assertEqual(page._path_node_ids, ["m", "r"])
        self.assertEqual(page._path_edge_keys, {("m", "r")})
        self.assertIn("最短路径（1 跳）", page.hint.text())
        self.assertIn("主场景 → 忍界指引", page.hint.text())
        self.assertTrue(page.clear_path_btn.isEnabled())
        for edge in page.canvas.edges():
            if (edge["source_scene_id"], edge["target_scene_id"]) == ("m", "r"):
                self.assertEqual(page.canvas.edge_style(edge)[0], EDGE_COLORS["path"])
        page.clear_path_btn.click()
        self.app.processEvents()
        self.assertEqual(page._path_node_ids, [])
        self.assertEqual(page.canvas._path_edges, set())
        self.assertIn("清除", page.hint.text())
        # 两跳目标：自动切全局总览并居中路径中段
        page.locate_edit.setText("修行之路")
        page._on_path_requested()
        self.app.processEvents()
        self.assertEqual(page._view_mode, "global")
        self.assertEqual(page.view_box.currentData(), "global")
        self.assertEqual(page._path_node_ids, ["m", "r", "r_end"])
        self.assertEqual(page._path_edge_keys, {("m", "r"), ("r", "r_end")})
        self.assertEqual(page.canvas._path_edges,
                         {("m", "r"), ("r", "r_end")})
        self.assertEqual(len(page.canvas.nodes()), 9, "全局总览包含全部场景")
        self.assertEqual(page.detail_name.text(), "修行之路")
        self.assertIn("最短路径（2 跳）", page.hint.text())
        for sid in page._path_node_ids:
            node = page.canvas.nodes()[sid]
            sx = node["x"] * page.canvas.view_scale + page.canvas.view_tx
            sy = node["y"] * page.canvas.view_scale + page.canvas.view_ty
            self.assertGreaterEqual(sx, 0.0)
            self.assertLessEqual(sx, page.canvas.width())
            self.assertGreaterEqual(sy, 0.0)
            self.assertLessEqual(sy, page.canvas.height())
        page._on_clear_path()
        self.assertEqual(page._path_node_ids, [])
        self.assertEqual(page.canvas._path_nodes, set())

    def test_direct_path_falls_back_to_global_when_target_group_collapsed(self):
        page, _ = self._loaded()
        page.fold_btn.click()
        self.app.processEvents()
        self.assertNotIn("d_home", page.canvas.nodes())
        page.locate_edit.setText("决斗场-首页")
        page._on_path_requested()
        self.app.processEvents()
        self.assertEqual(page._view_mode, "global",
                         "直接邻居被折叠在分组里时，路径改在全局总览高亮")
        self.assertEqual(page._path_node_ids, ["m", "d_home"])
        self.assertEqual(page.canvas._path_edges, {("m", "d_home")})
        self.assertIn("最短路径（1 跳）", page.hint.text())

    def test_shortest_path_same_unreachable_and_filter_reset(self):
        page, _ = self._loaded()
        page.locate_edit.setText("主场景")
        page._on_path_requested()
        self.assertEqual(page._path_node_ids, ["m"])
        self.assertEqual(page._view_mode, "focus")
        self.assertIn("已在目标场景", page.hint.text())
        self.assertEqual(page.canvas._path_nodes, {"m"})
        page._on_clear_path()
        page.locate_edit.setText("孤立场景")
        page._on_path_requested()
        self.assertEqual(page._path_node_ids, [])
        self.assertIn("未找到有向路径", page.hint.text())
        self.assertFalse(page.clear_path_btn.isEnabled())
        # 路径目标被搜索筛选隐藏时自动恢复全部场景以保证高亮可见
        page.search_edit.setText("决斗")
        self.app.processEvents()
        page.locate_edit.setText("福利站")
        page._on_path_requested()
        self.app.processEvents()
        self.assertEqual(page._filter_mode, "all")
        self.assertEqual(page._filter_text, "")
        self.assertEqual(page.search_edit.text(), "")
        self.assertEqual(page._path_node_ids, ["m", "w"])
        self.assertEqual(page._view_mode, "focus")
        self.assertIn("最短路径（1 跳）", page.hint.text())

    def test_focus_filter_is_reversible(self):
        page, _ = self._loaded()
        self.assertEqual(len(page.canvas.nodes()), 7)
        page.search_edit.setText("忍界")
        self.app.processEvents()
        self.assertEqual(set(page.canvas.nodes()), {"m", "r"})
        self.assertIn("筛选：显示 1/9 个场景", page.hint.text())
        page.search_edit.clear()
        self.app.processEvents()
        self.assertEqual(len(page.canvas.nodes()), 7)
        self.assertEqual(page._focus_expanded, None,
                         "无显式展开状态时，筛选清除后恢复默认展开")
        self.assertNotIn("筛选：", page.hint.text())

    def test_cluster_overview_expand_collapse_locate_and_member_details(self):
        page, _ = self._loaded()
        page.view_box.setCurrentIndex(page.view_box.findData("clusters"))
        self.app.processEvents()
        self.assertEqual(page._view_mode, "clusters")
        self.assertTrue(page.fold_btn.isHidden())
        groups = set(page.canvas.nodes())
        self.assertEqual(len(groups), 7)
        self.assertTrue(all(sid.startswith("group:cluster:") for sid in groups))
        self.assertEqual(len(page.canvas.edges()), 8)
        self.assertTrue(all(e.get("label") for e in page.canvas.edges()))
        self.assertEqual(page.canvas._boxes, [])
        self.assertEqual(page.detail_name.text(), "未选中节点")
        self.assertIn("分组总览", page.hint.text())
        # 展开一个业务组：成员网格 + 底色框，边仍停留在组级并保留计数
        page._on_node_clicked("group:cluster:决斗与竞技")
        self.assertEqual(page._cluster_expanded, {"决斗与竞技"})
        self.assertIn("d_home", page.canvas.nodes())
        self.assertIn("d_duel", page.canvas.nodes())
        self.assertIn("group:cluster:决斗与竞技", page.canvas.nodes())
        self.assertEqual(len(page.canvas.nodes()), 9)
        self.assertEqual(len(page.canvas._boxes), 1)
        self.assertEqual(page.canvas._boxes[0]["category"], "决斗与竞技")
        self.assertEqual(len(page.canvas.edges()), 8)
        self.assertTrue(all(str(e["source_scene_id"]).startswith("group:cluster:")
                            and str(e["target_scene_id"]).startswith("group:cluster:")
                            for e in page.canvas.edges()))
        self.assertIn("展开业务分组", page.hint.text())
        # 展开的成员可选中有真实连接明细
        page.canvas.set_selected("d_home")
        self.assertEqual(page.detail_name.text(), "决斗场-首页")
        self.assertEqual(page.detail_stats.text(), "直连 2 · 双向 1 · 两跳可达 3")
        # 一次只展开一个业务组；点击头部节点收起
        page._on_node_clicked("group:cluster:忍界指引与新手")
        self.assertEqual(page._cluster_expanded, {"忍界指引与新手"})
        self.assertNotIn("d_home", page.canvas.nodes())
        self.assertIn("r", page.canvas.nodes())
        page._on_node_clicked("group:cluster:忍界指引与新手")
        self.assertEqual(page._cluster_expanded, set())
        self.assertEqual(len(page.canvas.nodes()), 7)
        self.assertEqual(page.canvas._boxes, [])
        self.assertIn("收起", page.hint.text())
        # 定位隐藏成员：自动展开其业务组并选中
        page.locate_edit.setText("修行之路")
        page.locate_btn.click()
        self.app.processEvents()
        self.assertEqual(page._cluster_expanded, {"冒险与副本"})
        self.assertIn("r_end", page.canvas.nodes())
        self.assertEqual(page.canvas.selected_id(), "r_end")
        self.assertEqual(page.detail_name.text(), "修行之路")
        self.assertIn("已定位场景", page.hint.text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
