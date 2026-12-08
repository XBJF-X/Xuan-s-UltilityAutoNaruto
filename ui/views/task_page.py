# -*- coding: utf-8 -*-
"""任务参数页（点任务树里的任务打开）：和"配置设置页"同一套版式，叠加在队列+日志区域。

数据来源（不硬编码参数名）：

* schema：``GET /api/configs/default-tasks`` → ``任务.<任务名>.执行参数.<参数名>``
  （``{"描述","类型": INT/BOOL/COMBOX,"枚举列表","最小值","最大值","当前值"}``）；
* 当前值：``GET /api/configs/{id}`` → ``tasks.<任务名>.执行参数``（缺省回落 schema 默认值）；
* 保存：``PUT /api/configs/{id}/task/{任务名}/param/{参数名}``，体 ``{"key","value"}``。

注意：COMBOX 的「当前值」是**枚举下标**，提交的也是下标。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFormLayout, QFrame, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout,
    QWidget,
)

from ui.resources.theme import px
from ui.widgets.controls import NoWheelComboBox, dense_form
from ui.widgets.common import (
    add_hint_row, compact_button, content_form, fit_combo, fit_content, icon_button,
)
from ui.widgets.spin import NoWheelSpinBox
from ui.widgets.switch import LineSwitch


class _Row:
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
            return int(self.widget.currentData())
        return self.widget.currentText()


class TaskParamsPage(QWidget):
    """单个任务的执行参数（介绍 + 参数列表）。"""

    back = Signal()
    saved = Signal(str, str, list)      # (config_id, task_name, [(参数, 值)])

    def __init__(self, config_id: str, task_name: str, schema: dict, current: dict,
                 intro: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.config_id = config_id
        self.task_name = task_name
        self._rows: list[_Row] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(px(8))

        # ---- 头部 ----
        head = QHBoxLayout()
        head.setSpacing(px(8))
        # 纯箭头 + tooltip（与配置设置页一致）
        back_btn = icon_button("ArrowBackBold", "返回日志面板（自动保存改动）")
        back_btn.clicked.connect(self._on_back)
        head.addWidget(back_btn)
        title = QLabel(f"{task_name} · 任务参数")
        title.setProperty("role", "title")
        head.addWidget(title)
        head.addStretch(1)
        self.save_btn = compact_button("保存", "CheckCircleOutlined", accent=True)
        self.save_btn.clicked.connect(self._on_save)
        self.save_btn.setEnabled(bool(schema))
        head.addWidget(self.save_btn)
        root.addLayout(head)

        # ---- 介绍 ----
        if intro:
            intro_label = QLabel(intro)
            intro_label.setWordWrap(True)
            intro_label.setProperty("role", "secondary")
            root.addWidget(intro_label)

        # ---- 参数面板 ----
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        holder = QWidget()
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 0, 0, 0)
        holder_layout.setSpacing(px(10))

        panel = QFrame()
        panel.setObjectName("Panel")
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(px(14), px(10), px(14), px(12))
        panel_layout.setSpacing(px(8))
        panel_title = QLabel("执行参数")
        panel_title.setProperty("role", "panel_title")
        panel_layout.addWidget(panel_title)

        form = content_form(QFormLayout())
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        form.setHorizontalSpacing(px(12))
        form.setVerticalSpacing(px(10))
        for name, spec in (schema or {}).items():
            if not isinstance(spec, dict):
                continue
            kind = str(spec.get("类型") or "INT").upper()
            original = self._pick_current(current, name, spec)
            widget = self._make_widget(kind, spec, original)
            cell = QWidget()
            cell_layout = QHBoxLayout(cell)
            cell_layout.setContentsMargins(0, 0, 0, 0)
            cell_layout.setSpacing(px(8))
            cell_layout.addWidget(widget, 1)
            label = QLabel(name)
            label.setToolTip(str(spec.get("描述") or ""))
            form.addRow(label, cell)
            # 说明整行横跨两列：否则窄列 + heightForWidth 会让文本只显示两行半
            add_hint_row(form, str(spec.get("描述") or "").strip())
            self._rows.append(_Row(name, kind, widget, original))

        if not self._rows:
            empty = QLabel("该任务没有可配置的参数")
            empty.setProperty("role", "tertiary")
            form.addRow(empty)
        panel_layout.addLayout(form)
        holder_layout.addWidget(panel)
        holder_layout.addStretch(1)
        scroll.setWidget(holder)
        root.addWidget(scroll, 1)

        self.hint = QLabel("")
        self.hint.setProperty("role", "tertiary")
        root.addWidget(self.hint)
        dense_form(self)

    def showEvent(self, event) -> None:  # noqa: N802
        """显示后统一 dense：QSS 首次 polish 会按 min-height 重置控件高度。"""
        super().showEvent(event)
        dense_form(self)

    # ---------------------------------------------------------------- 控件
    @staticmethod
    def _pick_current(current: dict, name: str, spec: dict):
        """取用户配置里的「当前值」。

        ``GET /configs/{id}`` 的 ``tasks[任务]["执行参数"][参数]`` 是
        **``{"类型":..., "当前值": 6, "描述":...}`` 这样的字典**（与 default-tasks
        的 schema 同构），不是标量。旧实现直接 ``current.get(name)`` 拿到整个 dict，
        于是：INT 走 ``int(dict)`` 抛错 → 一律显示 0；BOOL 把 dict 转字符串 → 永远关；
        COMBOX 找不到索引 → 永远第一项。表现出来就是"改完再点回去又变回原来的"。
        """
        entry = current.get(name)
        if isinstance(entry, dict):
            entry = entry.get("当前值")
        if entry is None:
            entry = spec.get("当前值")
        return entry

    def _make_widget(self, kind: str, spec: dict, value) -> QWidget:
        if kind == "BOOL":
            switch = LineSwitch()
            on = value if value is not None else spec.get("当前值")
            switch.setChecked(str(on).strip().lower() in ("1", "true", "yes", "on"))
            return switch
        if kind == "COMBOX":
            combo = NoWheelComboBox()
            combo.setEditable(False)
            for index, text in enumerate(spec.get("枚举列表") or []):
                combo.addItem(str(text), index)
            try:
                target = int(value if value is not None else spec.get("当前值") or 0)
            except (TypeError, ValueError):
                target = 0
            index = combo.findData(target)
            if index >= 0:
                combo.setCurrentIndex(index)
            return fit_combo(combo)
        spin = NoWheelSpinBox()
        low = int(spec.get("最小值") or 0)
        high = int(spec.get("最大值") or 99999)
        spin.setRange(low, max(low, high))
        try:
            spin.setValue(int(value if value is not None else spec.get("当前值") or 0))
        except (TypeError, ValueError):
            spin.setValue(low)
        return fit_content(spin, px(90))

    # ---------------------------------------------------------------- 保存
    def changes(self) -> list:
        return [(row.name, row.value()) for row in self._rows
                if row.value() != row.original]

    def _save_changes(self, silent: bool = False) -> bool:
        """提交当前改动并更新基线；返回是否真的有改动。"""
        changes = self.changes()
        if not changes:
            if not silent:
                self.hint.setText("没有改动")
            return False
        self.saved.emit(self.config_id, self.task_name, changes)
        for row in self._rows:
            row.original = row.value()
        self.hint.setText(f"已保存 {len(changes)} 项")
        return True

    def _on_save(self) -> None:
        self._save_changes()

    def _on_back(self) -> None:
        """返回前自动保存：用户改完直接返回不应丢改动（用户 2026-12-08 反馈）。"""
        self._save_changes(silent=True)
        self.back.emit()

    def hideEvent(self, event) -> None:  # noqa: N802
        """离开任务参数页（返回/切换任务/窗口关闭）时兜底保存。"""
        self._save_changes(silent=True)
        super().hideEvent(event)


__all__ = ["TaskParamsPage"]
