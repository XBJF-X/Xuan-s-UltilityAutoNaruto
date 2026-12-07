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
from PySide6.QtGui import QFontMetrics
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

    MAX_WIDTH = px(420)
    MAX_LINES = 6

    def __init__(self, text: str, level: str, parent: QWidget) -> None:
        super().__init__(parent)
        fg, bg, border = LEVEL_STYLE.get(level, LEVEL_STYLE["info"])
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        label = QLabel(_clamp_text(text), self)
        label.setWordWrap(True)
        # 先把宽度定下来，再让布局算高度。
        # 旧实现只设 maximumWidth 就 adjustSize()：此时宽度未定，换行行数算少了，
        # 标签比容器高 → 被父控件裁掉（用户看到的"提示显示不全"）。
        metrics = QFontMetrics(label.font())
        text_w = min(metrics.horizontalAdvance(label.text()), self.MAX_WIDTH - px(24))
        label.setFixedWidth(max(px(120), text_w + px(24)))
        label.setStyleSheet(
            f"QLabel {{ color: {fg}; background: {bg};"
            f" border: 1px solid {border}; border-radius: {px(6)}px;"
            f" padding: {px(6)}px {px(12)}px; }}")
        layout.addWidget(label)
        label.adjustSize()
        self.setFixedSize(label.sizeHint().expandedTo(label.size()))


def _clamp_text(text: str) -> str:
    """过长的提示按行截断（超过 MAX_LINES 行加省略号），避免糊满半个屏幕。"""
    lines = str(text).splitlines() or [str(text)]
    if len(lines) <= Toast.MAX_LINES:
        return str(text)
    return "\n".join(lines[:Toast.MAX_LINES - 1] + ["…"])


class ToastManager(QWidget):
    """挂在主窗口右下角的提示容器。"""

    MARGIN = px(18)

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
        # 按内容定尺寸（fixed 的 toast 不会被压缩，高度才是真实需要的）
        hint = self._layout.sizeHint()
        self.setFixedSize(max(1, hint.width()), max(1, hint.height()))
        x = min(max(self.MARGIN, parent.width() - self.width() - self.MARGIN),
                max(0, parent.width() - self.width()))
        y = min(max(self.MARGIN, parent.height() - self.height() - self.MARGIN),
                max(0, parent.height() - self.height()))
        self.move(max(0, x), max(0, y))
        self.raise_()


__all__ = ["ToastManager", "Toast", "LEVEL_STYLE", "MAX_TOASTS"]
