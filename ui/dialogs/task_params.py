# -*- coding: utf-8 -*-
"""任务参数编辑弹窗（详情页右上角 ⚙）。

数据来源（全部走既有接口，**零硬编码参数名**）：

* **schema**：``GET /api/configs/default-tasks`` → ``任务.<任务名>.执行参数.<参数名>``，
  每项形如 ``{"描述", "类型": INT/BOOL/COMBOX, "枚举列表", "最小值", "最大值", "当前值"}``；
* **当前值**：``GET /api/configs/{id}`` → ``tasks.<任务名>.执行参数``（缺省时用 schema 的默认值）；
* **保存**：``PUT /api/configs/{id}/task/{任务名}/param/{参数名}``，体 ``{"key": 参数名, "value": 值}``。

注意 COMBOX 的「当前值」是**枚举下标**（不是文本），所以这里存的是 index。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFormLayout, QFrame, QHBoxLayout, QLabel,
    QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)

from ui.resources.theme import COLORS, px
from ui.widgets.common import text_button


class _ParamRow:
    def __init__(self, name: str, kind: str, widget: QWidget, original) -> None:
        self.name = name
        self.kind = kind
        self.widget = widget
        self.original = original

    def value(self):
        if self.kind == "BOOL":
            return bool(self.widget.isChecked())
        if self.kind == "INT":
            return int(self.widget.value())
        if self.kind == "COMBOX":
            return int(self.widget.currentIndex())
        return self.widget.currentText()


class TaskParamsDialog(QDialog):
    """按 schema 渲染某个任务的执行参数，保存时只提交改动的项。"""

    saved = Signal(list)      # [(参数名, 值), ...]

    def __init__(self, task_name: str, schema: dict, current: dict,
                 parent: QWidget | None = None, intro: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle(f"任务参数 · {task_name}")
        self.task_name = task_name
        self._rows: list[_ParamRow] = []
        self.resize(px(560), px(520))

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(14), px(16), px(14))
        root.setSpacing(px(10))

        title = QLabel(task_name)
        title.setProperty("role", "title")
        root.addWidget(title)
        if intro:
            intro_label = QLabel(intro)
            intro_label.setWordWrap(True)
            intro_label.setProperty("role", "secondary")
            root.addWidget(intro_label)

        # ---- 参数表单（可滚动）----
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        holder = QWidget()
        form = QFormLayout(holder)
        form.setContentsMargins(0, 0, 0, 0)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        form.setHorizontalSpacing(px(12))
        form.setVerticalSpacing(px(12))

        for name, spec in (schema or {}).items():
            if not isinstance(spec, dict):
                continue
            kind = str(spec.get("类型") or "INT").upper()
            original = current.get(name, spec.get("当前值"))
            widget = self._make_widget(kind, spec, original)
            label = QLabel(name)
            label.setToolTip(str(spec.get("描述") or ""))
            cell = QWidget()
            cell_layout = QVBoxLayout(cell)
            cell_layout.setContentsMargins(0, 0, 0, 0)
            cell_layout.setSpacing(px(2))
            cell_layout.addWidget(widget)
            desc = str(spec.get("描述") or "").strip()
            if desc:
                hint = QLabel(desc)
                hint.setProperty("role", "tertiary")
                hint.setWordWrap(True)
                cell_layout.addWidget(hint)
            form.addRow(label, cell)
            self._rows.append(_ParamRow(name, kind, widget, original))

        if not self._rows:
            empty = QLabel("该任务没有可配置的参数")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setProperty("role", "tertiary")
            form.addRow(empty)

        scroll.setWidget(holder)
        root.addWidget(scroll, 1)

        # ---- 底部 ----
        footer = QHBoxLayout()
        self.hint = QLabel("")
        self.hint.setProperty("role", "tertiary")
        footer.addWidget(self.hint)
        footer.addStretch(1)
        cancel = text_button("取消")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        save = text_button("保存", "CheckCircleOutlined", "primary")
        save.clicked.connect(self._on_save)
        save.setEnabled(bool(self._rows))
        footer.addWidget(save)
        root.addLayout(footer)

    # ---------------------------------------------------------------- 内部
    def _make_widget(self, kind: str, spec: dict, value) -> QWidget:
        if kind == "BOOL":
            box = QCheckBox("开启")
            on = bool(value) if value is not None else bool(spec.get("当前值"))
            box.setChecked(on)
            box.setText("开启" if on else "关闭")
            box.toggled.connect(lambda checked, b=box: b.setText("开启" if checked else "关闭"))
            return box
        if kind == "COMBOX":
            combo = QComboBox()
            combo.setEditable(False)
            options = [str(x) for x in (spec.get("枚举列表") or [])]
            combo.addItems(options)
            try:
                index = int(value if value is not None else spec.get("当前值") or 0)
            except (TypeError, ValueError):
                index = 0
            if 0 <= index < combo.count():
                combo.setCurrentIndex(index)
            return combo
        spin = QSpinBox()
        low = int(spec.get("最小值") or 0)
        high = int(spec.get("最大值") or 99999)
        spin.setRange(low, max(low, high))
        try:
            spin.setValue(int(value if value is not None else spec.get("当前值") or 0))
        except (TypeError, ValueError):
            spin.setValue(low)
        return spin

    def _on_save(self) -> None:
        changes = []
        for row in self._rows:
            new = row.value()
            if new != row.original:
                changes.append((row.name, new))
        if not changes:
            self.hint.setText("没有改动")
            return
        self.saved.emit(changes)
        self.hint.setText(f"已提交 {len(changes)} 项")
        self.accept()

    def changes(self) -> list:
        """未保存时的改动（供测试/调用方检查）。"""
        return [(r.name, r.value()) for r in self._rows if r.value() != r.original]


__all__ = ["TaskParamsDialog", "COLORS"]
