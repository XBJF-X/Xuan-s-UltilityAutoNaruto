# -*- coding: utf-8 -*-
"""拨杆开关（绿色 = 启用 / 灰色 = 禁用）。

QSS 画不出"轨道 + 圆钮"的拨杆（`QCheckBox::indicator` 只能是方块/图片），
所以这里用 ``QAbstractButton`` 自绘一个拨杆：

* 轨道：开启 ``COLORS["success"]``（绿），关闭 ``COLORS["switch_off"]``；
* 圆钮：``COLORS["on_primary"]``；
* 尺寸走 ``theme.px()``，跟随全局缩放；默认 34×18，可传 ``track_width/height``
  放大成与 compact 按钮同高（如场景编辑器标志元素 46×26）；
* 颜色在 paint 时读取 theme.COLORS，切主题自动跟随。
"""

from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QAbstractButton, QWidget

from ui.resources.theme import COLORS, px


class LineSwitch(QAbstractButton):
    """拨杆开关：``isChecked()`` 即状态，`toggled` 信号照常用。"""

    def __init__(self, parent: QWidget | None = None, *,
                 track_width: int | None = None,
                 height: int | None = None) -> None:
        super().__init__(parent)
        self._track_width = track_width or px(34)
        self._height = height or px(18)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(QSize(self._track_width, self._height))

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(self._track_width, self._height)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        on = self.isChecked()
        radius = self.height() / 2
        track = QRectF(0, 0, self.width(), self.height())
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(COLORS["success"] if on else COLORS["switch_off"]))
        painter.drawRoundedRect(track, radius, radius)

        margin = max(2, px(2))
        knob_d = self.height() - margin * 2
        knob_x = (self.width() - knob_d - margin) if on else margin
        painter.setBrush(QColor(COLORS["on_primary"]))
        painter.drawEllipse(QRectF(knob_x, margin, knob_d, knob_d))
        painter.end()


__all__ = ["LineSwitch"]
