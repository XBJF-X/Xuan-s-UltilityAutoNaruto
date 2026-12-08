# -*- coding: utf-8 -*-
"""图片预览弹窗（场景编辑器「查看图片」用，M7 S2.2a）。

旧前端用 n-modal 展示元素图片（object URL）；Qt 版直接用 QLabel 显示缩放后的
QPixmap。图片不存在/加载失败由调用方决定（显示提示文本）。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QDialog, QLabel, QVBoxLayout, QWidget

from ui.resources.theme import px
from ui.widgets.common import text_button

MAX_VIEW_SIZE = (800, 520)


class ImageViewDialog(QDialog):
    """只读图片预览。"""

    def __init__(self, title: str, pixmap: QPixmap | None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(px(660), px(500))
        root = QVBoxLayout(self)
        root.setContentsMargins(px(14), px(14), px(14), px(14))
        root.setSpacing(px(8))
        self.label = QLabel()
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if pixmap is not None and not pixmap.isNull():
            self.original = pixmap
            self.label.setPixmap(pixmap.scaled(
                px(MAX_VIEW_SIZE[0]), px(MAX_VIEW_SIZE[1]),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation))
        else:
            self.original = None
            self.label.setText("图片不存在或加载失败")
            self.label.setProperty("role", "tertiary")
        root.addWidget(self.label, 1)
        footer = text_button("关闭")
        footer.clicked.connect(self.accept)
        root.addWidget(footer, 0, Qt.AlignmentFlag.AlignRight)


__all__ = ["ImageViewDialog", "MAX_VIEW_SIZE"]
