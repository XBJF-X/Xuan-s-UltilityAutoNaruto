# -*- coding: utf-8 -*-
"""实时画面面板（二级页任务队列上方）。

契约：**固定宽度、16:9**。宽度由调用方（中间列）给定，高度 = 宽度 × 9 / 16，
所以卡片区和二级页看到的是同一比例，不会出现"一会儿宽一会儿窄"。

画法：等比缩放居中（`KeepAspectRatio`），不做裁切——宁可留黑边，也不要把界面
边缘的任务按钮切掉（键位配置那边同理）。
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QSizePolicy, QWidget

from ui.resources.theme import COLORS, SEMANTIC_COLORS, px

#: 16:9
ASPECT_H = 9
ASPECT_W = 16


def height_for_width(width: int) -> int:
    """给定宽度算 16:9 高度（至少要 1px）。"""
    return max(px(40), int(round(int(width) * ASPECT_H / ASPECT_W)))


class VideoPanel(QWidget):
    """显示一帧 JPEG/QPixmap；没有帧时显示占位文案。"""

    def __init__(self, placeholder: str = "等待画面…", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pixmap: QPixmap | None = None
        self._placeholder = placeholder
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setMinimumSize(px(80), height_for_width(px(80)))

    # ---------------- 对外接口 ----------------
    def set_width(self, width: int) -> None:
        """按宽度锁定 16:9 尺寸（中间列固定宽度 → 高度也就定了）。"""
        width = max(px(80), int(width))
        self.setFixedWidth(width)
        self.setFixedHeight(height_for_width(width))

    def set_frame(self, pixmap: QPixmap | None) -> None:
        self._pixmap = pixmap if (pixmap is not None and not pixmap.isNull()) else None
        self.update()

    def set_placeholder(self, text: str) -> None:
        if text != self._placeholder:
            self._placeholder = text
            if self._pixmap is None:
                self.update()

    def clear_frame(self) -> None:
        self._pixmap = None
        self.update()

    # ---------------- 绘制 ----------------
    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        rect = QRectF(self.rect())
        path = QPainterPath()
        path.addRoundedRect(rect, px(6), px(6))
        painter.setClipPath(path)
        painter.fillPath(path, QColor(SEMANTIC_COLORS["video_letterbox"]))

        if self._pixmap is None:
            font = QFont(painter.font())
            font.setPixelSize(px(13))
            painter.setFont(font)
            painter.setPen(QColor(COLORS["text_tertiary"]))
            painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), self._placeholder)
            painter.end()
            return

        scaled = self._pixmap.scaled(
            self.size(), Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation)
        x = (self.width() - scaled.width()) / 2
        y = (self.height() - scaled.height()) / 2
        painter.drawPixmap(QPointF(x, y), scaled)
        painter.end()


__all__ = ["VideoPanel", "height_for_width", "ASPECT_W", "ASPECT_H"]
