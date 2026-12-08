# -*- coding: utf-8 -*-
"""参数页控件小工具：无滚轮下拉框 / 数字框、密度统一、表单批量套用。

背景（2026-12-08 用户反馈）：
* 原生 QComboBox 滚轮会改选项，滚动页面时极易误改 → ``NoWheelComboBox`` 忽略滚轮；
* 阈值需要能用滚轮微调 → ``ThresholdSpinBox`` 接受滚轮（其他数字框仍忽略）；
* 场景编辑器/配置设置/任务参数/设置页的按钮、输入框、下拉框尺寸不一 → ``make_dense``
  统一为 26px 高、13px 字号、QSS ``dense`` 留白（与 compact 按钮一致）。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractSpinBox, QComboBox, QDateTimeEdit, QDialog, QDoubleSpinBox,
    QLineEdit, QTimeEdit, QWidget,
)

from ui.resources.theme import px
from ui.widgets.common import set_prop


class NoWheelComboBox(QComboBox):
    """忽略滚轮的下拉框：滚页面经过它时不会改选中项。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # 保留默认焦点策略；滚轮事件直接交给父级滚动区域
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event) -> None:  # noqa: N802
        event.ignore()


class NoWheelDoubleSpinBox(QDoubleSpinBox):
    """忽略滚轮的小数框（ROI/比例/坐标等，避免滚页面误改）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event) -> None:  # noqa: N802
        event.ignore()


class ThresholdSpinBox(NoWheelDoubleSpinBox):
    """阈值专用小数框：**允许滚轮调整**（用户明确要求）。

    QDoubleSpinBox 原生滚轮步进被父类禁用，这里手动实现：向上滚增加一个
    ``singleStep``，向下滚减少；到边界自动夹紧。其他数字框仍不响应滚轮。
    """

    def wheelEvent(self, event) -> None:  # noqa: N802
        if not self.isEnabled() or self.isReadOnly():
            event.ignore()
            return
        delta = event.angleDelta().y()
        if not delta:
            event.ignore()
            return
        step = self.singleStep() * (1 if delta > 0 else -1)
        value = self.value() + step
        value = max(self.minimum(), min(self.maximum(), value))
        self.setValue(value)
        event.accept()


def make_dense(widget: QWidget, *, height: int | None = None,
               font_size: int | None = None) -> QWidget:
    """把参数页控件统一成 compact 按钮尺寸（默认 26px 高、13px 字号）。"""
    # 顺序很重要：先设 dynamic property 让 QSS 重新 polish，再 setFixedHeight，
    # 否则 repolish 会按 QSS 的 min-height 把最小高度改回 29px（实测）。
    set_prop(widget, "dense", "true")
    font = QFont(widget.font())
    font.setPixelSize(font_size if font_size is not None else px(13))
    widget.setFont(font)
    widget.setFixedHeight(height if height is not None else px(26))
    return widget


def dense_form(root: QWidget) -> QWidget:
    """遍历参数页内所有文本/下拉/数字控件，统一 dense 尺寸（按钮由页面用 compact）。"""
    for line_edit in root.findChildren(QLineEdit):
        make_dense(line_edit)
    for combo in root.findChildren(QComboBox):
        make_dense(combo)
    for spin in root.findChildren(QAbstractSpinBox):
        make_dense(spin)
    for dt in root.findChildren(QDateTimeEdit):
        make_dense(dt)
    for tm in root.findChildren(QTimeEdit):
        make_dense(tm)
    return root


class DenseDialog(QDialog):
    """对话框基类：显示后统一紧凑控件尺寸（普通输入框/下拉框/按钮）。"""

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        dense_form(self)


__all__ = [
    "NoWheelComboBox", "NoWheelDoubleSpinBox", "ThresholdSpinBox",
    "make_dense", "dense_form", "DenseDialog",
]
