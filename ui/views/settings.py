# -*- coding: utf-8 -*-
"""全局设置页（M4.1；2026-12-09 改为**手写固定字段**）。

用户反馈（第九轮）：
* 不再自动解析 `setting.ini` 的所有键（后端加一个键就自动出现一行）——字段、分区、
  顺序、限制都固定；
* 设置分为：更新 / 助手依赖 / OCR 图像文字识别 / 程序行为；
* 布尔项用方形初音色对勾（`CheckMark`），旁边不再写“开启/关闭”；
* 普通控件统一 26px/13px；敏感项（GithubPAT）支持显示/隐藏；
* `setting.ini` 缺失的键由后端 `Setting` 从 `DefaultSetting.ini` 合并；本页 spec 里
  再写一份默认值兜底。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog, QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from ui.resources import icons
from ui.resources.theme import COLORS, px
from ui.widgets.checkbox import CheckMark
from ui.widgets.common import compact_button, content_form, fit_combo, fit_content
from ui.widgets.controls import NoWheelComboBox, dense_form
from ui.widgets.spin import NoWheelSpinBox

SECTION = "助手设置"
MASK = "********"

#: 这些键允许为空（路径/Token）
ALLOW_EMPTY = {"MuMu安装路径", "雷电安装路径", "GithubPAT"}

#: 兼容旧测试/外部引用：枚举字段的候选值（值 == 显示文本的字段）
CHOICES: dict[str, list[str]] = {
    "更新源": ["auto", "github", "gitee"],
    "OCR加速设备": ["auto", "cpu", "0", "1", "2", "3", "4", "5", "6", "7"],
    "OCR子进程": ["auto", "on", "off"],
    "运行结束后行为": ["none", "close_emulator", "close_program", "shutdown"],
}

#: 运行结束后行为：接口值 → UI 文案
BEHAVIOR_LABELS = [
    ("无", "none"),
    ("关闭模拟器", "close_emulator"),
    ("关闭程序", "close_program"),
    ("关机", "shutdown"),
]
BEHAVIOR_LABELS_DICT = {value: label for label, value in BEHAVIOR_LABELS}

HINTS: dict[str, str] = {
    "自动更新": "启动时检查 GitHub/Gitee 是否有新版本",
    "更新源": "auto=GitHub 优先、Gitee 兜底",
    "GithubPAT": "提高 GitHub 接口限额；留空也可以，属于敏感信息，不会写进日志",
    "MuMu安装路径": "填 MuMu 根目录（里面能找到 MuMuManager.exe）",
    "雷电安装路径": "填雷电根目录（里面能找到 ldconsole.exe）",
    "连点间隔": "连点器相邻两次点击的间隔（毫秒，20~2000）",
    "每日截图上限": "每个配置每天最多保留多少张自动截图，最小 100",
    "任务通知": "预设跑完/账号配置告一段落时弹系统通知",
    "OCR加速": "使用 DirectML GPU 推理；不可用时自动回退 CPU",
    "OCR加速设备": "auto=自动优先独显；cpu=纯 CPU；数字=指定适配器",
    "OCR低内存模式": "开启后 OCR 常驻内存更小，速度略慢",
    "OCR子进程": "auto=按低内存模式自动决定；on/off 强制开关",
    "启动提示": "程序启动时弹出使用引导弹窗",
    "错误自动截图": "任务错误/超时/异常时自动保存截图",
    "运行结束后行为": "预设跑完或账号配置告一段落后执行的动作；非“无”会先停止调度器",
}


@dataclass(frozen=True)
class FieldSpec:
    key: str
    label: str
    kind: str                       # bool / choice / int / path / secret / text
    default: str = ""
    choices: tuple[tuple[str, str], ...] = ()   # (显示文本, 接口值)
    minimum: int | None = None
    maximum: int | None = None
    hint: str = ""
    allow_empty: bool = False
    sensitive: bool = False


@dataclass(frozen=True)
class SectionSpec:
    title: str
    fields: tuple[FieldSpec, ...] = field(default_factory=tuple)


def _choices(*values: str) -> tuple[tuple[str, str], ...]:
    return tuple((v, v) for v in values)


#: 固定分区/字段顺序（用户 2026-12-09 反馈 9）
SECTIONS: tuple[SectionSpec, ...] = (
    SectionSpec("更新", (
        FieldSpec("自动更新", "自动更新", "bool", "False",
                  hint=HINTS["自动更新"]),
        FieldSpec("更新源", "更新源", "choice", "auto",
                  choices=_choices(*CHOICES["更新源"]), hint=HINTS["更新源"]),
        FieldSpec("GithubPAT", "GithubPAT", "secret", "",
                  hint=HINTS["GithubPAT"], allow_empty=True, sensitive=True),
    )),
    SectionSpec("助手依赖", (
        FieldSpec("MuMu安装路径", "MuMu 安装路径", "path", "",
                  hint=HINTS["MuMu安装路径"], allow_empty=True),
        FieldSpec("雷电安装路径", "雷电安装路径", "path", "",
                  hint=HINTS["雷电安装路径"], allow_empty=True),
        FieldSpec("连点间隔", "连点间隔(ms)", "int", "230",
                  minimum=20, maximum=2000, hint=HINTS["连点间隔"]),
        FieldSpec("每日截图上限", "每日截图上限", "int", "100",
                  minimum=100, maximum=100000, hint=HINTS["每日截图上限"]),
        FieldSpec("任务通知", "任务通知", "bool", "True", hint=HINTS["任务通知"]),
    )),
    SectionSpec("OCR图像文字识别", (
        FieldSpec("OCR加速", "OCR 加速", "bool", "True", hint=HINTS["OCR加速"]),
        FieldSpec("OCR加速设备", "OCR 加速设备", "choice", "auto",
                  choices=_choices(*CHOICES["OCR加速设备"]), hint=HINTS["OCR加速设备"]),
        FieldSpec("OCR低内存模式", "OCR 低内存模式", "bool", "False",
                  hint=HINTS["OCR低内存模式"]),
        FieldSpec("OCR子进程", "OCR 子进程", "choice", "auto",
                  choices=_choices(*CHOICES["OCR子进程"]), hint=HINTS["OCR子进程"]),
    )),
    SectionSpec("程序行为", (
        FieldSpec("启动提示", "启动提示", "bool", "True", hint=HINTS["启动提示"]),
        FieldSpec("错误自动截图", "错误自动截图", "bool", "True",
                  hint=HINTS["错误自动截图"]),
        FieldSpec("运行结束后行为", "运行结束后行为", "choice", "none",
                  choices=tuple(BEHAVIOR_LABELS), hint=HINTS["运行结束后行为"]),
    )),
)


def _is_bool(value: str) -> bool:
    return str(value).strip().lower() in ("true", "false")


def _widen(edit: QLineEdit) -> QLineEdit:
    edit.setMinimumWidth(px(360))
    edit.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
    return edit


class _Row:
    """一行：键 + 控件 + 原值。"""

    def __init__(self, section: str, key: str, kind: str, widget: QWidget,
                 original: str, sensitive: bool = False) -> None:
        self.section = section
        self.key = key
        self.kind = kind
        self.widget = widget
        self.original = original
        self.sensitive = sensitive
        self.revealed = False

    def value(self) -> str:
        if self.kind == "bool":
            on = self.widget.isChecked()
            if self.original.strip().islower():
                return "true" if on else "false"
            return "True" if on else "False"
        if self.kind == "int":
            return str(self.widget.value())
        if self.kind == "choice":
            data = self.widget.currentData()
            return str(data if data is not None else self.widget.currentText()).strip()
        edit = getattr(self.widget, "_edit", self.widget)
        return str(edit.text()).strip() if isinstance(edit, QLineEdit) else ""


class SettingsPage(QWidget):
    back = Signal()
    save_requested = Signal(list)
    reload_requested = Signal()
    reveal_requested = Signal(str, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows: list[_Row] = []
        self._values: dict[str, dict[str, str]] = {}
        self._behavior_prev = "none"
        self.behavior_combo = None

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(12), px(16), px(14))
        root.setSpacing(px(10))

        head = QHBoxLayout()
        self.back_btn = QPushButton("  返回")
        self.back_btn.setProperty("variant", "text")
        self.back_btn.setIcon(icons.icon("ArrowBackOutlined", COLORS["text_secondary"], px(16)))
        self.back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_btn.clicked.connect(self.back)
        head.addWidget(self.back_btn)

        self.title = QLabel("助手设置")
        self.title.setProperty("role", "title")
        head.addWidget(self.title)
        self.hint = QLabel("")
        self.hint.setProperty("role", "tertiary")
        head.addWidget(self.hint)
        head.addStretch(1)

        self.reload_btn = compact_button("重新载入")
        self.reload_btn.clicked.connect(self._on_reload)
        head.addWidget(self.reload_btn)
        self.save_btn = compact_button("保存修改", "CheckCircleOutlined", accent=True)
        self.save_btn.clicked.connect(self._on_save)
        head.addWidget(self.save_btn)
        root.addLayout(head)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.container = QWidget()
        self.container_layout = QVBoxLayout(self.container)
        self.container_layout.setContentsMargins(0, 0, 0, 0)
        self.container_layout.setSpacing(12)
        self.scroll.setWidget(self.container)
        root.addWidget(self.scroll, 1)

        self.status = QLabel("加载中…")
        self.status.setProperty("role", "tertiary")
        root.addWidget(self.status)

    # ---------------------------------------------------------------- 数据
    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        dense_form(self)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._hide_all_secrets()
        super().hideEvent(event)

    def set_values(self, data: dict[str, dict[str, str]]) -> None:
        self._values = data or {}
        raw = self._values.get(SECTION, {})
        if not isinstance(raw, dict):
            raw = {}
        self._rebuild(raw)
        total = len(self._rows)
        self.status.setText(f"已载入 {total} 项设置" if total else "没有可显示的设置")

    def _rebuild(self, raw: dict[str, str]) -> None:
        while self.container_layout.count():
            item = self.container_layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._rows.clear()
        self.behavior_combo = None

        for section in SECTIONS:
            panel = QFrame()
            panel.setObjectName("Panel")
            panel_layout = QVBoxLayout(panel)
            panel_layout.setContentsMargins(px(14), px(12), px(14), px(14))
            panel_layout.setSpacing(px(8))

            section_label = QLabel(section.title)
            section_label.setProperty("role", "section")
            panel_layout.addWidget(section_label)

            form = content_form(QFormLayout())
            form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            form.setHorizontalSpacing(px(12))
            form.setVerticalSpacing(px(8))
            for spec in section.fields:
                value = str(raw.get(spec.key, spec.default))
                widget, kind = self._make_widget(spec, value)
                label = QLabel(spec.label)
                if spec.hint:
                    label.setToolTip(spec.hint)
                form.addRow(label, widget)
                self._rows.append(_Row(
                    SECTION, spec.key, kind, widget, value,
                    sensitive=spec.sensitive and value == MASK,
                ))
                if spec.key == "运行结束后行为" and self.behavior_combo is not None:
                    self._behavior_prev = str(
                        self.behavior_combo.currentData() or "none")
                    self.behavior_combo.currentIndexChanged.connect(
                        self._on_behavior_changed)
            panel_layout.addLayout(form)
            dense_form(panel)
            self.container_layout.addWidget(panel)

        self.container_layout.addStretch(1)

    def _make_widget(self, spec: FieldSpec, value: str) -> tuple[QWidget, str]:
        text = str(value)
        if spec.kind == "bool":
            box = CheckMark("")
            box.setChecked(_is_bool(text) and text.strip().lower() == "true")
            if spec.hint:
                box.setToolTip(spec.hint)
            return box, "bool"

        if spec.kind == "path":
            holder = QWidget()
            row = QHBoxLayout(holder)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(px(6))
            edit = QLineEdit(text)
            edit.setPlaceholderText("未配置")
            _widen(edit)
            if spec.hint:
                edit.setToolTip(spec.hint)
            browse = compact_button("浏览…")
            browse.clicked.connect(lambda _=False, e=edit, k=spec.key: self._browse(e, k))
            row.addWidget(edit, 1)
            row.addWidget(browse)
            holder._edit = edit
            return holder, "path"

        if spec.kind == "secret":
            return self._make_secret_widget(spec, text), "text"

        if spec.kind == "choice":
            combo = NoWheelComboBox()
            combo.setEditable(False)
            for label, data in spec.choices:
                combo.addItem(label, data)
            idx = combo.findData(text)
            if idx < 0:
                combo.addItem(text, text)
                idx = combo.count() - 1
            combo.setCurrentIndex(idx)
            if spec.hint:
                combo.setToolTip(spec.hint)
            if spec.key == "运行结束后行为":
                self.behavior_combo = combo
            return fit_combo(combo), "choice"

        if spec.kind == "int":
            spin = NoWheelSpinBox()
            lo = spec.minimum if spec.minimum is not None else 0
            hi = spec.maximum if spec.maximum is not None else 100000
            spin.setRange(lo, hi)
            try:
                spin.setValue(int(float(text)))
            except (TypeError, ValueError):
                spin.setValue(lo)
            if spec.hint:
                spin.setToolTip(spec.hint)
            return fit_content(spin, px(100)), "int"

        edit = QLineEdit(text)
        _widen(edit)
        if spec.hint:
            edit.setToolTip(spec.hint)
        return edit, "text"

    def _make_secret_widget(self, spec: FieldSpec, value: str) -> QWidget:
        """敏感键：后端只给掩码，输入框留空 + 「显示/隐藏」切换。"""
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(px(6))
        masked = str(value or "") == MASK
        edit = QLineEdit("" if masked else str(value or ""))
        edit.setEchoMode(QLineEdit.EchoMode.Password)
        edit.setPlaceholderText("已配置（留空不修改）" if masked else "留空表示不使用")
        _widen(edit)
        if spec.hint:
            edit.setToolTip(spec.hint)
        button = compact_button("显示")
        button.setToolTip("显示/隐藏当前值（明文只在本机接口返回，不写日志）")
        button.clicked.connect(
            lambda _=False, k=spec.key, h=holder: self._toggle_secret(k, h))
        row.addWidget(edit, 1)
        row.addWidget(button)
        holder._edit = edit
        holder._reveal_btn = button
        holder._masked = masked
        holder._revealed = False
        return holder

    def _toggle_secret(self, key: str, holder: QWidget) -> None:
        if getattr(holder, "_revealed", False):
            self._hide_secret(holder)
            for row in self._rows:
                if row.widget is holder:
                    row.revealed = False
                    break
            return
        self.reveal_requested.emit(SECTION, key)

    def _hide_secret(self, holder: QWidget) -> None:
        edit = getattr(holder, "_edit", None)
        if isinstance(edit, QLineEdit):
            edit.setEchoMode(QLineEdit.EchoMode.Password)
            edit.setText("")
            edit.setPlaceholderText("已配置（留空不修改）")
        button = getattr(holder, "_reveal_btn", None)
        if isinstance(button, QPushButton):
            button.setText("显示")
        holder._masked = True
        holder._revealed = False

    def _hide_all_secrets(self) -> None:
        for row in self._rows:
            if not row.sensitive:
                continue
            self._hide_secret(row.widget)
            row.revealed = False

    def _browse(self, edit: QLineEdit, key: str) -> None:
        start = edit.text().strip() or "C:\\"
        chosen = QFileDialog.getExistingDirectory(self, f"选择「{key}」", start)
        if chosen:
            edit.setText(chosen)

    def _on_behavior_changed(self, _index: int) -> None:
        """非「无」行为需要用户确认，并解释运行结束判定。"""
        combo = self.behavior_combo
        if combo is None:
            return
        value = str(combo.currentData() or "none")
        if value == "none":
            self._behavior_prev = value
            return
        label = BEHAVIOR_LABELS_DICT.get(value, value)
        detail = (
            "运行结束判定：\n"
            "· 任务预设模式：勾选的任务全部执行完毕，调度器自动停止；\n"
            "· 账号配置模式：执行队列和就绪队列均为空，且下一个已启用任务的排期"
            "在 1 小时之后（或没有待执行任务）。\n\n"
            f"选择「{label}」后，会先停止调度器，再执行该动作。"
        )
        if value == "shutdown":
            detail += "\n\n⚠ 关机将关闭 Windows，请先保存其它工作。"
        answer = QMessageBox.question(
            self, "确认运行结束后行为", detail,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            combo.blockSignals(True)
            idx = combo.findData(self._behavior_prev)
            combo.setCurrentIndex(idx if idx >= 0 else 0)
            combo.blockSignals(False)
            return
        self._behavior_prev = value

    # ---------------------------------------------------------------- 动作
    def _on_reload(self) -> None:
        self.status.setText("正在重新载入…")
        self.reload_requested.emit()

    def set_revealed_value(self, section: str, key: str, value: str) -> None:
        """「显示」拿到明文：填进输入框并取消密码模式。"""
        row = next((r for r in self._rows
                    if r.section == section and r.key == key), None)
        if row is None:
            return
        holder = row.widget
        edit = getattr(holder, "_edit", None)
        if not isinstance(edit, QLineEdit):
            return
        plain = str(value or "")
        edit.setEchoMode(QLineEdit.EchoMode.Normal)
        edit.setText(plain)
        edit.setPlaceholderText("留空表示不使用")
        button = getattr(holder, "_reveal_btn", None)
        if isinstance(button, QPushButton):
            button.setText("隐藏")
        holder._masked = False
        holder._revealed = True
        row.original = plain
        row.revealed = True

    def _on_save(self) -> None:
        changes = []
        for row in self._rows:
            new = row.value()
            if row.sensitive and not row.revealed and not new:
                continue
            if new != row.original:
                if not new and row.key not in ALLOW_EMPTY:
                    QMessageBox.warning(self, "无法保存", f"「{row.key}」不能为空")
                    return
                changes.append({"section": row.section, "key": row.key, "value": new})
        if not changes:
            self.status.setText("没有改动")
            return
        for item in changes:
            row = next((r for r in self._rows
                        if r.section == item["section"] and r.key == item["key"]), None)
            if row is not None:
                row.original = item["value"]
                row.revealed = False
                if row.sensitive:
                    self._hide_secret(row.widget)
        self.save_requested.emit(changes)
        self.status.setText(f"已提交 {len(changes)} 项修改")

    def pending_count(self) -> int:
        count = 0
        for row in self._rows:
            if row.sensitive and not row.revealed and not row.value():
                continue
            if row.value() != row.original:
                count += 1
        return count


__all__ = ["SettingsPage", "SECTION", "SECTIONS", "CHOICES", "HINTS",
           "ALLOW_EMPTY", "BEHAVIOR_LABELS"]
