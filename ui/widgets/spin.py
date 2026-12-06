# -*- coding: utf-8 -*-
"""无滚轮的数字框。

QSpinBox 默认会响应滚轮（鼠标划过页面时很容易误改数值，尤其是在滚动页面时），
所以这里的 ``wheelEvent`` 直接忽略并交给父控件（滚动页面），只允许键盘/点击输入。
上下按钮也去掉（QSS 里本来也隐藏了），保持 Naive 风格。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractSpinBox, QSpinBox, QWidget


class NoWheelSpinBox(QSpinBox):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event) -> None:  # noqa: N802
        # 不接滚轮：交给父级滚动区域，避免"滚页面时把数值改了"
        event.ignore()


__all__ = ["NoWheelSpinBox"]
