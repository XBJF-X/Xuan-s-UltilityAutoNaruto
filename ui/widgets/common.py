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


def fit_content(widget: QWidget, min_w: int | None = None) -> QWidget:
    """输入类控件**按内容收缩**（不再撑满整行）。

    用户反馈的原话："伸缩是指按照展示完全内容收缩，不是按照容器宽度收缩"。
    所以这里用 ``Preferred``（尺寸=sizeHint，可被最小宽兜底），
    下拉框另配 ``AdjustToContents``（宽度=最长选项）。
    """
    widget.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
    if min_w:
        widget.setMinimumWidth(min_w)
    return widget


def content_form(form: QFormLayout) -> QFormLayout:
    """表单字段保持 sizeHint 宽度（配合 ``fit_content()``；不是 AllNonFixedFieldsGrow）。"""
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
    return form


def fit_combo(combo) -> object:
    """下拉框按"最长选项"定宽（Qt 自带策略，比自己算宽度稳）。"""
    from PySide6.QtWidgets import QComboBox

    if isinstance(combo, QComboBox):
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
    return fit_content(combo)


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
