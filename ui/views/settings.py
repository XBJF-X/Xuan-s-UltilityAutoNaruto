# -*- coding: utf-8 -*-
"""全局设置页（M4.1）。

**表单由 ``GET /api/settings`` 的返回自动生成**，不硬编码字段清单：
以后后端往 `setting.ini` 加一个键，这里会自动出现一行（零代码）。
控件类型按「键名 + 值的形态」推断：

| 判定 | 控件 |
|---|---|
| 值形如 ``True``/``False`` | 复选框（写回 ``True``/``False``） |
| 键名含「路径」 | 文本框 + 「浏览…」目录选择 |
| 键名含 ``PAT``/``Token`` | 密码框（不显示明文，也不写日志） |
| 值全是数字 | 数字框（「每日截图上限」最小 100） |
| 已知候选值（更新源/OCR 设备…） | **可编辑**下拉（允许手输，避免枚举猜错） |
| 其它 | 文本框 |

保存时**只提交改过的项**（一个键一次 PUT，与后端 ``SetSettingRequest`` 对齐）。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout,
    QWidget,
)

from ui.resources import icons
from ui.resources.theme import COLORS, px
from ui.widgets.common import compact_button, content_form, fit_combo, fit_content
from ui.widgets.controls import NoWheelComboBox, dense_form
from ui.widgets.spin import NoWheelSpinBox

SECTION = "助手设置"

#: 已知候选值（**可编辑**，允许用户手输其它合法值）
CHOICES: dict[str, list[str]] = {
    "更新源": ["auto", "github", "gitee"],
    "更新分支": ["v17", "dev", "master"],
    "OCR加速设备": ["cpu", "gpu"],
    "OCR子进程": ["auto", "on", "off"],
    "OCR低内存模式": ["true", "false"],
}

#: 文案补充说明（tooltip）
HINTS: dict[str, str] = {
    "MuMu安装路径": "填 MuMu 根目录（里面能找到 MuMuManager.exe），一键启动/启停模拟器要用",
    "雷电安装路径": "填雷电根目录（里面能找到 ldconsole.exe）",
    "GithubPAT": "提高 GitHub 接口限额；留空也可以，属于敏感信息，不会写进日志",
    "每日截图上限": "每个配置每天最多保留多少张自动截图，最小 100",
    "OCR加速设备": "核显机器建议 cpu，独显可用 gpu",
    "OCR低内存模式": "开启后 OCR 常驻内存更小，速度略慢",
    "OCR子进程": "auto=按低内存模式自动决定；on/off 强制开关",
    "连点间隔": "连点器每次点击的间隔（毫秒）",
}

#: 敏感键的掩码占位串（与后端 `backend/core/settings_store.py::MASK` 保持一致，
#: 属于接口契约）：值等于它表示"已配置但不可见"，输入框留空即"不修改"。
SENSITIVE_MASK = "********"

#: 这些键允许为空（路径/Token），其余不允许空值
ALLOW_EMPTY = {"MuMu安装路径", "雷电安装路径", "GithubPAT"}


def _is_bool(value: str) -> bool:
    return str(value).strip().lower() in ("true", "false")


def _is_int(value: str) -> bool:
    return str(value).strip().isdigit()


def _widen(edit: QLineEdit) -> QLineEdit:
    """长字段（路径 / PAT）给足宽度：表单是 ``FieldsStayAtSizeHint``，
    不给最小宽的话 QLineEdit 只会拿到 ~200px，长路径只显示开头几个字符。"""
    edit.setMinimumWidth(px(460))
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
        #: 敏感键（后端返回掩码）：留空 = 不修改；点「显示」后才拿明文
        self.sensitive = sensitive
        self.revealed = False

    def value(self) -> str:
        if self.kind == "bool":
            on = self.widget.isChecked()
            # 保留原有大小写风格（setting.ini 里既有 True 也有 true，别无意义地"改文件"）
            if self.original.strip().islower():
                return "true" if on else "false"
            return "True" if on else "False"
        if self.kind == "int":
            return str(self.widget.value())
        if self.kind == "choice":
            return str(self.widget.currentText()).strip()
        if self.kind == "path":
            # 路径行是「QLineEdit + 浏览按钮」的容器，输入框挂在 _edit 上
            edit = getattr(self.widget, "_edit", None)
            return str(edit.text()).strip() if edit is not None else ""
        edit = getattr(self.widget, "_edit", self.widget)
        return str(edit.text()).strip() if isinstance(edit, QLineEdit) else ""


class SettingsPage(QWidget):
    back = Signal()
    save_requested = Signal(list)      # [{"section","key","value"}, ...] 只含改动项
    reload_requested = Signal()
    #: 请求显示敏感键明文：(section, key) → app 去 GET `...?reveal=true`
    reveal_requested = Signal(str, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows: list[_Row] = []
        self._values: dict[str, dict[str, str]] = {}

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

        self.title = QLabel("设置")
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
        """显示后统一 dense（动态重建/顶层 polish 都可能改变控件高度）。"""
        super().showEvent(event)
        dense_form(self)

    def set_values(self, data: dict[str, dict[str, str]]) -> None:
        self._values = data or {}
        sections = [name for name, items in self._values.items() if items]
        # 页标题跟 section 走：只有一个 section 时直接用它（别把"全局设置"和"助手设置"混着写）
        self.title.setText(sections[0] if len(sections) == 1 else "全局设置")
        self._rebuild()
        total = sum(len(items) for items in self._values.values())
        self.status.setText(f"已载入 {total} 项设置" if total else "没有可显示的设置")

    def _rebuild(self) -> None:
        while self.container_layout.count():
            item = self.container_layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._rows.clear()

        for section_name, items in self._values.items():
            panel = QFrame()
            panel.setObjectName("Panel")
            panel_layout = QVBoxLayout(panel)
            panel_layout.setContentsMargins(px(14), px(12), px(14), px(14))
            panel_layout.setSpacing(px(8))

            section_label = QLabel(section_name)
            section_label.setProperty("role", "section")
            panel_layout.addWidget(section_label)

            form = content_form(QFormLayout())
            form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            form.setHorizontalSpacing(px(12))
            form.setVerticalSpacing(px(8))
            for key, value in items.items():
                widget, kind = self._make_widget(key, value)
                form.addRow(self._label(key), widget)
                self._rows.append(_Row(section_name, key, kind, widget, str(value),
                                       sensitive=str(value or "") == SENSITIVE_MASK))
            panel_layout.addLayout(form)
            dense_form(panel)
            self.container_layout.addWidget(panel)

        self.container_layout.addStretch(1)

    @staticmethod
    def _label(key: str) -> QLabel:
        label = QLabel(key)
        hint = HINTS.get(key)
        if hint:
            label.setToolTip(hint)
        return label

    def _make_widget(self, key: str, value: str) -> tuple[QWidget, str]:
        text = str(value)
        hint = HINTS.get(key, "")
        if _is_bool(text):
            box = QCheckBox("开启" if text.strip().lower() == "true" else "关闭")
            box.setChecked(text.strip().lower() == "true")
            box.toggled.connect(lambda on, b=box: b.setText("开启" if on else "关闭"))
            if hint:
                box.setToolTip(hint)
            return box, "bool"

        if "路径" in key:
            holder = QWidget()
            row = QHBoxLayout(holder)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(px(6))
            edit = QLineEdit(text)
            edit.setPlaceholderText("未配置")
            # 路径很长（雷电/MuMu 安装目录），必须给足宽度，否则只看到半个盘符
            _widen(edit)
            if hint:
                edit.setToolTip(hint)
            browse = compact_button("浏览…")
            browse.clicked.connect(lambda _=False, e=edit, k=key: self._browse(e, k))
            row.addWidget(edit, 1)
            row.addWidget(browse)
            holder._edit = edit          # 供 _Row.value() 取值（见 _Row）
            return holder, "path"

        if "PAT" in key or "Token" in key:
            return self._make_secret_widget(key, text, hint)

        if key in CHOICES or (_is_int(text) and key in ("每日截图上限", "连点间隔")):
            if key in CHOICES:
                combo = NoWheelComboBox()
                combo.setEditable(False)         # 枚举项用下拉框（用户反馈：不要可填输入框）
                combo.addItems(CHOICES[key])
                if text and text not in CHOICES[key]:
                    combo.addItem(text)
                combo.setCurrentText(text)
                if hint:
                    combo.setToolTip(hint)
                return fit_combo(combo), "choice"
            spin = NoWheelSpinBox()
            spin.setRange(100 if key == "每日截图上限" else 0, 100000)
            spin.setValue(int(text) if _is_int(text) else 0)
            spin.setSingleStep(10)
            if hint:
                spin.setToolTip(hint)
            return fit_content(spin, px(90)), "int"

        edit = QLineEdit(text)
        _widen(edit)
        if hint:
            edit.setToolTip(hint)
        return edit, "text"

    def _make_secret_widget(self, key: str, text: str, hint: str) -> tuple[QWidget, str]:
        """敏感键（PAT/Token）：**后端只给掩码**，这里留空 + 「显示」按钮。

        交互约定（防误删）：
        * 输入框默认空白，占位文案说明"已配置（留空不修改）"；
        * 点「显示」才请求明文（`?reveal=true`），此时输入框取消密码模式；
        * 用户什么都不改 → `_on_save` 跳过该项，绝不会把 PAT 抹掉。
        """
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(px(6))
        masked = str(text or "") == SENSITIVE_MASK
        # 掩码 → 留空（防把 ******** 写回）；明文（老后端/刚 reveal）→ 照常回填
        edit = QLineEdit("" if masked else str(text or ""))
        edit.setEchoMode(QLineEdit.EchoMode.Password)
        edit.setPlaceholderText("已配置（留空不修改）" if masked else "留空表示不使用")
        # GitHub PAT 有 40+ 位，窄了根本看不出填的是哪个 token
        _widen(edit)
        if hint:
            edit.setToolTip(hint)
        reveal = compact_button("显示")
        reveal.setToolTip("显示当前值（明文只在本机接口返回，不写日志）")
        reveal.clicked.connect(lambda _=False, k=key: self.reveal_requested.emit(SECTION, k))
        row.addWidget(edit, 1)
        row.addWidget(reveal)
        holder._edit = edit
        holder._reveal_btn = reveal
        return holder, "text"

    def _browse(self, edit: QLineEdit, key: str) -> None:
        start = edit.text().strip() or "C:\\"
        chosen = QFileDialog.getExistingDirectory(self, f"选择「{key}」", start)
        if chosen:
            edit.setText(chosen)

    # ---------------------------------------------------------------- 动作
    def _on_reload(self) -> None:
        self.status.setText("正在重新载入…")
        self.reload_requested.emit()

    def set_revealed_value(self, section: str, key: str, value: str) -> None:
        """「显示」按钮拿到明文后：填进输入框并取消密码模式。"""
        row = next((r for r in self._rows
                    if r.section == section and r.key == key), None)
        if row is None:
            return
        edit = getattr(row.widget, "_edit", None)
        if not isinstance(edit, QLineEdit):
            return
        edit.setEchoMode(QLineEdit.EchoMode.Normal)
        edit.setText(str(value or ""))
        edit.setPlaceholderText("留空表示不使用")
        # 拿到的就是当前真实值 → 作为"原值"，不改就不提交
        row.original = str(value or "")
        row.revealed = True

    def _on_save(self) -> None:
        changes = []
        for row in self._rows:
            new = row.value()
            if row.sensitive and not row.revealed and not new:
                # 后端只给了掩码、用户也没点「显示」也没输入：**视为不修改**，
                # 否则空串会把已配置的 PAT 抹掉。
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
                edit = getattr(row.widget, "_edit", None)
                if isinstance(edit, QLineEdit):
                    edit.setEchoMode(QLineEdit.EchoMode.Password)
                    edit.setText("")
                    edit.setPlaceholderText("已保存（留空不修改）")
        self.save_requested.emit(changes)
        self.status.setText(f"已提交 {len(changes)} 项修改")

    def pending_count(self) -> int:
        return sum(1 for r in self._rows
                   if not (r.sensitive and not r.revealed and not r.value())
                   and r.value() != r.original)


__all__ = ["SettingsPage", "SECTION", "CHOICES", "HINTS", "ALLOW_EMPTY"]
