# -*- coding: utf-8 -*-
"""配置设置弹窗（二级页 ⚙）：配置级字段（串口 / 二级密码 / 分辨率 / 控制模式…）。

* **不硬编码字段**：`GET /api/configs/{id}` 返回的顶层键（除 `任务`）都会列出来，
  后端加字段这里自动出现；
* 值类型推断：`true/false` → 复选框、纯数字 → 数字框、其余 → 文本框；
* 保存走 `PUT /api/configs/{id}/setting`，体 `{"key": 字段, "value": 值}`，
  **只提交改动项**；
* 任务级的启用/参数不在这里（任务树上点任务、开关在树里）。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)

from ui.resources.theme import px
from ui.widgets.common import text_button

#: 只读展示（不让改）的键
READONLY = {"配置文件版本", "任务"}
#: 这些键的文案补充
HINTS = {
    "串口": "模拟器 adb 串口，例如 emulator-5560（雷电实例 3）",
    "二级密码": "游戏二级密码，留空表示没有",
    "控制模式": "默认 MiniTouch",
    "截图模式": "默认 LD 截图",
    "模拟器类型": "雷电 / MuMu",
    "模拟器分辨率": "如 1600x900",
    "用户名": "配置显示名（重命名请用首页右键菜单）",
}


def _is_bool(value) -> bool:
    return str(value).strip().lower() in ("true", "false")


def _is_int(value) -> bool:
    return str(value).strip().isdigit()


class _Row:
    def __init__(self, key: str, kind: str, widget: QWidget, original) -> None:
        self.key = key
        self.kind = kind
        self.widget = widget
        self.original = original

    def value(self):
        if self.kind == "bool":
            on = self.widget.isChecked()
            lower = str(self.original).strip().islower()   # 保留原有大小写风格
            if on:
                return "true" if lower else "True"
            return "false" if lower else "False"
        if self.kind == "int":
            return int(self.widget.value())
        return self.widget.text().strip()


class ConfigSettingsDialog(QDialog):
    saved = Signal(str, list)      # (config_id, [(key, value), ...])

    def __init__(self, config_id: str, data: dict, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.config_id = config_id
        self.setWindowTitle(f"配置设置 · {data.get('用户名') or config_id}")
        self.resize(px(620), px(560))
        self._rows: list[_Row] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(14), px(16), px(14))
        root.setSpacing(px(10))

        title = QLabel(f"{data.get('用户名') or config_id}  ·  {config_id}")
        title.setProperty("role", "title")
        root.addWidget(title)
        subtitle = QLabel("这里改的是这个配置本身（串口/密码/分辨率…）；任务参数请点左侧任务树里的任务")
        subtitle.setProperty("role", "tertiary")
        subtitle.setWordWrap(True)
        root.addWidget(subtitle)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        holder = QWidget()
        form = QFormLayout(holder)
        form.setContentsMargins(0, 0, 0, 0)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        form.setHorizontalSpacing(px(12))
        form.setVerticalSpacing(px(10))

        for key, value in (data or {}).items():
            if key in ("任务",):
                continue
            kind, widget = self._make_widget(key, value)
            label = QLabel(key)
            if key in HINTS:
                label.setToolTip(HINTS[key])
                widget.setToolTip(HINTS[key])
            if key in READONLY:
                widget.setEnabled(False)
            form.addRow(label, widget)
            self._rows.append(_Row(key, kind, widget, value))

        scroll.setWidget(holder)
        root.addWidget(scroll, 1)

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
        footer.addWidget(save)
        root.addLayout(footer)

    # ---------------------------------------------------------------- 内部
    def _make_widget(self, key: str, value) -> tuple[str, QWidget]:
        text = "" if value is None else str(value)
        if _is_bool(text):
            box = QCheckBox("开启")
            on = text.strip().lower() == "true"
            box.setChecked(on)
            box.setText("开启" if on else "关闭")
            box.toggled.connect(lambda checked, b=box: b.setText("开启" if checked else "关闭"))
            return "bool", box
        if _is_int(text):
            spin = QSpinBox()
            spin.setRange(0, 10_000_000)
            spin.setValue(int(text))
            return "int", spin
        edit = QLineEdit(text)
        edit.setPlaceholderText("未设置")
        return "text", edit

    def _on_save(self) -> None:
        changes = []
        for row in self._rows:
            new = row.value()
            if str(new) != str(row.original):
                changes.append((row.key, new))
        if not changes:
            self.hint.setText("没有改动")
            return
        self.saved.emit(self.config_id, changes)
        self.hint.setText(f"已提交 {len(changes)} 项")
        self.accept()

    def changes(self) -> list:
        return [(r.key, r.value()) for r in self._rows
                if str(r.value()) != str(r.original)]


__all__ = ["ConfigSettingsDialog", "READONLY", "HINTS"]
