# -*- coding: utf-8 -*-
"""控件小工具：QSS 属性刷新、图标按钮。"""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QPushButton, QWidget

from ui.resources import icons
from ui.resources.theme import COLORS


def set_prop(widget: QWidget, name: str, value: str) -> None:
    """设置 QSS 用的动态属性并立即重刷样式（Qt 不会自动重算）。"""
    widget.setProperty(name, value)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def icon_button(icon_name: str, tooltip: str, size: int = 34,
                color: str = COLORS["text_secondary"]) -> QPushButton:
    """顶栏的无边框图标按钮（悬停变主色，与现有 Vue 顶栏一致）。"""
    btn = QPushButton()
    btn.setProperty("variant", "text")
    btn.setFixedSize(size, size)
    btn.setIconSize(QSize(20, 20))
    btn.setIcon(icons.icon(icon_name, color, 20))
    btn.setToolTip(tooltip)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    return btn


def text_button(text: str, icon_name: str = "", variant: str = "",
                primary_color: str = "#ffffff") -> QPushButton:
    btn = QPushButton(text)
    if icon_name:
        btn.setIcon(icons.icon(icon_name, primary_color, 16))
        btn.setIconSize(QSize(16, 16))
    if variant:
        btn.setProperty("variant", variant)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    return btn
