# -*- coding: utf-8 -*-
"""控件小工具：QSS 属性刷新、图标按钮。"""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QFormLayout, QPushButton, QSizePolicy, QWidget

from ui.resources import icons
from ui.resources.theme import COLORS, px


def set_prop(widget: QWidget, name: str, value: str) -> None:
    """设置 QSS 用的动态属性并立即重刷样式（Qt 不会自动重算）。"""
    widget.setProperty(name, value)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def expanding(widget: QWidget) -> QWidget:
    """让输入类控件横向**跟着表单拉伸**（固定宽度的下拉框/文本框很丑）。"""
    widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    widget.setMinimumWidth(px(80))
    return widget


def stretch_form(form: QFormLayout) -> QFormLayout:
    """表单里非固定字段一律横向拉伸（配合 ``expanding()`` 使用）。"""
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    return form


def icon_button(icon_name: str, tooltip: str, size: int | None = None,
                color: str = COLORS["text_secondary"]) -> QPushButton:
    """顶栏的无边框图标按钮（悬停变主色，与现有 Vue 顶栏一致）。"""
    box = size or px(34)
    btn = QPushButton()
    btn.setProperty("variant", "text")
    btn.setFixedSize(box, box)
    btn.setIconSize(QSize(px(20), px(20)))
    btn.setIcon(icons.icon(icon_name, color, px(20)))
    btn.setToolTip(tooltip)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    return btn


def text_button(text: str, icon_name: str = "", variant: str = "",
                primary_color: str = "#ffffff") -> QPushButton:
    btn = QPushButton(text)
    if icon_name:
        btn.setIcon(icons.icon(icon_name, primary_color, px(16)))
        btn.setIconSize(QSize(px(16), px(16)))
    if variant:
        btn.setProperty("variant", variant)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    return btn
