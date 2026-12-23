# -*- coding: utf-8 -*-
"""场景资源图画布（M7 S2.2b，对齐旧前端 ResourceGraph.vue 的 canvas 渲染）。

能力（与旧前端一致）：
* 渲染节点（圆角矩形 + 文本）与有向边（箭头）；
* 选中节点的**出边**及其目标节点高亮（出边黄色、目标节点橙色）；
* 未在 TransitionManager 实现的跳转边标红；无底图节点文字黄色；
* 拖拽节点移动、空白处拖拽平移、滚轮以鼠标为锚点缩放（0.2~3）；
* 单击节点选中、双击节点发 ``open_editor(scene_id)``、
  右键节点发 ``context_menu_requested(scene_id, 全局坐标)``。
"""
from __future__ import annotations

import math

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QApplication, QWidget

from ui.resources.theme import COLORS, SEMANTIC_COLORS


MIN_SCALE = 0.2
MAX_SCALE = 3.0
ZOOM_FACTOR = 1.15
NODE_RADIUS = 2.0
ARROW_SIZE = 12.0
#: 节点名称字体在世界坐标下的像素大小（绘制时 font.setPixelSize(14)）
#: 2026-12-21 起节点名称始终绘制（不再按缩放置灰/隐藏，也不在拖拽时跳过）
LABEL_FONT_WORLD_PX = 14.0
#: 首屏初始缩放至少让名称字体在屏幕上达到该像素大小（14×0.857≈12px）
INITIAL_MIN_LABEL_SCREEN_PX = 12.0
INITIAL_MIN_SCALE = INITIAL_MIN_LABEL_SCREEN_PX / LABEL_FONT_WORLD_PX
#: 初始视图比内容 fit 放大的倍数；大图再受 INITIAL_MIN_SCALE 可读性下限托底
INITIAL_ZOOM_FACTOR = 1.8
#: 所有边的统一线宽：悬停/选中只变色，不加粗（太粗会加重密集感）
EDGE_WIDTH = 1.4
#: 无焦点时的边透明度（2026-12-21 用户反馈“未选中状态线太浅”，由 55/85/120 提高）
EDGE_ALPHA_LOW_ZOOM = 130
EDGE_ALPHA_MID_ZOOM = 190
EDGE_ALPHA_HIGH_ZOOM = 220
#: 悬停/选中时：关联边高亮、其余边保留可见但压暗（原 30 提高到 100）
EDGE_ALPHA_FOCUSED = 240
EDGE_ALPHA_DIMMED = 100

NODE_COLORS = {
    "normal": SEMANTIC_COLORS["graph_node_normal"],
    "drag": SEMANTIC_COLORS["graph_node_drag"],
    "highlight": SEMANTIC_COLORS["graph_node_highlight"],
    "path": SEMANTIC_COLORS["graph_node_path"],
    "selected_text": SEMANTIC_COLORS["graph_node_selected_text"],
    "no_base_text": SEMANTIC_COLORS["graph_node_no_base_text"],
    "text": SEMANTIC_COLORS["graph_node_text"],
}
EDGE_COLORS = {
    # 绿=导航边（DB 跳转边 + transition 已注册）；灰=跳转边（无导航实现）；
    # 蓝=学习边（内存候选，未入库）；红不再表示“未实现/数据错误”。
    "nav": SEMANTIC_COLORS["graph_edge_nav"],
    "jump": SEMANTIC_COLORS["graph_edge_jump"],
    "learned": SEMANTIC_COLORS["graph_edge_learned"],
    "selected": SEMANTIC_COLORS["graph_edge_selected"],
    "path": SEMANTIC_COLORS["graph_node_path"],
}


class SceneGraphCanvas(QWidget):
    """力导向场景图画布。"""

    node_selected = Signal(str)             # "" 表示取消选中
    node_clicked = Signal(str)              # 左键点击且未拖拽（用于焦点视图重定中心）
    open_editor_requested = Signal(str)     # 双击节点
    context_menu_requested = Signal(str, QPoint)  # 右键节点（全局坐标）

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setObjectName("SceneGraphCanvas")
        self._nodes: dict[str, dict] = {}
        self._edges: list[dict] = []
        self._order: list[str] = []
        self._selected = ""
        self._hovered = ""
        self._dragging: str | None = None
        self._dragging_offset = QPointF()
        self._panning = False
        self._pan_last = QPointF()
        #: 是否启用选中/悬停关联高亮与最短路径高亮（焦点导航关闭）。
        self._highlight_enabled = True
        self.view_scale = 1.0
        self.view_tx = 0.0
        self.view_ty = 0.0
        #: 筛选后可见节点（None = 全部）
        self._visible: set[str] | None = None
        #: 邻接表：聚焦时 O(1) 判断邻居，避免每个节点扫全部边
        self._adjacency: dict[str, set[str]] = {}
        #: 节点文字字体/裁剪结果缓存（缩放 1.0 时 201 个节点逐个 QFont 很贵）
        self._label_font = QFont()
        self._label_font.setPixelSize(int(LABEL_FONT_WORLD_PX))
        self._edge_label_font = QFont()
        self._edge_label_font.setPixelSize(11)
        self._annotation_font = QFont()
        self._annotation_font.setPixelSize(12)
        self._label_cache: dict[tuple[str, int], str] = {}
        #: 焦点视图：初始居中节点、分区标注、最短路径高亮
        self._center_id = ""
        self._boxes: list[dict] = []
        self._annotations: list[dict] = []
        self._path_nodes: set[str] = set()
        self._path_edges: set[tuple[str, str]] = set()
        self._fit_zoom_factor = INITIAL_ZOOM_FACTOR
        self._fit_anchor = "center"
        #: 点击（未拖动）检测：mousePress 记录节点/起点，mouseRelease 发 node_clicked
        self._press_node = ""
        self._press_pos = QPointF()
        self._drag_moved = False
        self._last_clicked_id = ""
        self._last_clicked_timestamp = -1

    # ---------------------------------------------------------------- 数据
    def set_data(self, nodes: dict[str, dict], edges: list[dict], *,
                 center_id: str = "", boxes: list[dict] | None = None,
                 annotations: list[dict] | None = None,
                 fit_zoom_factor: float | None = None,
                 fit_anchor: str = "center",
                 highlight: bool = True) -> None:
        """替换画布数据；``center_id`` 指定初始居中节点（焦点导航图用）。"""
        self._nodes = nodes
        self._order = list(nodes.keys())
        self._edges = edges
        self._center_id = str(center_id or "")
        self._boxes = list(boxes or [])
        self._annotations = list(annotations or [])
        self._path_nodes = set()
        self._path_edges = set()
        self._fit_zoom_factor = (INITIAL_ZOOM_FACTOR if fit_zoom_factor is None
                                 else float(fit_zoom_factor))
        self._fit_anchor = "content" if fit_anchor == "content" else "center"
        self._highlight_enabled = bool(highlight)
        self._selected = ""
        self._hovered = ""
        self._dragging = None
        self._press_node = ""
        self._drag_moved = False
        self._visible = None
        self._adjacency = {}
        for edge in edges:
            source = str(edge.get("source_scene_id", ""))
            target = str(edge.get("target_scene_id", ""))
            if source and target and source != target:
                self._adjacency.setdefault(source, set()).add(target)
                self._adjacency.setdefault(target, set()).add(source)
        self._label_cache.clear()
        self.view_scale, self.view_tx, self.view_ty = 1.0, 0.0, 0.0
        self.fit_view()

    def nodes(self) -> dict[str, dict]:
        return self._nodes

    def edges(self) -> list[dict]:
        return self._edges

    def selected_id(self) -> str:
        return self._selected

    def hovered_id(self) -> str:
        return self._hovered

    def focus_id(self) -> str:
        """当前聚焦节点：选中优先，其次悬停（用于连线淡显/局部高亮）。"""
        if not self._highlight_enabled:
            return ""
        return self._selected or self._hovered

    def edge_alpha(self, edge: dict, focus: str | None = None) -> int:
        """边的透明度：无焦点保持清晰可见；有焦点时关联边高亮、其余仍可见。

        2026-12-08 用户反馈"中心线条密集没法看"：按焦点区分主次；
        2026-12-21 用户反馈"未选中状态下的线颜色太浅，看得费劲"：提高默认
        透明度（MID 档 85→190）与非关联边透明度（30→100），不再淡到难看清。
        """
        current = self.focus_id() if focus is None else str(focus or "")
        if not current:
            if self.view_scale < 0.5:
                return EDGE_ALPHA_LOW_ZOOM
            if self.view_scale < 1.0:
                return EDGE_ALPHA_MID_ZOOM
            return EDGE_ALPHA_HIGH_ZOOM
        incident = (str(edge.get("source_scene_id", "")) == current
                    or str(edge.get("target_scene_id", "")) == current)
        return EDGE_ALPHA_FOCUSED if incident else EDGE_ALPHA_DIMMED

    def set_filter(self, visible_ids: set[str] | None) -> None:
        """设置可见节点筛选（None=全部）；隐藏节点不画、不可点，fit 只适配可见。"""
        self._visible = None if visible_ids is None else {str(v) for v in visible_ids}
        if self._selected and not self.is_visible(self._selected):
            self._selected = ""
        if self._hovered and not self.is_visible(self._hovered):
            self._hovered = ""
        self.fit_view()
        self.update()

    def is_visible(self, scene_id: str) -> bool:
        return self._visible is None or str(scene_id) in self._visible

    def visible_ids(self) -> set[str]:
        return set(self._nodes) if self._visible is None else set(self._visible)

    def node_display_width(self, node: dict) -> float:
        """节点绘制宽度：始终使用完整宽度，不再在总览/低缩放下压缩长条。"""
        return float(node.get("width") or 60.0)

    def set_selected(self, scene_id: str) -> None:
        self._selected = (scene_id
                          if scene_id in self._nodes and self.is_visible(scene_id)
                          else "")
        self.update()
        self.node_selected.emit(self._selected)

    def center_on_node(self, scene_id: str) -> None:
        """把指定节点移到视口中心（不改变缩放）。"""
        node = self._nodes.get(str(scene_id))
        if node is None or not self.is_visible(str(scene_id)):
            return
        self.view_tx = self.width() / 2.0 - float(node["x"]) * self.view_scale
        self.view_ty = self.height() / 2.0 - float(node["y"]) * self.view_scale
        self.update()

    def fit_nodes(self, node_ids, *, padding: float = 60.0,
                  min_scale: float = MIN_SCALE,
                  max_scale: float = MAX_SCALE) -> None:
        """把指定节点集合（如最短路径）完整适配到视口内并居中。

        只缩小不放大超过 ``max_scale``；受 ``min_scale`` 限制（路径很长时仍保证
        名称可见，允许用户滚轮放大查看细节）。
        """
        ids = [str(sid) for sid in node_ids
               if str(sid) in self._nodes and self.is_visible(str(sid))]
        if not ids:
            return
        width, height = max(1, self.width()), max(1, self.height())
        min_x = min(float(self._nodes[sid]["x"])
                    - self.node_display_width(self._nodes[sid]) / 2.0 for sid in ids)
        max_x = max(float(self._nodes[sid]["x"])
                    + self.node_display_width(self._nodes[sid]) / 2.0 for sid in ids)
        min_y = min(float(self._nodes[sid]["y"])
                    - float(self._nodes[sid].get("height") or 22.0) / 2.0 for sid in ids)
        max_y = max(float(self._nodes[sid]["y"])
                    + float(self._nodes[sid].get("height") or 22.0) / 2.0 for sid in ids)
        span_x = max(max_x - min_x + 2.0 * padding, 1.0)
        span_y = max(max_y - min_y + 2.0 * padding, 1.0)
        scale = min(width / span_x, height / span_y, float(max_scale))
        scale = max(float(min_scale), min(scale, float(max_scale)))
        center_x = (min_x + max_x) / 2.0
        center_y = (min_y + max_y) / 2.0
        self.view_scale = scale
        self.view_tx = width / 2.0 - center_x * scale
        self.view_ty = height / 2.0 - center_y * scale
        self.update()

    def set_path_highlight(self, node_ids=(), edge_keys=()) -> None:
        """最短路径高亮：路径节点/边用橙色且加亮，其余边压暗；传空清除。"""
        if not self._highlight_enabled:
            node_ids, edge_keys = (), ()
        self._path_nodes = {str(item) for item in node_ids}
        self._path_edges = {
            (str(item[0]), str(item[1])) for item in edge_keys if item
            and len(item) >= 2
        }
        self.update()

    def clear_path_highlight(self) -> None:
        self._path_nodes = set()
        self._path_edges = set()
        self.update()

    # ---------------------------------------------------------------- 变换
    def screen_to_world(self, sx: float, sy: float) -> QPointF:
        if self.view_scale <= 0:
            return QPointF(0, 0)
        return QPointF((sx - self.view_tx) / self.view_scale,
                       (sy - self.view_ty) / self.view_scale)

    def fit_view(self, zoom_factor: float | None = None, *,
                 center_id: str = "") -> None:
        """初始视图：内容 fit 后放大，并保证名称字体在首屏可读。

        * 不再要求一屏全图，fit 后放大（上限 1.2）；
        * 初始缩放至少达到 ``INITIAL_MIN_SCALE``（14px 字体→屏幕约 12px）；
        * 视口中心优先对准名为「主场景」的可见节点，否则取可见内容包围盒中心。
        """
        factor = self._fit_zoom_factor if zoom_factor is None else float(zoom_factor)
        visible = [node for scene_id, node in self._nodes.items()
                   if self.is_visible(scene_id)]
        if not visible:
            return
        width, height = max(1, self.width()), max(1, self.height())
        min_x = min(float(node["x"]) - float(node["width"]) / 2 for node in visible)
        max_x = max(float(node["x"]) + float(node["width"]) / 2 for node in visible)
        min_y = min(float(node["y"]) - node["height"] / 2 for node in visible)
        max_y = max(float(node["y"]) + node["height"] / 2 for node in visible)
        # 分区标注也纳入 fit 包围盒，避免首屏/折叠后标注贴边被裁
        if self._annotations:
            metrics = QFontMetrics(self._annotation_font)
            for annotation in self._annotations:
                label = str(annotation.get("text") or "")
                if not label:
                    continue
                ax = float(annotation.get("x", 0.0)) - 6.0
                ay = float(annotation.get("y", 0.0)) - 4.0
                aw = float(metrics.horizontalAdvance(label)) + 14.0
                ah = float(metrics.height()) + 10.0
                min_x, max_x = min(min_x, ax), max(max_x, ax + aw)
                min_y, max_y = min(min_y, ay), max(max_y, ay + ah)
        span_x = max(max_x - min_x + 60, 1.0)
        span_y = max(max_y - min_y + 60, 1.0)
        scale = min(width / span_x, height / span_y, 1.2)
        if not math.isfinite(scale) or scale <= 0:
            scale = 1.0
        zoomed = scale * max(1.0, factor)
        self.view_scale = min(1.2, max(zoomed, INITIAL_MIN_SCALE))
        if self._fit_anchor == "content":
            center_x = (min_x + max_x) / 2.0
            center_y = (min_y + max_y) / 2.0
        else:
            preferred_id = str(center_id or self._center_id or "")
            preferred = next(
                (node for scene_id, node in self._nodes.items()
                 if scene_id == preferred_id and self.is_visible(scene_id)), None)
            main_node = preferred or next(
                (node for node in visible
                 if str(node.get("name") or "") == "主场景"), None)
            if main_node is not None:
                center_x = float(main_node["x"])
                center_y = float(main_node["y"])
            else:
                center_x = (min_x + max_x) / 2.0
                center_y = (min_y + max_y) / 2.0
        self.view_tx = width / 2.0 - center_x * self.view_scale
        self.view_ty = height / 2.0 - center_y * self.view_scale
        self.update()

    def zoom_at(self, sx: float, sy: float, factor: float) -> None:
        new_scale = min(MAX_SCALE, max(MIN_SCALE, self.view_scale * factor))
        if new_scale == self.view_scale:
            return
        self.view_tx = sx - ((sx - self.view_tx) / self.view_scale) * new_scale
        self.view_ty = sy - ((sy - self.view_ty) / self.view_scale) * new_scale
        self.view_scale = new_scale
        self.update()

    def arrow_polygon(self, start: tuple[float, float],
                      end: tuple[float, float]) -> QPolygonF:
        """边箭头（测试可直接检查顶点数/方向），抗锯齿由 paintEvent 统一开启。"""
        angle = math.atan2(end[1] - start[1], end[0] - start[0])
        return QPolygonF([
            QPointF(end[0], end[1]),
            QPointF(end[0] - ARROW_SIZE * math.cos(angle - math.pi / 8),
                    end[1] - ARROW_SIZE * math.sin(angle - math.pi / 8)),
            QPointF(end[0] - ARROW_SIZE * math.cos(angle + math.pi / 8),
                    end[1] - ARROW_SIZE * math.sin(angle + math.pi / 8)),
        ])

    def hit_test(self, sx: float, sy: float) -> str | None:
        world = self.screen_to_world(sx, sy)
        # 逆向遍历：后画的节点在上层
        for scene_id in reversed(self._order):
            node = self._nodes.get(scene_id)
            if node is None or not self.is_visible(scene_id):
                continue
            if (abs(world.x() - float(node["x"])) <= self.node_display_width(node) / 2
                    and abs(world.y() - float(node["y"])) <= node["height"] / 2):
                return scene_id
        return None

    # ---------------------------------------------------------------- 绘制
    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt 接口
        painter = QPainter(self)
        try:
            # 静止/拖拽/平移统一完整绘制：不隐藏边/箭头/标签，也不关闭抗锯齿。
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            painter.fillRect(self.rect(), QColor(COLORS["canvas_bg"]))
            painter.save()
            painter.translate(self.view_tx, self.view_ty)
            painter.scale(self.view_scale, self.view_scale)
            focus = self.focus_id()
            # 可选底框（语义分区范围）绘制在最底层
            for box in self._boxes:
                self._draw_box(painter, box)
            # 先画暗边，再画焦点关联边（保证高亮线在最上层）
            for edge in self._edges:
                source = self._nodes.get(str(edge.get("source_scene_id", "")))
                target = self._nodes.get(str(edge.get("target_scene_id", "")))
                if source is None or target is None:
                    continue
                if not self.is_visible(str(edge.get("source_scene_id", ""))):
                    continue
                if not self.is_visible(str(edge.get("target_scene_id", ""))):
                    continue
                if focus and (str(edge.get("source_scene_id", "")) == focus
                              or str(edge.get("target_scene_id", "")) == focus):
                    continue
                self._draw_edge(painter, source, target, edge)
            if focus:
                for edge in self._edges:
                    source = self._nodes.get(str(edge.get("source_scene_id", "")))
                    target = self._nodes.get(str(edge.get("target_scene_id", "")))
                    if source is None or target is None:
                        continue
                    if not self.is_visible(str(edge.get("source_scene_id", ""))):
                        continue
                    if not self.is_visible(str(edge.get("target_scene_id", ""))):
                        continue
                    if (str(edge.get("source_scene_id", "")) == focus
                            or str(edge.get("target_scene_id", "")) == focus):
                        self._draw_edge(painter, source, target, edge)
            for scene_id in self._order:
                node = self._nodes.get(scene_id)
                if node is not None and self.is_visible(scene_id):
                    self._draw_node(painter, node)
            for annotation in self._annotations:
                self._draw_annotation(painter, annotation)
            painter.restore()
        finally:
            painter.end()

    def _draw_box(self, painter: QPainter, box: dict) -> None:
        rect = QRectF(float(box.get("x", 0.0)), float(box.get("y", 0.0)),
                      float(box.get("width", 0.0)), float(box.get("height", 0.0)))
        if rect.width() <= 0 or rect.height() <= 0:
            return
        color = QColor(str(box.get("color") or COLORS["border"]))
        fill = QColor(color)
        fill.setAlpha(32)
        border = QColor(color)
        border.setAlpha(170)
        painter.save()
        painter.setBrush(fill)
        painter.setPen(QPen(border, 1.4))
        painter.drawRoundedRect(rect, 8.0, 8.0)
        label = str(box.get("label") or "")
        if label:
            painter.setFont(self._annotation_font)
            painter.setPen(QPen(QColor(COLORS["text_secondary"])))
            painter.drawText(rect.adjusted(10.0, 4.0, -8.0, -4.0),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
                             label)
        painter.restore()

    def _draw_annotation(self, painter: QPainter, annotation: dict) -> None:
        text = str(annotation.get("text") or "")
        if not text:
            return
        painter.save()
        painter.setFont(self._annotation_font)
        metrics = painter.fontMetrics()
        text_w = float(metrics.horizontalAdvance(text))
        text_h = float(metrics.height())
        x = float(annotation.get("x", 0.0))
        y = float(annotation.get("y", 0.0))
        rect = QRectF(x - 5.0, y - 3.0, text_w + 12.0, text_h + 8.0)
        background = QColor(COLORS["card_bg"])
        background.setAlpha(210)
        painter.setBrush(background)
        painter.setPen(QPen(QColor(COLORS["border"]), 0.8))
        painter.drawRoundedRect(rect, 4.0, 4.0)
        painter.setPen(QPen(QColor(str(annotation.get("color") or COLORS["text_secondary"]))))
        painter.drawText(rect.adjusted(5.0, 2.0, -4.0, -2.0),
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
        painter.restore()

    def _draw_node(self, painter: QPainter, node: dict) -> None:
        scene_id = str(node.get("id", ""))
        width = self.node_display_width(node)
        height = float(node.get("height") or 22.0)
        x = float(node.get("x") or 0.0) - width / 2
        y = float(node.get("y") or 0.0) - height / 2
        rect = QRectF(x, y, width, height)
        is_selected = scene_id == self._selected
        is_hovered = scene_id == self._hovered
        on_path = scene_id in self._path_nodes
        focus = self.focus_id()
        linked = bool(focus) and scene_id in self._adjacency.get(focus, set())
        highlighted = self._highlight_enabled and (is_selected or linked)
        if on_path and self._highlight_enabled:
            fill = QColor(NODE_COLORS["path"])
        elif highlighted:
            fill = QColor(NODE_COLORS["highlight"])
        elif is_hovered and self._highlight_enabled:
            fill = QColor(NODE_COLORS["drag"])
        elif self._dragging == scene_id:
            fill = QColor(NODE_COLORS["drag"])
        elif node.get("color"):
            fill = QColor(str(node["color"]))
        else:
            fill = QColor(NODE_COLORS["normal"])
        painter.setBrush(fill)
        selected_visible = bool(self._highlight_enabled and is_selected)
        painter.setPen(QPen(QColor(COLORS["danger"] if selected_visible else COLORS["node_border"]),
                            2.5 if selected_visible else 1.2))
        painter.drawRoundedRect(rect, NODE_RADIUS, NODE_RADIUS)
        if highlighted or (on_path and self._highlight_enabled):
            text_color = NODE_COLORS["selected_text"]
        elif not node.get("hasBaseImage"):
            text_color = NODE_COLORS["no_base_text"]
        else:
            text_color = NODE_COLORS["text"]
        painter.setPen(QPen(QColor(text_color)))
        # 节点名称始终绘制：不再按缩放隐藏，拖拽/平移期间也保留文字
        painter.setFont(self._label_font)
        key = (scene_id, int(width))
        text = self._label_cache.get(key)
        if text is None:
            metrics = painter.fontMetrics()
            text = metrics.elidedText(str(node.get("name", "")),
                                      Qt.TextElideMode.ElideRight,
                                      max(1, int(width) - 8))
            self._label_cache[key] = text
        painter.setClipRect(rect.adjusted(2, 0, -2, 0))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
        painter.setClipping(False)

    def edge_style(self, edge: dict) -> tuple[str, int, float]:
        """边的显示样式：(颜色, alpha, 线宽)。

        2026-12-21 用户反馈：悬停/选中时连接线只变色，不改变线宽
        （加粗会让本来就密集的连线更拥挤）。关联边统一用高亮色，其余边保持
        各自语义色；线宽始终为 ``EDGE_WIDTH``。
        """
        focus = self.focus_id()
        incident = bool(focus) and (
            str(edge.get("source_scene_id", "")) == focus
            or str(edge.get("target_scene_id", "")) == focus)
        kind = str(edge.get("kind") or "")
        if kind not in EDGE_COLORS:
            kind = "nav" if edge.get("implemented") else "jump"
        color = EDGE_COLORS["selected"] if incident else EDGE_COLORS[kind]
        alpha = self.edge_alpha(edge)
        if self._path_edges:
            key = (str(edge.get("source_scene_id", "")),
                   str(edge.get("target_scene_id", "")))
            if key in self._path_edges:
                return EDGE_COLORS["path"], 255, EDGE_WIDTH
            color = EDGE_COLORS.get(kind, EDGE_COLORS["nav"])
            alpha = min(alpha, 55)
        return color, alpha, EDGE_WIDTH

    def _draw_edge(self, painter: QPainter, source: dict, target: dict,
                   edge: dict) -> None:
        start = _intersect_rect(source, source["x"], source["y"],
                                target["x"], target["y"],
                                half_w=self.node_display_width(source) / 2)
        end = _intersect_rect(target, target["x"], target["y"],
                              source["x"], source["y"],
                              half_w=self.node_display_width(target) / 2)
        if start is None or end is None:
            return
        # 带 offset 的互反向边沿法线错开，避免两条线/标签重叠
        offset = float(edge.get("offset") or 0.0)
        if offset:
            dx = end[0] - start[0]
            dy = end[1] - start[1]
            length = math.hypot(dx, dy)
            if length > 1e-6:
                nx = -dy / length * offset
                ny = dx / length * offset
                start = (start[0] + nx, start[1] + ny)
                end = (end[0] + nx, end[1] + ny)
        color, alpha, width = self.edge_style(edge)
        edge_color = QColor(color)
        edge_color.setAlpha(alpha)
        pen = QPen(edge_color, width)
        kind = str(edge.get("kind") or "")
        if kind == "learned":
            pen.setStyle(Qt.PenStyle.DashLine)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawLine(QPointF(*start), QPointF(*end))
        # 箭头：缩放过小时只画线不画箭头（4px 小箭头反而是噪点），放大后再显示。
        focused = bool(self.focus_id()) and alpha >= 200
        bidirectional = bool(edge.get("bidirectional"))
        path_edge = bool(self._path_edges) and (
            (str(edge.get("source_scene_id", "")),
             str(edge.get("target_scene_id", ""))) in self._path_edges)
        if self.view_scale >= 0.5 or focused or bidirectional or path_edge:
            arrow_color = QColor(color)
            arrow_color.setAlpha(alpha)
            painter.setBrush(arrow_color)
            painter.setPen(QPen(arrow_color, 0.8, Qt.PenStyle.SolidLine,
                                Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            painter.drawPolygon(self.arrow_polygon(start, end))
            if bidirectional:
                painter.drawPolygon(self.arrow_polygon(end, start))
            painter.setBrush(Qt.BrushStyle.NoBrush)
        label = str(edge.get("label") or "")
        if label:
            middle = ((start[0] + end[0]) / 2.0, (start[1] + end[1]) / 2.0)
            self._draw_edge_label(painter, middle, label, color)

    def _draw_edge_label(self, painter: QPainter, middle: tuple[float, float],
                         label: str, color: str) -> None:
        """聚合边数量标签（小胶囊，世界坐标；不改变统一线宽）。"""
        painter.save()
        painter.setFont(self._edge_label_font)
        metrics = painter.fontMetrics()
        width = float(metrics.horizontalAdvance(label)) + 10.0
        height = float(metrics.height()) + 2.0
        rect = QRectF(middle[0] - width / 2.0, middle[1] - height / 2.0,
                      width, height)
        background = QColor(COLORS["card_bg"])
        background.setAlpha(238)
        border = QColor(color)
        border.setAlpha(190)
        painter.setBrush(background)
        painter.setPen(QPen(border, 0.9))
        painter.drawRoundedRect(rect, 5.0, 5.0)
        painter.setPen(QPen(QColor(COLORS["text"])))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)
        painter.restore()

    # ---------------------------------------------------------------- 事件
    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton:
            return
        position = event.position()
        scene_id = self.hit_test(position.x(), position.y())
        self._press_node = scene_id or ""
        self._press_pos = QPointF(position)
        self._drag_moved = False
        if scene_id:
            self.set_selected(scene_id)
            self._dragging = scene_id
            node = self._nodes[scene_id]
            world = self.screen_to_world(position.x(), position.y())
            self._dragging_offset = QPointF(world.x() - float(node["x"]),
                                            world.y() - float(node["y"]))
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            self.update()
        else:
            if self._selected:
                self.set_selected("")
            self._panning = True
            self._pan_last = position
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        position = event.position()
        if self._dragging:
            if not self._drag_moved:
                delta = position - self._press_pos
                if abs(delta.x()) + abs(delta.y()) >= 4.0:
                    self._drag_moved = True
            node = self._nodes.get(self._dragging)
            if node is not None:
                world = self.screen_to_world(position.x(), position.y())
                node["x"] = world.x() - self._dragging_offset.x()
                node["y"] = world.y() - self._dragging_offset.y()
                self.update()
            return
        if self._panning:
            delta = position - self._pan_last
            self._pan_last = position
            self.view_tx += delta.x()
            self.view_ty += delta.y()
            self.update()
            return
        # 悬停只点亮该节点的连线（节点名本身画在节点上，不再用 tooltip 重复显示）
        scene_id = self.hit_test(position.x(), position.y())
        hovered = scene_id or ""
        if hovered != self._hovered:
            self._hovered = hovered
            if self._highlight_enabled:
                self.update()           # 悬停切换时重绘：只点亮该节点的连线


    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if self._hovered:
            self._hovered = ""
            if self._highlight_enabled:
                self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton:
            return
        clicked = self._press_node
        moved = self._drag_moved
        self._press_node = ""
        self._drag_moved = False
        self._dragging = None
        self._panning = False
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.update()               # 松手后完整重绘（文字/箭头恢复）
        if clicked and not moved and clicked in self._nodes:
            self._last_clicked_id = clicked
            self._last_clicked_timestamp = event.timestamp()
            self.node_clicked.emit(clicked)
        elif not clicked:
            self._last_clicked_id = ""
            self._last_clicked_timestamp = -1

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton:
            return
        position = event.position()
        # 焦点视图第一次点击可能已重定中心/重排；双击沿用刚点击的场景，避免打开错节点
        elapsed = event.timestamp() - self._last_clicked_timestamp
        if (self._last_clicked_id in self._nodes
                and 0 <= elapsed <= QApplication.doubleClickInterval()):
            scene_id = self._last_clicked_id
        else:
            scene_id = self.hit_test(position.x(), position.y())
        if scene_id:
            self.set_selected(scene_id)
            self.open_editor_requested.emit(scene_id)

    def contextMenuEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        position = event.pos()
        scene_id = self.hit_test(position.x(), position.y())
        if scene_id:
            self.set_selected(scene_id)
            self.context_menu_requested.emit(scene_id, event.globalPos())
            event.accept()
            return
        event.ignore()

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        angle = event.angleDelta().y()
        if angle == 0:
            return
        position = event.position()
        factor = ZOOM_FACTOR if angle > 0 else 1.0 / ZOOM_FACTOR
        self.zoom_at(position.x(), position.y(), factor)


def _intersect_rect(node: dict, cx1: float, cy1: float,
                    cx2: float, cy2: float,
                    half_w: float | None = None) -> tuple[float, float] | None:
    """从节点中心向目标方向的射线与节点矩形边界的交点（旧前端 intersectRect）。"""
    half_w = (float(half_w) if half_w is not None
              else float(node.get("width") or 60.0) / 2)
    half_h = float(node.get("height") or 22.0) / 2
    dx = cx2 - cx1
    dy = cy2 - cy1
    if dx == 0 and dy == 0:
        return (cx1, cy1)
    t = math.inf
    if dx != 0:
        tx = ((node["x"] + half_w - cx1) / dx if dx > 0
              else (node["x"] - half_w - cx1) / dx)
        if tx >= 0:
            t = min(t, tx)
    if dy != 0:
        ty = ((node["y"] + half_h - cy1) / dy if dy > 0
              else (node["y"] - half_h - cy1) / dy)
        if ty >= 0:
            t = min(t, ty)
    if not math.isfinite(t):
        return None
    return (cx1 + dx * t, cy1 + dy * t)


__all__ = ["SceneGraphCanvas", "NODE_COLORS", "EDGE_COLORS",
           "MIN_SCALE", "MAX_SCALE", "ZOOM_FACTOR", "ARROW_SIZE",
           "EDGE_WIDTH", "EDGE_ALPHA_LOW_ZOOM", "EDGE_ALPHA_MID_ZOOM",
           "EDGE_ALPHA_HIGH_ZOOM", "EDGE_ALPHA_FOCUSED", "EDGE_ALPHA_DIMMED",
           "LABEL_FONT_WORLD_PX",
           "INITIAL_MIN_LABEL_SCREEN_PX", "INITIAL_MIN_SCALE",
           "INITIAL_ZOOM_FACTOR"]
