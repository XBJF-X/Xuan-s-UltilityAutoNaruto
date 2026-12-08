# -*- coding: utf-8 -*-
"""Ratio 点选弹窗（M7 S2.2b，对齐旧前端 ``components/RatioDialog.vue``）。

旧前端语义（必须保持一致）：
* 标题「设置 Ratio（点击元素图片选择位置）」；
* 展示的是**元素图片**（不是场景底图）；
* 鼠标移动实时预览 `Ratio: (x, y)`，并画红色十字；
* 点击任意位置取 `x/显示宽, y/显示高`，**允许 <0 或 >1**（相对元素图片，越界有效）；
* 「确定」在没点过图前禁用；确定后回调节点到页面（页面立即保存该元素）。

Qt 实现：``RatioPickArea`` 负责绘制/拾取，``RatioDialog`` 负责按钮与结果。
"""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from ui.resources.theme import COLORS, px
from ui.widgets.common import set_prop, text_button
from ui.widgets.controls import DenseDialog

#: 图片展示区最大尺寸（旧前端 max-height 480，640px 弹窗）
PICK_AREA_SIZE = (600, 420)


class RatioPickArea(QWidget):
    """元素图片 + 十字拾取区（点击位置换算成 Ratio，允许越界）。"""

    picked = Signal(float, float)
    moved = Signal(float, float)

    def __init__(self, pixmap: QPixmap | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pixmap = pixmap
        self._image_rect = QRectF()
        self._mark: QPointF | None = None
        self._ratio = (0.5, 0.5)
        self.setMinimumSize(px(PICK_AREA_SIZE[0]), px(PICK_AREA_SIZE[1]))
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)

    # ---------------------------------------------------------------- 数据
    def set_pixmap(self, pixmap: QPixmap | None) -> None:
        self._pixmap = pixmap
        self._compute_image_rect()
        self.update()

    def has_image(self) -> bool:
        return self._pixmap is not None and not self._pixmap.isNull()

    def image_rect(self) -> QRectF:
        return QRectF(self._image_rect)

    def ratio(self) -> tuple[float, float]:
        return self._ratio

    def mark(self) -> QPointF | None:
        return self._mark

    def _compute_image_rect(self) -> None:
        if not self.has_image():
            self._image_rect = QRectF()
            return
        area = QRectF(self.rect()).adjusted(px(8), px(8), -px(8), -px(8))
        pixmap_size = self._pixmap.size()
        scale = min(area.width() / pixmap_size.width(),
                    area.height() / pixmap_size.height())
        width = pixmap_size.width() * scale
        height = pixmap_size.height() * scale
        self._image_rect = QRectF(area.x() + (area.width() - width) / 2,
                                  area.y() + (area.height() - height) / 2,
                                  width, height)

    # ---------------------------------------------------------------- 拾取
    def ratio_at(self, position: QPointF) -> tuple[float, float]:
        """屏幕坐标 → Ratio；以图片显示矩形为基准，允许 <0 / >1。"""
        if self._image_rect.width() <= 0 or self._image_rect.height() <= 0:
            return (0.5, 0.5)
        ratio_x = (position.x() - self._image_rect.x()) / self._image_rect.width()
        ratio_y = (position.y() - self._image_rect.y()) / self._image_rect.height()
        return (round(ratio_x, 3), round(ratio_y, 3))

    def pick_at(self, position: QPointF) -> tuple[float, float]:
        if not self.has_image():
            return self._ratio
        self._ratio = self.ratio_at(position)
        self._mark = QPointF(position)
        self.update()
        self.picked.emit(*self._ratio)
        return self._ratio

    # ---------------------------------------------------------------- 绘制
    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        super().resizeEvent(event)
        self._compute_image_rect()

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt 接口
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), QColor(COLORS["page_bg"]))
            if self.has_image():
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                painter.drawPixmap(self._image_rect, self._pixmap,
                                   QRectF(self._pixmap.rect()))
            else:
                painter.setPen(QPen(QColor(COLORS["text_tertiary"]), 1))
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                                 "元素图片不存在")
            if self._mark is not None:
                painter.setPen(QPen(QColor(COLORS["danger"]), px(2)))
                size = px(20)
                painter.drawLine(QPointF(self._mark.x() - size / 2, self._mark.y()),
                                 QPointF(self._mark.x() + size / 2, self._mark.y()))
                painter.drawLine(QPointF(self._mark.x(), self._mark.y() - size / 2),
                                 QPointF(self._mark.x(), self._mark.y() + size / 2))
        finally:
            painter.end()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        position = event.position()
        if self.has_image():
            self._ratio = self.ratio_at(position)
            self._mark = QPointF(position)
            self.update()
            self.moved.emit(*self._ratio)

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        if event.button() == Qt.MouseButton.LeftButton and self.has_image():
            self.pick_at(event.position())


class RatioDialog(DenseDialog):
    """设置 Ratio：点击元素图片选择位置。"""

    def __init__(self, pixmap: QPixmap | None = None,
                 current: tuple[float, float] = (0.5, 0.5),
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("设置 Ratio（点击元素图片选择位置）")
        self.resize(px(640), px(580))
        self._picked = False
        self._ratio = (float(current[0]), float(current[1]))

        root = QVBoxLayout(self)
        root.setContentsMargins(px(14), px(12), px(14), px(12))
        root.setSpacing(px(8))
        self.area = RatioPickArea(pixmap)
        self.area.moved.connect(self._on_moved)
        self.area.picked.connect(self._on_picked)
        root.addWidget(self.area, 1)
        info = QHBoxLayout()
        self.ratio_label = QLabel("Ratio: (0.50, 0.50)")
        set_prop(self.ratio_label, "tag", "info")
        info.addWidget(self.ratio_label)
        self.tip = QLabel("点击图片上任意位置（可超出图片边缘，允许大于 1 或负数）")
        self.tip.setProperty("role", "tertiary")
        info.addWidget(self.tip, 1)
        root.addLayout(info)
        footer = QHBoxLayout()
        footer.addStretch(1)
        cancel = text_button("取消")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        self.ok_btn = text_button("确定", None, "primary")
        self.ok_btn.setEnabled(False)
        self.ok_btn.clicked.connect(self.accept)
        footer.addWidget(self.ok_btn)
        root.addLayout(footer)

    # ---------------------------------------------------------------- 事件
    def _on_moved(self, ratio_x: float, ratio_y: float) -> None:
        self.ratio_label.setText(f"Ratio: ({ratio_x:.2f}, {ratio_y:.2f})")

    def _on_picked(self, ratio_x: float, ratio_y: float) -> None:
        self._picked = True
        self._ratio = (ratio_x, ratio_y)
        self.ratio_label.setText(f"Ratio: ({ratio_x:.2f}, {ratio_y:.2f})")
        self.ok_btn.setEnabled(True)

    # ---------------------------------------------------------------- 结果
    def picked(self) -> bool:
        return self._picked

    def ratio(self) -> tuple[float, float]:
        return self._ratio


__all__ = ["RatioDialog", "RatioPickArea", "PICK_AREA_SIZE"]
