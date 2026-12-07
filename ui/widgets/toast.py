# -*- coding: utf-8 -*-
"""右下角轻提示（Toast）：不拦截鼠标、3 秒自动消失、支持排队。

用户要求：「截图成功/失败应该有提示，但是不能做成弹窗，让用户还要再点一下」。
所以这里用浮层而不是 QMessageBox：

* 不夺取焦点、不拦鼠标（``WA_TransparentForMouseEvents``）；
* 最多同时显示 3 条，超出时最旧的立刻消失；
* 颜色语义与主题一致：success 绿 / error 红 / info 蓝。
"""

from __future__ import annotations

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from ui.resources.theme import COLORS, px

#: 级别 → (文字色, 背景色, 边框色)
LEVEL_STYLE = {
    "success": (COLORS["success"], COLORS["success_bg"], COLORS["success"]),
    "error": (COLORS["danger"], COLORS["danger_bg"], COLORS["danger"]),
    "info": (COLORS["primary"], COLORS["primary_bg"], COLORS["primary"]),
}
MAX_TOASTS = 3


class Toast(QWidget):
    """单条提示。"""

    def __init__(self, text: str, level: str, parent: QWidget) -> None:
        super().__init__(parent)
        fg, bg, border = LEVEL_STYLE.get(level, LEVEL_STYLE["info"])
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        label = QLabel(text, self)
        label.setWordWrap(True)
        label.setMaximumWidth(px(420))
        label.setStyleSheet(
            f"QLabel {{ color: {fg}; background: {bg};"
            f" border: 1px solid {border}; border-radius: {px(6)}px;"
            f" padding: {px(6)}px {px(12)}px; }}")
        layout.addWidget(label)
        self.adjustSize()


class ToastManager(QWidget):
    """挂在主窗口右下角的提示容器。"""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(px(6))
        self._items: list[Toast] = []
        self.raise_()

    def show_message(self, text: str, level: str = "info", timeout: int = 3000) -> None:
        if not text:
            return
        toast = Toast(text, level, self)
        self._items.append(toast)
        self._layout.addWidget(toast)
        while len(self._items) > MAX_TOASTS:
            self._drop(self._items[0])
        self._relayout()
        QTimer.singleShot(timeout, lambda t=toast: self._drop(t))

    def _drop(self, toast: Toast) -> None:
        if toast not in self._items:
            return
        self._items.remove(toast)
        self._layout.removeWidget(toast)
        toast.setParent(None)
        toast.deleteLater()
        self._relayout()

    def _relayout(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        self.adjustSize()
        self.move(max(0, parent.width() - self.width() - px(18)),
                  max(0, parent.height() - self.height() - px(18)))
        self.raise_()


__all__ = ["ToastManager", "Toast", "LEVEL_STYLE", "MAX_TOASTS"]
