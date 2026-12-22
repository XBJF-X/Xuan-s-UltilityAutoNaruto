# -*- coding: utf-8 -*-
"""右下角轻提示（Toast）：不拦截鼠标、3 秒自动消失、最多 3 条。

用户要求：
* 截图/开关等动作要有提示，但**不能弹窗**（不想再点一下）；
* 频繁开关时不能重叠 —— 最多 3 条，最旧的被顶掉；
* 高度别太臃肿。

实现要点（上一版踩过的坑都写在这里）：
1. **标签高度按宽度算**：先定宽再 `heightForWidth`，否则换行行数算少、底部被裁；
2. **容器必须覆盖所有气泡**：子控件会被父控件裁切，容器只有 1×1 时气泡自然"消失"；
3. 不用 QVBoxLayout 定几何：layout 的 sizeHint 在动态 addWidget 后未必立即有效，
   这里手工从下往上排（最新的贴角落），几何完全可控；
4. 气泡背景自己画（`QWidget` 默认不绘制 stylesheet 背景，除非开 StyledBackground）。
"""

from __future__ import annotations

from PySide6.QtCore import QRectF, QTimer, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QLabel, QWidget

from ui.resources.theme import DynamicThemeMap, px

#: 级别 → (文字色, 背景色, 边框色)
LEVEL_STYLE = DynamicThemeMap({
    "success": ("@success", "@success_bg", "@success"),
    "error": ("@danger", "@danger_bg", "@danger"),
    "info": ("@primary", "@primary_bg", "@primary"),
})
MAX_TOASTS = 3
MAX_LINES = 6


def _clamp_text(text: str) -> str:
    """超长提示按行截断（超过 MAX_LINES 行加省略号），避免糊满半个屏幕。"""
    lines = str(text).splitlines() or [str(text)]
    if len(lines) <= MAX_LINES:
        return str(text)
    return "\n".join(lines[:MAX_LINES - 1] + ["…"])


class Toast(QWidget):
    """单条提示（自绘气泡 + 内部文字标签）。"""

    MAX_WIDTH = px(360)
    PAD_H = px(10)
    PAD_V = px(6)

    def __init__(self, text: str, level: str, parent: QWidget) -> None:
        super().__init__(parent)
        self._level = str(level or "info")
        fg, bg, border = self._colors()
        self._fg, self._bg, self._border = fg, bg, border
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.text = _clamp_text(text)

        self.label = QLabel(self.text, self)
        self.label.setWordWrap(True)
        self.label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.label.setStyleSheet(f"QLabel {{ color: {fg}; background: transparent; }}")

        # 1) 先算宽度：最长单行宽 + 左右内边距，超过 MAX_WIDTH 就换行
        metrics = QFontMetrics(self.label.font())
        longest = max((metrics.horizontalAdvance(line)
                       for line in self.text.splitlines() or [""]), default=0)
        label_w = max(px(80), min(longest, self.MAX_WIDTH - self.PAD_H * 2))

        # 2) 用这个宽度算**真实**高度（换行后的行数），再加内边距
        text_h = self.label.heightForWidth(label_w)
        if text_h <= 0:
            text_h = metrics.height()
        self.setFixedSize(label_w + self.PAD_H * 2, text_h + self.PAD_V * 2)
        self.label.setGeometry(self.PAD_H, self.PAD_V, label_w, text_h)

    def _colors(self) -> tuple[str, str, str]:
        return LEVEL_STYLE.get(self._level, LEVEL_STYLE["info"])

    def refresh_theme(self) -> None:
        self._fg, self._bg, self._border = self._colors()
        self.label.setStyleSheet(
            f"QLabel {{ color: {self._fg}; background: transparent; }}")
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        self._fg, self._bg, self._border = self._colors()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(QColor(self._border), 1))
        painter.setBrush(QColor(self._bg))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5),
                                px(6), px(6))
        painter.end()


class ToastManager(QWidget):
    """挂在主窗口右下角的提示容器（自身透明、不拦鼠标）。"""

    MARGIN = px(16)
    SPACING = px(6)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._items: list[Toast] = []

    def show_message(self, text: str, level: str = "info", timeout: int = 3000) -> None:
        if not text:
            return
        toast = Toast(text, level, self)
        self._items.append(toast)
        # 最多 3 条：超出时把**最旧**的顶掉（用户要求）
        while len(self._items) > MAX_TOASTS:
            self._drop(self._items[0], relayout=False)
        self._relayout()
        QTimer.singleShot(timeout, lambda t=toast: self._drop(t))

    def _drop(self, toast: Toast, relayout: bool = True) -> None:
        if toast not in self._items:
            return
        self._items.remove(toast)
        toast.setParent(None)
        toast.deleteLater()
        if relayout:
            self._relayout()

    def _relayout(self) -> None:
        """手工从下往上排：最新的贴右下角，旧的往上堆。"""
        parent = self.parentWidget()
        if parent is None:
            return
        if not self._items:
            self.resize(1, 1)
            return
        total_h = (sum(t.height() for t in self._items)
                   + self.SPACING * (len(self._items) - 1))
        total_w = max(t.width() for t in self._items)
        x = max(self.MARGIN, parent.width() - self.MARGIN - total_w)
        y = max(self.MARGIN, parent.height() - self.MARGIN - total_h)
        # 容器必须覆盖所有气泡：否则子控件被父控件裁掉（上一版"提示看不见"的原因）
        self.setGeometry(x, y, total_w, total_h)
        cursor = total_h
        for toast in reversed(self._items):     # 最新的在最下面
            cursor -= toast.height()
            toast.move(0, cursor)
            toast.show()
            cursor -= self.SPACING
        self.show()
        self.raise_()


__all__ = ["ToastManager", "Toast", "LEVEL_STYLE", "MAX_TOASTS"]
