# -*- coding: utf-8 -*-
"""自定义勾选框：方形 + 初音色对勾（用户 2026-12-09 反馈 7）。

QCheckBox 的 ``::indicator`` 只能画"整块填充的方块"，用户要求改成：
* 一个方形边框；
* 选中时在方框内画 **初音色** 对勾（不填充整块颜色）；
* 如果旁边文字只是"开启/关闭"这类冗余信息，则不带文字（由调用方传空 text）。
"""
from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QAbstractButton, QWidget

from ui.resources.theme import COLORS, px


class CheckMark(QAbstractButton):
    """方形勾选框（无 QCheckBox 样式依赖）。"""

    BOX = 18
    GAP = 6

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setText(text)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._hover = False

    # ---- 尺寸 ----
    def _box_size(self) -> int:
        return px(self.BOX)

    def _gap(self) -> int:
        return px(self.GAP) if self.text() else 0

    def sizeHint(self) -> QSize:  # noqa: N802
        box = self._box_size()
        width = box + self._gap()
        if self.text():
            width += self.fontMetrics().horizontalAdvance(self.text())
        height = max(box, self.fontMetrics().height())
        return QSize(width, height)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.sizeHint()

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        self.updateGeometry()
        self.update()

    # ---- 事件 ----
    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def hitButton(self, pos) -> bool:  # noqa: N802
        return self.rect().contains(pos)

    # ---- 绘制 ----
    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        box = self._box_size()
        top = (self.height() - box) / 2.0
        rect = QRectF(0, top, box, box)

        checked = self.isChecked()
        enabled = self.isEnabled()
        border = COLORS["miku"] if (checked or self._hover) and enabled else COLORS["border_strong"]
        if not enabled:
            border = COLORS["disabled"]
        bg = COLORS["miku"] if checked and enabled else COLORS["input_bg"]
        if checked:
            # 选中态保持浅底，只让对勾是初音色；禁用时用灰
            bg = COLORS["input_bg"]

        pen = QPen(QColor(border), 1)
        painter.setPen(pen)
        painter.setBrush(QColor(bg))
        painter.drawRoundedRect(rect, px(3), px(3))

        if checked:
            color = COLORS["miku"] if enabled else COLORS["disabled"]
            check = QPainterPath()
            check.moveTo(rect.left() + box * 0.22, rect.top() + box * 0.52)
            check.lineTo(rect.left() + box * 0.42, rect.top() + box * 0.72)
            check.lineTo(rect.left() + box * 0.80, rect.top() + box * 0.30)
            painter.setPen(QPen(QColor(color), max(2, px(2)),
                                Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                                Qt.PenJoinStyle.RoundJoin))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(check)

        if self.text():
            painter.setPen(QColor(COLORS["text"] if enabled else COLORS["disabled"]))
            text_rect = QRectF(box + self._gap(), 0,
                               max(1, self.width() - box - self._gap()), self.height())
            painter.drawText(text_rect, int(Qt.AlignmentFlag.AlignLeft
                                            | Qt.AlignmentFlag.AlignVCenter), self.text())

        if self.hasFocus():
            painter.setPen(QPen(QColor(COLORS["miku"]), 1, Qt.PenStyle.DotLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), px(3), px(3))


__all__ = ["CheckMark"]
