# -*- coding: utf-8 -*-
"""元素新建/编辑对话框（M7 S2.1d，对齐旧前端 ResourceManager.vue 的元素弹窗）。

旧前端元素弹窗字段（原样保留语义）：
    名称 / 所属场景（编辑时禁用）/ 元素类型 / 匹配方式 / 阈值 /
    比例 X、Y / ROI X、Y、宽、高 / OCR 阈值 / 坐标 X、Y / 点击坐标（symbol）

> 图片不在本弹窗里设置（旧前端也是在「场景编辑器」里通过「选择图片」上传）；
> 坐标/ROI 的数字输入保留（旧前端弹窗就是数字输入），画布点选在场景编辑器里做，
> 两者最终写同一批字段。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QSpinBox, QVBoxLayout, QWidget,
)

from ui.resources.theme import px
from ui.widgets.common import text_button

#: 元素类型（与后端 core/enums.py ElementType 对齐）
ELEMENT_TYPES = (
    ("图像匹配 (IMG)", 0),
    ("坐标 (COORDINATE)", 1),
    ("OCR 区域 (OCR_AREA)", 2),
)
#: 匹配方式（后端 MatchType）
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


def _double_spin(minimum: float, maximum: float, step: float,
                 decimals: int = 2) -> QDoubleSpinBox:
    spin = QDoubleSpinBox()
    spin.setRange(minimum, maximum)
    spin.setSingleStep(step)
    spin.setDecimals(decimals)
    spin.setMaximumWidth(px(110))
    return spin


def _int_spin(minimum: int, maximum: int) -> QSpinBox:
    spin = QSpinBox()
    spin.setRange(minimum, maximum)
    spin.setMaximumWidth(px(110))
    return spin


def _pair(first: QWidget, second: QWidget) -> QWidget:
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(px(6))
    layout.addWidget(first)
    layout.addWidget(second)
    layout.addStretch(1)
    return row


class ElementDialog(QDialog):
    """元素新建/编辑弹窗（字段与旧前端一致）。"""

    def __init__(self, element: dict | None = None,
                 scenes: list[dict] | None = None,
                 scene_id: str = "",
                 parent: QWidget | None = None,
                 *,
                 type_defaults: bool = False,
                 base_size: tuple[int, int] = (1600, 900)) -> None:
        super().__init__(parent)
        self._element = dict(element) if element else None
        self._scenes = list(scenes or [])
        self._editing = self._element is not None
        #: 类型切换时是否重置为该类型默认值（旧前端"场景编辑器"的新建弹窗行为）
        self._type_defaults = bool(type_defaults) and not self._editing
        self._base_size = base_size
        self.setWindowTitle("编辑元素" if self._editing else "新建元素")
        self.resize(px(560), px(640))

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(14), px(16), px(14))
        root.setSpacing(px(10))
        title = QLabel("编辑元素" if self._editing else "新建元素")
        title.setProperty("role", "title")
        root.addWidget(title)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setHorizontalSpacing(px(10))
        form.setVerticalSpacing(px(6))

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("元素名称")
        form.addRow("元素名称：", self.name_edit)
        self.scene_box = QComboBox()
        for scene in self._scenes:
            self.scene_box.addItem(str(scene.get("name", scene.get("id", ""))),
                                   str(scene.get("id", "")))
        if scene_id:
            index = self.scene_box.findData(scene_id)
            if index >= 0:
                self.scene_box.setCurrentIndex(index)
        self.scene_box.setEnabled(not self._editing)
        form.addRow("所属场景：", self.scene_box)
        self.type_box = QComboBox()
        for label, value in ELEMENT_TYPES:
            self.type_box.addItem(label, value)
        form.addRow("元素类型：", self.type_box)
        self.match_box = QComboBox()
        for label, value in MATCH_TYPES:
            self.match_box.addItem(label, value)
        form.addRow("匹配方式：", self.match_box)
        self.threshold_spin = _double_spin(0.0, 1.0, 0.01)
        form.addRow("阈值：", self.threshold_spin)
        self.ratio_x_spin = _double_spin(0.0, 1.0, 0.01, 3)
        self.ratio_y_spin = _double_spin(0.0, 1.0, 0.01, 3)
        form.addRow("比例 X/Y：", _pair(self.ratio_x_spin, self.ratio_y_spin))
        self.roi_x_spin = _int_spin(-99999, 99999)
        self.roi_y_spin = _int_spin(-99999, 99999)
        self.roi_w_spin = _int_spin(-99999, 99999)
        self.roi_h_spin = _int_spin(-99999, 99999)
        self.roi_row = _pair(self.roi_x_spin, self.roi_y_spin)
        roi_row2 = _pair(self.roi_w_spin, self.roi_h_spin)
        roi_box = QWidget()
        roi_layout = QVBoxLayout(roi_box)
        roi_layout.setContentsMargins(0, 0, 0, 0)
        roi_layout.setSpacing(px(4))
        roi_layout.addWidget(self.roi_row)
        roi_layout.addWidget(roi_row2)
        form.addRow("ROI X/Y、宽/高：", roi_box)
        self.ocr_spin = _double_spin(0.0, 1.0, 0.05)
        form.addRow("OCR 阈值：", self.ocr_spin)
        self.coord_x_spin = _int_spin(-99999, 99999)
        self.coord_y_spin = _int_spin(-99999, 99999)
        form.addRow("坐标 X/Y：", _pair(self.coord_x_spin, self.coord_y_spin))
        self.symbol_check = QCheckBox("点击坐标（symbol）")
        form.addRow("点击坐标：", self.symbol_check)
        root.addLayout(form)

        self.hint = QLabel("")
        self.hint.setProperty("role", "tertiary")
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)
        root.addStretch(1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        cancel = text_button("取消")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        self.ok_btn = text_button("确定", None, "primary")
        self.ok_btn.clicked.connect(self._on_accept)
        footer.addWidget(self.ok_btn)
        root.addLayout(footer)

        self._load(DEFAULT_ELEMENT)
        if self._element:
            self._load(self._element)
        elif self._type_defaults:
            self.type_box.currentIndexChanged.connect(self._on_type_changed)
            self._on_type_changed(self.type_box.currentIndex())

    # ---------------------------------------------------------------- 数据
    def _on_type_changed(self, _index: int) -> None:
        """旧前端 onCreateTypeChange：切换类型时重置为该类型默认值。"""
        if not self._type_defaults or self._editing:
            return
        element_type = int(self.type_box.currentData())
        width, height = self._base_size
        self.symbol_check.setChecked(False)
        self.match_box.setCurrentIndex(0)
        self.threshold_spin.setValue(0.8)
        self.ratio_x_spin.setValue(0.5)
        self.ratio_y_spin.setValue(0.5)
        self.ocr_spin.setValue(0.6)
        self.coord_x_spin.setValue(0)
        self.coord_y_spin.setValue(0)
        if element_type in (0, 2):
            # IMG / OCR：ROI 默认全屏（可后续框选）
            self.roi_x_spin.setValue(0)
            self.roi_y_spin.setValue(0)
            self.roi_w_spin.setValue(int(width))
            self.roi_h_spin.setValue(int(height))

    def _load(self, values: dict) -> None:
        self.name_edit.setText(str(values.get("name", "")))
        self.symbol_check.setChecked(bool(values.get("symbol")))
        index = self.type_box.findData(int(values.get("element_type") or 0))
        if index >= 0:
            self.type_box.setCurrentIndex(index)
        index = self.match_box.findData(int(values.get("match_type") or 0))
        if index >= 0:
            self.match_box.setCurrentIndex(index)
        for spin, key in (
            (self.threshold_spin, "threshold"),
            (self.ratio_x_spin, "ratio_x"),
            (self.ratio_y_spin, "ratio_y"),
            (self.ocr_spin, "ocr_min_score"),
        ):
            value = values.get(key)
            if value is not None:
                spin.setValue(float(value))
        for spin, key in (
            (self.roi_x_spin, "roi_x"),
            (self.roi_y_spin, "roi_y"),
            (self.roi_w_spin, "roi_width"),
            (self.roi_h_spin, "roi_height"),
            (self.coord_x_spin, "coordinate_x"),
            (self.coord_y_spin, "coordinate_y"),
        ):
            value = values.get(key)
            if value is not None:
                spin.setValue(int(value))

    def _on_accept(self) -> None:
        if not self.name_edit.text().strip():
            self.hint.setText("元素名称不能为空")
            return
        if not self._editing and not self.scene_id():
            self.hint.setText("请选择所属场景")
            return
        self.accept()

    def scene_id(self) -> str:
        return str(self.scene_box.currentData() or "")

    def payload(self) -> dict:
        return {
            "name": self.name_edit.text().strip(),
            "symbol": bool(self.symbol_check.isChecked()),
            "element_type": int(self.type_box.currentData()),
            "match_type": int(self.match_box.currentData()),
            "threshold": float(self.threshold_spin.value()),
            "ratio_x": float(self.ratio_x_spin.value()),
            "ratio_y": float(self.ratio_y_spin.value()),
            "roi_x": int(self.roi_x_spin.value()),
            "roi_y": int(self.roi_y_spin.value()),
            "roi_width": int(self.roi_w_spin.value()),
            "roi_height": int(self.roi_h_spin.value()),
            "ocr_min_score": float(self.ocr_spin.value()),
            "coordinate_x": int(self.coord_x_spin.value()),
            "coordinate_y": int(self.coord_y_spin.value()),
        }


__all__ = ["ElementDialog", "ELEMENT_TYPES", "MATCH_TYPES", "DEFAULT_ELEMENT"]
