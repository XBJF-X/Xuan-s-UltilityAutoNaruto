# -*- coding: utf-8 -*-
"""控件小工具：QSS 属性刷新、图标按钮。"""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QFormLayout, QLabel, QPushButton, QSizePolicy, QWidget,
)

from ui.resources import icons
from ui.resources import theme as _theme
from ui.resources.theme import px


def set_prop(widget: QWidget, name: str, value: str) -> None:
    """设置 QSS 用的动态属性并立即重刷样式（Qt 不会自动重算）。"""
    widget.setProperty(name, value)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def hint_label(text: str) -> QLabel:
    """字段说明文本（可换行、高度自适应）。

    **必须单独占一整行**：放在 ``QFormLayout`` 的字段列里时，列宽很窄而
    ``heightForWidth`` 不参与行高计算，结果就是"只画得出两行半"（用户反馈的
    任务参数说明截断）。单控件行会横跨两列，宽度够了行高才正确。
    """
    label = QLabel(text)
    label.setProperty("role", "tertiary")
    label.setWordWrap(True)
    label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    label.setMinimumHeight(0)
    return label


def add_hint_row(form: QFormLayout, text: str) -> None:
    """在表单末尾追加一行"只有说明文本"的整行（横跨标签列与字段列）。"""
    if not str(text or "").strip():
        return
    form.addRow(hint_label(str(text)))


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


def fit_editable_combo_placeholder(combo, min_w: int | None = None) -> object:
    """可编辑下拉框：把内部输入框的占位提示/文本宽度计入最小宽度。

    QComboBox 的 ``AdjustToContents`` 只按选项文本定宽，可编辑且尚无选项时
    不会把 lineEdit 的 placeholder 算进 sizeHint：串口框实测被压到 157px，
    “其他/手动模式”的串口占位提示被截断。这里按当前字体量占位文本，并与
    QLineEdit.sizeHint() 取较大值，再补下拉箭头/边框区域；需在字体/样式
    生效后（``dense_form``）调用，且只增不减，避免切换模式时布局抖动。
    """
    from PySide6.QtWidgets import QComboBox

    if not isinstance(combo, QComboBox) or not combo.isEditable():
        return combo
    line = combo.lineEdit()
    if line is None:
        return combo
    # QLineEdit.sizeHint 对 placeholder 的完整宽度不可靠，显式按当前字体量一次；
    # 再加输入框文字边距与下拉箭头/边框区域。
    placeholder = line.placeholderText() if hasattr(line, "placeholderText") else ""
    text_w = line.fontMetrics().horizontalAdvance(placeholder or "")
    line_w = max(line.sizeHint().width(), text_w + px(12))
    required = line_w + px(44)
    if min_w:
        required = max(required, int(min_w))
    if required > combo.minimumWidth():
        combo.setMinimumWidth(required)
    return combo


def icon_button(icon_name: str, tooltip: str, size: int | None = None,
                color: str | None = None) -> QPushButton:
    """顶栏的无边框图标按钮（悬停变主色，与现有 Vue 顶栏一致）。"""
    dynamic_color = color is None
    color = color or _theme.COLORS["text_secondary"]
    box = size or px(34)
    btn = QPushButton()
    btn.setProperty("variant", "text")
    btn.setFixedSize(box, box)
    btn.setIconSize(QSize(px(20), px(20)))
    btn.setIcon(icons.icon(icon_name, color, px(20)))
    btn.setToolTip(tooltip)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn._theme_dynamic_icon = (
        icon_name, px(20),
        lambda dynamic=dynamic_color, fixed=color: (
            _theme.COLORS["text_secondary"] if dynamic else fixed))

    def _refresh_theme_icon(_btn=btn) -> None:
        name, px_size, color_fn = _btn._theme_dynamic_icon
        _btn.setIcon(icons.icon(name, color_fn(), px_size))

    btn.refresh_theme = _refresh_theme_icon
    return btn


def toolbar_button(text: str, icon_name: str = "", accent: bool = False) -> QPushButton:
    """工具栏紧凑按钮（2026-12-08 用户反馈：默认按钮 38~40px 太高）。

    ``variant="toolbar"`` 的 QSS 去掉大 padding / 大 min-height；这里再固定 28px 高，
    保证场景资源图 / 场景编辑器工具栏高度一致。``accent=True`` 为主色主按钮。
    """
    btn = text_button(
        text, icon_name, "",
        _theme.COLORS["on_primary"] if accent else _theme.COLORS["text_secondary"])
    btn.setProperty("variant", "toolbar")
    if accent:
        btn.setProperty("accent", "true")
    btn.setFixedHeight(px(28))
    btn.setIconSize(QSize(px(16), px(16)))
    btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    if icon_name:
        def _refresh_toolbar(_btn=btn, _name=icon_name, _accent=accent) -> None:
            color = (_theme.COLORS["on_primary"] if _accent
                     else _theme.COLORS["text_secondary"])
            _btn.setIcon(icons.icon(_name, color, px(16)))
        btn.refresh_theme = _refresh_toolbar
    return btn


def compact_button(text: str, icon_name: str = "",
                   accent: bool = False) -> QPushButton:
    """属性面板紧凑按钮（26px 高、13px 字号，避免又大又胖占满右栏）。"""
    btn = text_button(
        text, icon_name, "",
        _theme.COLORS["on_primary"] if accent else _theme.COLORS["text_secondary"])
    btn.setProperty("variant", "compact")
    if accent:
        btn.setProperty("accent", "true")
    btn.setFixedHeight(px(26))
    btn.setIconSize(QSize(px(14), px(14)))
    btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    if icon_name:
        def _refresh_compact(_btn=btn, _name=icon_name, _accent=accent) -> None:
            color = (_theme.COLORS["on_primary"] if _accent
                     else _theme.COLORS["text_secondary"])
            _btn.setIcon(icons.icon(_name, color, px(16)))
        btn.refresh_theme = _refresh_compact
    return btn


def text_button(text: str, icon_name: str = "", variant: str = "",
                primary_color: str | None = None) -> QPushButton:
    btn = QPushButton(text)
    if icon_name:
        primary_color = primary_color or _theme.COLORS["on_primary"]
        btn.setIcon(icons.icon(icon_name, primary_color, px(16)))
        btn.setIconSize(QSize(px(16), px(16)))
        dynamic_color = str(variant or "") == "primary"

        def _refresh_text(_btn=btn, _name=icon_name, _dynamic=dynamic_color,
                          _fixed=primary_color) -> None:
            color = _theme.COLORS["on_primary"] if _dynamic else _fixed
            _btn.setIcon(icons.icon(_name, color, px(16)))

        btn.refresh_theme = _refresh_text
    if variant:
        btn.setProperty("variant", variant)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    return btn
