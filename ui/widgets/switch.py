# -*- coding: utf-8 -*-
"""拨杆开关（绿色 = 启用 / 灰色 = 禁用）。

QSS 画不出"轨道 + 圆钮"的拨杆（`QCheckBox::indicator` 只能是方块/图片），
所以这里用 ``QAbstractButton`` 自绘一个 36×20 的小拨杆：

* 轨道：开启 `#52c41a`（绿），关闭 `#d9d9d9`；
* 圆钮：白色，开启时靠右；
* 尺寸走 ``theme.px()``，跟随全局缩放。
"""

from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QAbstractButton, QWidget

from ui.resources.theme import px


class LineSwitch(QAbstractButton):
    """拨杆开关：``isChecked()`` 即状态，`toggled` 信号照常用。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(self.sizeHint())

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(px(34), px(18))

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        on = self.isChecked()
        radius = self.height() / 2
        track = QRectF(0, 0, self.width(), self.height())
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#52c41a" if on else "#d9d9d9"))
        painter.drawRoundedRect(track, radius, radius)

        knob_d = self.height() - px(4)
        knob_x = (self.width() - knob_d - px(2)) if on else px(2)
        painter.setBrush(QColor("#ffffff"))
        painter.drawEllipse(QRectF(knob_x, px(2), knob_d, knob_d))
        painter.end()


__all__ = ["LineSwitch"]
