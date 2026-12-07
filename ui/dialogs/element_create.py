# -*- coding: utf-8 -*-
"""新增元素对话框（M7 S2.1c，U3 资源子系统）。

后端 `POST /api/resource/elements` 需要 `scene_id + name`，其余字段有默认值；
图片是**两步**：先建元素拿 id，再 `POST /elements/{id}/image` 上传。本对话框只收集
「建元素 + 可选图片」，两步调用与失败回滚由资源页负责。

字段范围（与后端 Element 模型对齐）：
* 类型 0=图像 / 1=坐标 / 2=OCR区域 —— 新建时只影响后续匹配/识别语义；
* 匹配 0=模板 / 1=SIFT；
* 点击比例 x/y（0~1，后台按分辨率换算像素）；
* 可选图片（PNG/JPG；不选则建一个无图元素，之后再「换图」也行）。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QVBoxLayout, QWidget,
)

from ui.resources.theme import px
from ui.widgets.common import text_button

ELEMENT_TYPES = (("图像（模板匹配）", 0), ("坐标（直接点击）", 1), ("OCR 区域（识别文本）", 2))
MATCH_TYPES = (("模板", 0), ("SIFT", 1))


class ElementCreateDialog(QDialog):
    """新增元素：名称 / 类型 / 匹配 / 点击比例 / 可选图片。"""

    def __init__(self, scene_name: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("新增元素")
        self.resize(px(460), px(300))
        self._image_path = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(14), px(16), px(14))
        root.setSpacing(px(10))
        title = QLabel(f"新增元素 · {scene_name}" if scene_name else "新增元素")
        title.setProperty("role", "title")
        root.addWidget(title)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setHorizontalSpacing(px(10))
        form.setVerticalSpacing(px(8))
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("元素名称（场景内唯一）")
        form.addRow("名称：", self.name_edit)
        self.type_box = QComboBox()
        for label, value in ELEMENT_TYPES:
            self.type_box.addItem(label, value)
        form.addRow("类型：", self.type_box)
        self.match_box = QComboBox()
        for label, value in MATCH_TYPES:
            self.match_box.addItem(label, value)
        form.addRow("匹配：", self.match_box)
        self.ratio_x = QDoubleSpinBox()
        self.ratio_x.setRange(0.0, 1.0)
        self.ratio_x.setSingleStep(0.01)
        self.ratio_x.setDecimals(3)
        self.ratio_x.setValue(0.5)
        self.ratio_y = QDoubleSpinBox()
        self.ratio_y.setRange(0.0, 1.0)
        self.ratio_y.setSingleStep(0.01)
        self.ratio_y.setDecimals(3)
        self.ratio_y.setValue(0.5)
        ratio_row = QWidget()
        ratio_layout = QHBoxLayout(ratio_row)
        ratio_layout.setContentsMargins(0, 0, 0, 0)
        ratio_layout.setSpacing(px(6))
        ratio_layout.addWidget(self.ratio_x)
        ratio_layout.addWidget(self.ratio_y)
        ratio_layout.addStretch(1)
        form.addRow("点击比例 x/y：", ratio_row)
        self.image_edit = QLineEdit()
        self.image_edit.setPlaceholderText("可选：选择图片（PNG/JPG）")
        self.image_edit.setReadOnly(True)
        image_row = QWidget()
        image_layout = QHBoxLayout(image_row)
        image_layout.setContentsMargins(0, 0, 0, 0)
        image_layout.setSpacing(px(6))
        image_layout.addWidget(self.image_edit, 1)
        browse = text_button("浏览…")
        browse.clicked.connect(self._browse_image)
        image_layout.addWidget(browse)
        form.addRow("元素图片：", image_row)
        root.addLayout(form)

        self.hint = QLabel("先建元素，选了图片时自动接着上传（两步都成功才算完成）")
        self.hint.setProperty("role", "tertiary")
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)
        root.addStretch(1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        cancel = text_button("取消")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        self.ok_btn = text_button("创建", "AddOutlined", "primary")
        self.ok_btn.clicked.connect(self._on_accept)
        footer.addWidget(self.ok_btn)
        root.addLayout(footer)

    def _browse_image(self) -> None:
        file_path, _f = QFileDialog.getOpenFileName(
            self, "选择元素图片", "", "图片 (*.png *.jpg *.jpeg *.bmp);;所有文件 (*.*)")
        if file_path:
            self._image_path = file_path
            self.image_edit.setText(file_path)

    def _on_accept(self) -> None:
        if not self.name_edit.text().strip():
            self.hint.setText("元素名称不能为空")
            return
        self.accept()

    # ---------------------------------------------------------------- 结果
    def payload(self) -> dict:
        return {
            "name": self.name_edit.text().strip(),
            "element_type": int(self.type_box.currentData()),
            "match_type": int(self.match_box.currentData()),
            "ratio_x": float(self.ratio_x.value()),
            "ratio_y": float(self.ratio_y.value()),
        }

    def image_path(self) -> str:
        return self._image_path


__all__ = ["ElementCreateDialog", "ELEMENT_TYPES", "MATCH_TYPES"]
