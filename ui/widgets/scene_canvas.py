# -*- coding: utf-8 -*-
"""场景编辑器画布（M7 S2.2a，对齐旧前端 ResourceSceneEditor 的 canvas 绘制）。

职责：
* 底图显示：``fit`` 等比缩放居中（world=底图像素 → canvas），叠加 ``view``
  缩放/平移（滚轮 0.2~3、拖拽平移）；
* 无底图时画白色 1600×900 占位块（与旧前端一致，"无底图(白色占位)"）；
* 绘制选中元素标注（旧前端 ``drawElement`` 语义）：
  IMG=ROI 矩形+附着点、COORDINATE=十字、OCR=ROI 矩形；选中一律红色；
* 拖入 PNG 文件 → ``base_image_dropped`` 信号（页面负责上传）；
* 交互模式（S2.2b）：``set_mode("roi")`` 拖拽框选 ROI（实时预览虚线框）、
  ``set_mode("coordinate")`` 点击底图拾取坐标；结果通过
  ``roi_selected(x,y,w,h)`` / ``coordinate_picked(x,y)`` 信号回传（底图像素坐标）。
"""
from __future__ import annotations

import os

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QWidget

from ui.resources.theme import COLORS, SEMANTIC_RGBA, px

#: 元素类型（与后端 ElementType 对齐）
ELEMENT_TYPE_IMG = 0
ELEMENT_TYPE_COORDINATE = 1
ELEMENT_TYPE_OCR = 2

MIN_SCALE = 0.2
MAX_SCALE = 3.0
ZOOM_FACTOR = 1.15


class SceneCanvas(QWidget):
    """底图 + 元素标注画布。"""

    base_image_dropped = Signal(str)          # 拖入的图片文件路径
    view_changed = Signal()
    roi_selected = Signal(int, int, int, int)  # ROI 框选完成（底图像素坐标）
    coordinate_picked = Signal(int, int)       # 坐标点选完成（底图像素坐标）
    mode_changed = Signal(object)              # None / "roi" / "coordinate"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setMouseTracking(True)
        self.setObjectName("SceneCanvas")
        self._pixmap: QPixmap | None = None
        self._base_w = 1600
        self._base_h = 900
        self._element: dict | None = None
        # fit：world(底图像素) → canvas 坐标（不含 view 变换）
        self.fit_scale = 1.0
        self.fit_ox = 0.0
        self.fit_oy = 0.0
        # view：canvas 上的缩放/平移（滚轮+拖拽）
        self.view_scale = 1.0
        self.view_tx = 0.0
        self.view_ty = 0.0
        self._panning = False
        self._pan_last = QPointF()
        # 交互模式（S2.2b）：None 普通（拖拽平移）/ "roi" 框选 / "coordinate" 点选
        self._mode: str | None = None
        self._roi_start: QPointF | None = None
        self._roi_preview: QRectF | None = None

    # ---------------------------------------------------------------- 数据
    def set_base_image(self, pixmap: QPixmap | None) -> None:
        self._pixmap = pixmap
        if pixmap is not None and not pixmap.isNull():
            self._base_w = max(1, pixmap.width())
            self._base_h = max(1, pixmap.height())
        else:
            self._base_w, self._base_h = 1600, 900
        self.view_scale, self.view_tx, self.view_ty = 1.0, 0.0, 0.0
        self._compute_fit()
        self.update()
        self.view_changed.emit()

    def set_display_size(self, width: int, height: int) -> None:
        """无底图时的占位尺寸（默认 1600×900）。"""
        self._base_w, self._base_h = max(1, int(width)), max(1, int(height))
        self._compute_fit()
        self.update()

    def base_size(self) -> tuple[int, int]:
        return self._base_w, self._base_h

    def has_base_image(self) -> bool:
        return self._pixmap is not None and not self._pixmap.isNull()

    def base_image(self) -> QPixmap | None:
        return self._pixmap

    def set_selected_element(self, element: dict | None) -> None:
        self._element = element
        self.update()

    def selected_element(self) -> dict | None:
        return self._element

    # ---------------------------------------------------------------- 模式
    def set_mode(self, mode: str | None) -> None:
        """切换交互模式：None（平移）/ "roi"（框选）/ "coordinate"（点选）。"""
        self._mode = mode
        self._roi_start = None
        self._roi_preview = None
        if mode in ("roi", "coordinate"):
            self.setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.update()
        self.mode_changed.emit(mode)

    def mode(self) -> str | None:
        return self._mode

    def begin_selection(self, sx: float, sy: float) -> None:
        """开始框选/点选（屏幕坐标）；coordinate 模式按下即完成拾取。"""
        world = self.canvas_to_world(sx, sy)
        if self._mode == "roi":
            self._roi_start = world
            self._roi_preview = None
            self.update()
        elif self._mode == "coordinate":
            self.coordinate_picked.emit(int(round(world.x())), int(round(world.y())))
            self.set_mode(None)

    def update_selection(self, sx: float, sy: float) -> None:
        if self._mode != "roi" or self._roi_start is None:
            return
        current = self.canvas_to_world(sx, sy)
        x1, y1 = self._roi_start.x(), self._roi_start.y()
        x2, y2 = current.x(), current.y()
        self._roi_preview = QRectF(QPointF(min(x1, x2), min(y1, y2)),
                                   QPointF(max(x1, x2), max(y1, y2)))
        self.update()

    def finish_selection(self, sx: float, sy: float) -> None:
        if self._mode != "roi" or self._roi_start is None:
            return
        self.update_selection(sx, sy)
        preview = self._roi_preview
        self._roi_start = None
        self._roi_preview = None
        self.set_mode(None)
        if preview is None or preview.width() < 2 or preview.height() < 2:
            return
        self.roi_selected.emit(int(round(preview.x())), int(round(preview.y())),
                               int(round(preview.width())),
                               int(round(preview.height())))

    def cancel_selection(self) -> None:
        self._roi_start = None
        self._roi_preview = None
        self.update()

    # ---------------------------------------------------------------- 变换
    def _compute_fit(self) -> None:
        cw, ch = max(1, self.width()), max(1, self.height())
        scale = min(cw / self._base_w, ch / self._base_h)
        self.fit_scale = scale
        self.fit_ox = (cw - self._base_w * scale) / 2.0
        self.fit_oy = (ch - self._base_h * scale) / 2.0

    def world_to_canvas(self, x: float, y: float) -> QPointF:
        return QPointF(
            (self.fit_ox + x * self.fit_scale) * self.view_scale + self.view_tx,
            (self.fit_oy + y * self.fit_scale) * self.view_scale + self.view_ty)

    def canvas_to_world(self, sx: float, sy: float) -> QPointF:
        if self.fit_scale <= 0 or self.view_scale <= 0:
            return QPointF(0, 0)
        cx = (sx - self.view_tx) / self.view_scale
        cy = (sy - self.view_ty) / self.view_scale
        return QPointF((cx - self.fit_ox) / self.fit_scale,
                       (cy - self.fit_oy) / self.fit_scale)

    def zoom_at(self, sx: float, sy: float, factor: float) -> None:
        """以屏幕点 (sx, sy) 为锚点缩放（旧前端 onWheel 的公式）。"""
        new_scale = min(MAX_SCALE, max(MIN_SCALE, self.view_scale * factor))
        if new_scale == self.view_scale:
            return
        self.view_tx = sx - ((sx - self.view_tx) / self.view_scale) * new_scale
        self.view_ty = sy - ((sy - self.view_ty) / self.view_scale) * new_scale
        self.view_scale = new_scale
        self.update()
        self.view_changed.emit()

    def reset_view(self) -> None:
        self.view_scale, self.view_tx, self.view_ty = 1.0, 0.0, 0.0
        self.update()
        self.view_changed.emit()

    # ---------------------------------------------------------------- 绘制
    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt 接口
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), QColor(COLORS["page_bg"]))
            self._draw_base_image(painter)
            self._draw_element(painter)
            self._draw_roi_preview(painter)
        finally:
            painter.end()

    def _draw_base_image(self, painter: QPainter) -> None:
        top_left = self.world_to_canvas(0, 0)
        width = self._base_w * self.fit_scale * self.view_scale
        height = self._base_h * self.fit_scale * self.view_scale
        target = QRectF(top_left.x(), top_left.y(), width, height)
        if self.has_base_image():
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.drawPixmap(target, self._pixmap, QRectF(self._pixmap.rect()))
        else:
            painter.fillRect(target, QColor(COLORS["card_bg"]))
            painter.setPen(QPen(QColor(COLORS["border"]), 1))
            painter.drawRect(target)

    def _draw_roi_preview(self, painter: QPainter) -> None:
        preview = self._roi_preview
        if preview is None:
            return
        top_left = self.world_to_canvas(preview.x(), preview.y())
        bottom_right = self.world_to_canvas(preview.x() + preview.width(),
                                            preview.y() + preview.height())
        rect = QRectF(top_left, bottom_right)
        pen = QPen(QColor(COLORS["danger"]), px(2))
        pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(pen)
        painter.fillRect(rect, QColor(*SEMANTIC_RGBA["roi_overlay"]))
        painter.drawRect(rect)

    def _draw_element(self, painter: QPainter) -> None:
        element = self._element
        if not element:
            return
        element_type = int(element.get("element_type") or 0)
        # 选中一律红色（旧前端 drawElement(high=True)）
        color = QColor(COLORS["danger"])
        painter.setPen(QPen(color, px(2)))
        roi_x = int(element.get("roi_x") or 0)
        roi_y = int(element.get("roi_y") or 0)
        roi_w = int(element.get("roi_width") or 0)
        roi_h = int(element.get("roi_height") or 0)
        if element_type in (ELEMENT_TYPE_IMG, ELEMENT_TYPE_OCR):
            p1 = self.world_to_canvas(roi_x, roi_y)
            p2 = self.world_to_canvas(roi_x + roi_w, roi_y + roi_h)
            rect = QRectF(p1, p2)
            painter.fillRect(rect, QColor(*SEMANTIC_RGBA["roi_overlay"]))
            painter.drawRect(rect)
            label = ("IMG" if element_type == ELEMENT_TYPE_IMG else "OCR")
            if element.get("symbol"):
                label += "·点击"
            painter.setPen(QPen(color, 1))
            painter.drawText(QPointF(p1.x(), max(0.0, p1.y() - px(6))),
                             f"{label} {element.get('name', '')}")
            if element_type == ELEMENT_TYPE_IMG:
                ratio_x = float(element.get("ratio_x") or 0.5)
                ratio_y = float(element.get("ratio_y") or 0.5)
                attach = self.world_to_canvas(roi_x + roi_w * ratio_x,
                                              roi_y + roi_h * ratio_y)
                painter.setBrush(color)
                painter.drawEllipse(attach, px(5), px(5))
                painter.setBrush(Qt.BrushStyle.NoBrush)
        else:
            # COORDINATE：十字 + 中心点 + 文字
            point = self.world_to_canvas(int(element.get("coordinate_x") or 0),
                                         int(element.get("coordinate_y") or 0))
            radius = px(7)
            painter.drawLine(QPointF(point.x() - radius, point.y()),
                             QPointF(point.x() + radius, point.y()))
            painter.drawLine(QPointF(point.x(), point.y() - radius),
                             QPointF(point.x(), point.y() + radius))
            painter.setBrush(color)
            painter.drawEllipse(point, px(2.5), px(2.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(color, 1))
            painter.drawText(QPointF(point.x() + radius + px(4), point.y()),
                             f"坐标 {element.get('name', '')}")

    # ---------------------------------------------------------------- 事件
    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        super().resizeEvent(event)
        self._compute_fit()
        self.update()

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        angle = event.angleDelta().y()
        if angle == 0:
            return
        position = event.position()
        factor = ZOOM_FACTOR if angle > 0 else 1.0 / ZOOM_FACTOR
        self.zoom_at(position.x(), position.y(), factor)

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton:
            return
        if self._mode in ("roi", "coordinate"):
            position = event.position()
            self.begin_selection(position.x(), position.y())
            return
        self._panning = True
        self._pan_last = event.position()
        self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if self._mode == "roi":
            position = event.position()
            self.update_selection(position.x(), position.y())
            return
        if self._panning:
            delta = event.position() - self._pan_last
            self._pan_last = event.position()
            self.view_tx += delta.x()
            self.view_ty += delta.y()
            self.update()
            self.view_changed.emit()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() != Qt.MouseButton.LeftButton:
            return
        if self._mode == "roi":
            position = event.position()
            self.finish_selection(position.x(), position.y())
            return
        self._panning = False
        self.setCursor(Qt.CursorShape.OpenHandCursor)

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if path and os.path.isfile(path) and path.lower().endswith(".png"):
                self.base_image_dropped.emit(path)
                event.acceptProposedAction()
                return
        event.ignore()


__all__ = ["SceneCanvas", "ELEMENT_TYPE_IMG", "ELEMENT_TYPE_COORDINATE",
           "ELEMENT_TYPE_OCR", "MIN_SCALE", "MAX_SCALE", "ZOOM_FACTOR"]
