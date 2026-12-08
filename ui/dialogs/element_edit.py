# -*- coding: utf-8 -*-
"""新建元素弹窗（2026-12-08 精简版）。

用户要求：新建时只填必要字段，其余参数全部走默认值，创建后在场景编辑器右侧
属性面板里再调整。因此这里只保留：
* 元素名称；
* 元素类型（IMG / 坐标 / OCR）；
* 标志元素（绿色拨杆；勾选后名称自动改为「标志」）。

默认值见 ``DEFAULT_ELEMENT``：模板匹配、阈值 0.8、比例 0.5/0.5、ROI 全屏
（按传入底图尺寸）、OCR 阈值 0.6、坐标 0/0。

> 注意：`symbol` 是「场景标志元素」语义，不是"点击坐标"（旧文案有误，已删除）。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QVBoxLayout, QWidget,
)

from ui.resources.theme import px
from ui.widgets.common import compact_button
from ui.widgets.controls import NoWheelComboBox, dense_form, make_dense
from ui.widgets.switch import LineSwitch

#: 元素类型（与后端 core/enums.py ElementType 对齐）
ELEMENT_TYPES = (
    ("图像匹配 (IMG)", 0),
    ("坐标 (COORDINATE)", 1),
    ("OCR 区域 (OCR_AREA)", 2),
)
#: 匹配方式（后端 MatchType；新建默认模板匹配，编辑器里可改）
MATCH_TYPES = (
    ("模板匹配 (TEMPLATE)", 0),
    ("SIFT 特征匹配", 1),
)

#: 新建元素时各字段默认值（旧前端 emptyPropForm）
DEFAULT_ELEMENT = {
    "name": "",
    "symbol": False,
    "element_type": 0,
    "match_type": 0,
    "threshold": 0.8,
    "ratio_x": 0.5,
    "ratio_y": 0.5,
    "roi_x": 0,
    "roi_y": 0,
    "roi_width": 1600,
    "roi_height": 900,
    "ocr_min_score": 0.6,
    "coordinate_x": 0,
    "coordinate_y": 0,
}


class ElementDialog(QDialog):
    """新建元素弹窗（只保留名称/类型/标志元素，其余用默认值）。"""

    def __init__(self, element: dict | None = None,
                 scenes: list[dict] | None = None,
                 scene_id: str = "",
                 parent: QWidget | None = None,
                 *,
                 type_defaults: bool = False,
                 base_size: tuple[int, int] = (1600, 900)) -> None:
        super().__init__(parent)
        # 兼容旧调用签名：本弹窗已不再承担"编辑"职责（编辑在场景编辑器内联完成）
        self._element = dict(element) if element else None
        self._scene_id = str(scene_id or "")
        self._base_size = base_size or (1600, 900)
        self._type_defaults = bool(type_defaults)
        self.setWindowTitle("新建元素")
        self.resize(px(430), px(260))

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(14), px(16), px(14))
        root.setSpacing(px(10))
        title = QLabel("新建元素")
        title.setProperty("role", "title")
        root.addWidget(title)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        form.setHorizontalSpacing(px(10))
        form.setVerticalSpacing(px(8))

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("元素名称")
        make_dense(self.name_edit)
        form.addRow("元素名称：", self.name_edit)

        self.type_box = NoWheelComboBox()
        for label, value in ELEMENT_TYPES:
            self.type_box.addItem(label, value)
        make_dense(self.type_box)
        form.addRow("元素类型：", self.type_box)

        self.symbol_switch = LineSwitch(track_width=px(46), height=px(26))
        self.symbol_switch.setToolTip("勾选后该元素作为场景的标志元素，名称自动改为「标志」")
        self.symbol_switch.toggled.connect(self._on_symbol_toggled)
        form.addRow("标志元素：", self.symbol_switch)
        root.addLayout(form)

        hint = QLabel("其余参数使用默认值（模板匹配/阈值 0.8/比例 0.5/ROI 全屏等），"
                      "创建后可在场景编辑器右侧属性面板修改。")
        hint.setProperty("role", "tertiary")
        hint.setWordWrap(True)
        root.addWidget(hint)
        root.addStretch(1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        cancel = compact_button("取消")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        self.ok_btn = compact_button("确定", None, accent=True)
        self.ok_btn.clicked.connect(self._on_accept)
        footer.addWidget(self.ok_btn)
        root.addLayout(footer)

        self.type_box.currentIndexChanged.connect(self._on_type_changed)
        self._load(DEFAULT_ELEMENT)
        if self._element:
            # 兼容旧调用：只回填名称/类型/标志，不再展示被移除的字段
            self._load(self._element)
        # 布局完成后再统一 dense 一次：QSS repolish 会重置最小高度（实测 29→32）
        dense_form(self)

    def showEvent(self, event) -> None:  # noqa: N802
        """显示后再套一次 dense：顶层窗口首次 polish 会按 QSS 重置最小高度。"""
        super().showEvent(event)
        dense_form(self)

    # ---------------------------------------------------------------- 行为
    def _on_type_changed(self, _index: int) -> None:
        """切换类型时重置标志元素（旧前端 onCreateTypeChange 语义）。"""
        if not self._type_defaults:
            return
        self.symbol_switch.setChecked(False)

    def _on_symbol_toggled(self, checked: bool) -> None:
        """勾选标志元素 → 名称默认改成「标志」；取消且未改过则清空。"""
        if checked:
            self.name_edit.setText("标志")
        elif self.name_edit.text().strip() == "标志":
            self.name_edit.clear()

    def _load(self, values: dict) -> None:
        self.name_edit.setText(str(values.get("name", "")))
        self.symbol_switch.setChecked(bool(values.get("symbol")))
        index = self.type_box.findData(int(values.get("element_type") or 0))
        if index >= 0:
            self.type_box.setCurrentIndex(index)

    def _on_accept(self) -> None:
        if not self.name_edit.text().strip():
            self.name_edit.setFocus()
            return
        self.accept()

    def scene_id(self) -> str:
        return self._scene_id

    def payload(self) -> dict:
        """返回包含默认值的完整新建请求体（scene_id 由调用方补）。"""
        width, height = self._base_size
        payload = dict(DEFAULT_ELEMENT)
        payload.update({
            "name": self.name_edit.text().strip(),
            "symbol": bool(self.symbol_switch.isChecked()),
            "element_type": int(self.type_box.currentData()),
            "roi_width": int(width),
            "roi_height": int(height),
        })
        return payload


__all__ = ["ElementDialog", "ELEMENT_TYPES", "MATCH_TYPES", "DEFAULT_ELEMENT"]
