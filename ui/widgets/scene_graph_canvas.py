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
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from ui.resources.theme import COLORS


MIN_SCALE = 0.2
MAX_SCALE = 3.0
ZOOM_FACTOR = 1.15
NODE_RADIUS = 2.0
ARROW_SIZE = 12.0
#: 文字高度在屏幕上小于该值时不画名称（一屏 200 节点时避免糊成一片），悬停看名称
LABEL_MIN_SCREEN_H = 9.0

NODE_COLORS = {
    "normal": "#4682B4",
    "drag": "#39C5BB",
    "highlight": "#f0a020",
    "selected_text": "#2080f0",
    "no_base_text": "#f5c518",
    "text": "#ffffff",
}
EDGE_COLORS = {
    "implemented": "#696969",
    "missing": "#e53935",
    "selected": "#f5c518",
}


class SceneGraphCanvas(QWidget):
    """力导向场景图画布。"""

    node_selected = Signal(str)             # "" 表示取消选中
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
        self.view_scale = 1.0
        self.view_tx = 0.0
        self.view_ty = 0.0

    # ---------------------------------------------------------------- 数据
    def set_data(self, nodes: dict[str, dict], edges: list[dict]) -> None:
        self._nodes = nodes
        self._order = list(nodes.keys())
        self._edges = edges
        self._selected = ""
        self._hovered = ""
        self._dragging = None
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
        return self._selected or self._hovered

    def edge_alpha(self, edge: dict, focus: str | None = None) -> int:
        """边的透明度：无焦点总览淡显；有焦点时关联边醒目、其余进一步压暗。

        2026-12-08 用户反馈"中心线条密集没法看"：一屏 200 节点时不再平均用力，
        悬停/选中哪个节点就只把它的连线点亮，其余降到接近背景色。
        """
        current = self.focus_id() if focus is None else str(focus or "")
        if not current:
            return 55 if self.view_scale < 0.5 else 120
        incident = (str(edge.get("source_scene_id", "")) == current
                    or str(edge.get("target_scene_id", "")) == current)
        return 230 if incident else 30

    def set_selected(self, scene_id: str) -> None:
        self._selected = scene_id if scene_id in self._nodes else ""
        self.update()
        self.node_selected.emit(self._selected)

    # ---------------------------------------------------------------- 变换
    def screen_to_world(self, sx: float, sy: float) -> QPointF:
        if self.view_scale <= 0:
            return QPointF(0, 0)
        return QPointF((sx - self.view_tx) / self.view_scale,
                       (sy - self.view_ty) / self.view_scale)

    def fit_view(self) -> None:
        if not self._nodes:
            return
        width, height = max(1, self.width()), max(1, self.height())
        min_x = min(float(node["x"]) - node["width"] / 2 for node in self._nodes.values())
        max_x = max(float(node["x"]) + node["width"] / 2 for node in self._nodes.values())
        min_y = min(float(node["y"]) - node["height"] / 2 for node in self._nodes.values())
        max_y = max(float(node["y"]) + node["height"] / 2 for node in self._nodes.values())
        span_x = max(max_x - min_x + 60, 1.0)
        span_y = max(max_y - min_y + 60, 1.0)
        scale = min(width / span_x, height / span_y, 1.2)
        if not math.isfinite(scale) or scale <= 0:
            scale = 1.0
        self.view_scale = scale
        self.view_tx = (width - (max_x + min_x) * scale) / 2.0
        self.view_ty = (height - (max_y + min_y) * scale) / 2.0
        self.update()

    def zoom_at(self, sx: float, sy: float, factor: float) -> None:
        new_scale = min(MAX_SCALE, max(MIN_SCALE, self.view_scale * factor))
        if new_scale == self.view_scale:
            return
        self.view_tx = sx - ((sx - self.view_tx) / self.view_scale) * new_scale
        self.view_ty = sy - ((sy - self.view_ty) / self.view_scale) * new_scale
        self.view_scale = new_scale
        self.update()

    def labels_visible(self, scale: float | None = None) -> bool:
        """当前缩放下是否值得画节点名称（屏幕高度 < 9px 时只画色块）。"""
        value = self.view_scale if scale is None else float(scale)
        return value * 22.0 >= LABEL_MIN_SCREEN_H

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
            if node is None:
                continue
            if (abs(world.x() - float(node["x"])) <= node["width"] / 2
                    and abs(world.y() - float(node["y"])) <= node["height"] / 2):
                return scene_id
        return None

    # ---------------------------------------------------------------- 绘制
    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt 接口
        painter = QPainter(self)
        try:
            # 2026-12-08 用户反馈"箭头线条有锯齿"：边/箭头/节点统一抗锯齿
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
            painter.fillRect(self.rect(), QColor(COLORS["canvas_bg"]))
            painter.save()
            painter.translate(self.view_tx, self.view_ty)
            painter.scale(self.view_scale, self.view_scale)
            focus = self.focus_id()
            # 先画暗边，再画焦点关联边（保证高亮线在最上层）
            for edge in self._edges:
                source = self._nodes.get(str(edge.get("source_scene_id", "")))
                target = self._nodes.get(str(edge.get("target_scene_id", "")))
                if source is None or target is None:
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
                    if (str(edge.get("source_scene_id", "")) == focus
                            or str(edge.get("target_scene_id", "")) == focus):
                        self._draw_edge(painter, source, target, edge)
            for scene_id in self._order:
                node = self._nodes.get(scene_id)
                if node is not None:
                    self._draw_node(painter, node)
            painter.restore()
        finally:
            painter.end()

    def _draw_node(self, painter: QPainter, node: dict) -> None:
        scene_id = str(node.get("id", ""))
        width = float(node.get("width") or 60.0)
        height = float(node.get("height") or 22.0)
        x = float(node.get("x") or 0.0) - width / 2
        y = float(node.get("y") or 0.0) - height / 2
        rect = QRectF(x, y, width, height)
        is_selected = scene_id == self._selected
        is_hovered = scene_id == self._hovered
        focus = self.focus_id()
        linked = bool(focus) and any(
            str(edge.get("source_scene_id", "")) == focus
            and str(edge.get("target_scene_id", "")) == scene_id
            for edge in self._edges)
        highlighted = is_selected or linked
        if highlighted:
            fill = QColor(NODE_COLORS["highlight"])
        elif is_hovered:
            fill = QColor(NODE_COLORS["drag"])
        elif self._dragging == scene_id:
            fill = QColor(NODE_COLORS["drag"])
        else:
            fill = QColor(NODE_COLORS["normal"])
        painter.setBrush(fill)
        painter.setPen(QPen(QColor(COLORS["danger"] if is_selected else COLORS["node_border"]),
                            2.5 if is_selected else 1.2))
        painter.drawRoundedRect(rect, NODE_RADIUS, NODE_RADIUS)
        if highlighted:
            text_color = NODE_COLORS["selected_text"]
        elif not node.get("hasBaseImage"):
            text_color = NODE_COLORS["no_base_text"]
        else:
            text_color = NODE_COLORS["text"]
        painter.setPen(QPen(QColor(text_color)))
        if not self.labels_visible():
            return                          # 一屏 200 节点：缩太小就只画色块，悬停看名称
        font = QFont()
        font.setPixelSize(max(10, int(14 * 1.0)))
        painter.setFont(font)
        metrics = painter.fontMetrics()
        text = metrics.elidedText(str(node.get("name", "")),
                                  Qt.TextElideMode.ElideRight,
                                  max(1, int(width) - 8))
        painter.setClipRect(rect.adjusted(2, 0, -2, 0))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
        painter.setClipping(False)

    def _draw_edge(self, painter: QPainter, source: dict, target: dict,
                   edge: dict) -> None:
        start = _intersect_rect(source, source["x"], source["y"],
                                target["x"], target["y"])
        end = _intersect_rect(target, target["x"], target["y"],
                              source["x"], source["y"])
        if start is None or end is None:
            return
        selected = (bool(self._selected)
                    and str(edge.get("source_scene_id", "")) == self._selected)
        if selected:
            color = EDGE_COLORS["selected"]
        elif edge.get("implemented") is False:
            color = EDGE_COLORS["missing"]
        else:
            color = EDGE_COLORS["implemented"]
        edge_color = QColor(color)
        # 分级淡显：无焦点总览≈55；悬停/选中时关联边 230、其余 30
        alpha = self.edge_alpha(edge)
        edge_color.setAlpha(alpha)
        focused = bool(self.focus_id()) and alpha >= 200
        width = 2.4 if focused else (2.6 if selected else 1.4)
        pen = QPen(edge_color, width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawLine(QPointF(*start), QPointF(*end))
        # 箭头：缩放过小时只画线不画箭头（4px 小箭头反而是噪点），放大后再显示
        if self.view_scale >= 0.5 or focused:
            arrow_color = QColor(color)
            arrow_color.setAlpha(alpha)
            painter.setBrush(arrow_color)
            painter.setPen(QPen(arrow_color, 0.8, Qt.PenStyle.SolidLine,
                                Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            painter.drawPolygon(self.arrow_polygon(start, end))
            painter.setBrush(Qt.BrushStyle.NoBrush)

    # ---------------------------------------------------------------- 事件
    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton:
            return
        position = event.position()
        scene_id = self.hit_test(position.x(), position.y())
        if scene_id:
            self.set_selected(scene_id)
            self._dragging = scene_id
            node = self._nodes[scene_id]
            world = self.screen_to_world(position.x(), position.y())
            self._dragging_offset = QPointF(world.x() - float(node["x"]),
                                            world.y() - float(node["y"]))
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        else:
            if self._selected:
                self.set_selected("")
            self._panning = True
            self._pan_last = position
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        position = event.position()
        if self._dragging:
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
        # 语义缩放时名称靠悬停 tooltip 显示（选中/双击仍是主操作）
        scene_id = self.hit_test(position.x(), position.y())
        hovered = scene_id or ""
        if hovered != self._hovered:
            self._hovered = hovered
            self.update()               # 悬停切换时重绘：只点亮该节点的连线
        node = self._nodes.get(hovered) or {}
        self.setToolTip(str(node.get("name", "")) if hovered else "")

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if self._hovered:
            self._hovered = ""
            self.setToolTip("")
            self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self._dragging = None
        self._panning = False
        self.setCursor(Qt.CursorShape.ArrowCursor)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton:
            return
        position = event.position()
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
                    cx2: float, cy2: float) -> tuple[float, float] | None:
    """从节点中心向目标方向的射线与节点矩形边界的交点（旧前端 intersectRect）。"""
    half_w = float(node.get("width") or 60.0) / 2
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
           "LABEL_MIN_SCREEN_H"]
