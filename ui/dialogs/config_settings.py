# -*- coding: utf-8 -*-
"""配置设置弹窗（二级页 ⚙）：**逐字段处理**，对齐原前端 `AssistantSettingsPanel.vue`。

为什么不做"通用 JSON 表单"：配置里既有枚举（截图模式/控制模式）、又有需要校验的
字符串（串口格式、六位二级密码）、还有只读字段（键位/版本）。直接 dump JSON 既难用
也容易把类型写坏，所以这里按前端的字段清单逐个写控件与校验：

| 字段 | 控件 | 校验 |
|---|---|---|
| 调试模式 | 拨杆（1/0） | — |
| 控制模式 | 下拉（MiniTouch=0） | 只有一种实现 |
| 串口 | 文本 + 「获取设备列表」 | `emulator-5560` / `127.0.0.1:16384` |
| 截图模式 | 下拉（DroidCastRaw/WindowCapture/U2/MuMu/LD） | — |
| 雷电/MuMu 实例索引 | 数字框 | 0~99 |
| 扫描间隔 | 数字框 | ≥100ms |
| 二级密码 | 密码框 | 六位或留空 |
| 保存截图 / 错误自动截图 / 自动更新 | 拨杆 | — |
| 键位 / 用户名 / 版本 | 只读 | — |

另附三个设备动作（原前端同款）：获取串口列表、重启 ADB、清理残留触点。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFormLayout, QFrame, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)

from ui.resources.theme import COLORS, px
from ui.widgets.common import text_button
from ui.widgets.switch import LineSwitch

SERIAL_RE = re.compile(r"^((\d{1,3}\.){3}\d{1,3}:\d+|emulator-\d+)$", re.IGNORECASE)

SCREEN_MODES = [("DroidCastRaw", 0), ("WindowCapture", 1), ("U2", 2), ("MuMu", 3), ("LD", 4)]
CONTROL_MODES = [("MiniTouch（唯一可用）", 0)]


@dataclass
class _Field:
    key: str
    label: str
    kind: str                     # switch / combo / text / int / serial / password / readonly
    hint: str = ""
    options: list | None = None
    lo: int = 0
    hi: int = 99
    original: object = None
    widget: QWidget | None = None

    def value(self):
        if self.kind == "switch":
            return 1 if self.widget.isChecked() else 0
        if self.kind == "combo":
            return int(self.widget.currentData())
        if self.kind == "int":
            return int(self.widget.value())
        return str(self.widget.text()).strip()


def build_fields(data: dict) -> list[_Field]:
    """按配置实际值构造字段（后端没有的键不显示）。"""
    defaults = [
        _Field("调试模式", "调试模式", "switch", "开启后任务会输出更多 DEBUG 日志"),
        _Field("控制模式", "控制模式", "combo", "目前只有 MiniTouch 一种实现",
               options=CONTROL_MODES),
        _Field("串口", "串口", "serial",
               "模拟器 adb 串口：emulator-5560 或 127.0.0.1:16384"),
        _Field("截图模式", "截图模式", "combo", "雷电选 LD，MuMu 选 MuMu", options=SCREEN_MODES),
        _Field("雷电实例索引", "雷电实例索引", "int", "雷电多开器里的实例序号", lo=0, hi=99),
        _Field("MuMu实例索引", "MuMu 实例索引", "int", "MuMu 多开器里的实例序号", lo=0, hi=99),
        _Field("扫描间隔", "扫描间隔(ms)", "int", "画面扫描间隔，太小会占 CPU", lo=100, hi=10000),
        _Field("二级密码", "二级密码", "password", "六位数字；没有就留空"),
        _Field("保存截图", "保存截图", "switch", "关闭后不再自动存截图（错误/超时仍会截）"),
        _Field("错误自动截图", "错误自动截图", "switch", ""),
        _Field("自动更新", "自动更新", "switch", ""),
        _Field("用户名", "用户名", "text", "改名请用首页右键菜单"),
        _Field("配置文件版本", "配置文件版本", "readonly", ""),
        _Field("配置类型", "配置类型", "readonly", ""),
    ]
    fields = [f for f in defaults if f.key in data]
    # 键位是坐标数组，只读展示数量
    if "键位" in data:
        keymap = data.get("键位")
        fields.append(_Field("键位", "键位", "readonly",
                              f"已保存 {len(keymap) if isinstance(keymap, list) else 0} 个键位"
                              "（键位在场景编辑器里改）"))
    for field in fields:
        field.original = data.get(field.key)
    return fields


class ConfigSettingsDialog(QDialog):
    saved = Signal(str, list)          # (config_id, [(key, value), ...])

    def __init__(self, config_id: str, data: dict, parent: QWidget | None = None,
                 http=None) -> None:
        super().__init__(parent)
        self.config_id = config_id
        raw = data or {}
        # GET /api/configs/{id} 返回 {id, username, config_type, setting_dics, tasks}：
        # 真正的配置字段在 setting_dics 里（之前直接读顶层 → 一个字段都没有，整页空白）
        fields_data = raw.get("setting_dics")
        if not isinstance(fields_data, dict):
            fields_data = raw
        self.data = dict(fields_data)
        self.data.setdefault("用户名", raw.get("username") or "")
        self.data.setdefault("配置类型", raw.get("config_type") or "")
        self.setWindowTitle(f"配置设置 · {self.data.get('用户名') or config_id}")
        self.resize(px(660), px(600))
        self._http = http
        self._fields = build_fields(self.data)
        self._serials: list[str] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(14), px(16), px(14))
        root.setSpacing(px(10))

        title = QLabel(f"{self.data.get('用户名') or config_id}  ·  {config_id}")
        title.setProperty("role", "title")
        root.addWidget(title)
        subtitle = QLabel("这里改配置本身（串口/密码/截图模式…）；"
                          "任务参数请点左侧任务树里的任务")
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

        for field in self._fields:
            field.widget = self._make_widget(field)
            cell = QWidget()
            cell_layout = QHBoxLayout(cell)
            cell_layout.setContentsMargins(0, 0, 0, 0)
            cell_layout.setSpacing(px(6))
            cell_layout.addWidget(field.widget, 1)
            if field.kind == "serial":
                pick = text_button("获取设备列表")
                pick.clicked.connect(self._open_serial_list)
                cell_layout.addWidget(pick)
            form.addRow(QLabel(field.label), cell)
            if field.hint:
                hint = QLabel(field.hint)
                hint.setProperty("role", "tertiary")
                hint.setWordWrap(True)
                form.addRow(QLabel(""), hint)

        scroll.setWidget(holder)
        root.addWidget(scroll, 1)

        # 设备动作（原前端同款）
        actions = QHBoxLayout()
        self.adb_btn = text_button("重启 ADB")
        self.adb_btn.clicked.connect(self._restart_adb)
        actions.addWidget(self.adb_btn)
        self.clean_btn = text_button("清理残留触点")
        self.clean_btn.clicked.connect(self._clean_contacts)
        actions.addWidget(self.clean_btn)
        actions.addStretch(1)
        root.addLayout(actions)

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

        if self._http is not None:
            self._http.json_ready.connect(self._on_json)

    # ---------------------------------------------------------------- 控件
    def _make_widget(self, field: _Field) -> QWidget:
        value = field.original
        if field.kind == "switch":
            switch = LineSwitch()
            switch.setChecked(bool(int(value or 0)) if not isinstance(value, bool)
                              else bool(value))
            return switch
        if field.kind == "combo":
            combo = QComboBox()
            combo.setEditable(False)
            for label, data in (field.options or []):
                combo.addItem(str(label), data)
            if value is not None:
                index = combo.findData(int(value))
                if index >= 0:
                    combo.setCurrentIndex(index)
            return combo
        if field.kind == "int":
            spin = QSpinBox()
            spin.setRange(field.lo, field.hi)
            try:
                spin.setValue(int(value))
            except (TypeError, ValueError):
                spin.setValue(field.lo)
            return spin
        edit = QLineEdit("" if value is None else str(value))
        if field.kind == "readonly":
            edit.setReadOnly(True)
            edit.setEnabled(False)
        if field.kind == "password":
            edit.setEchoMode(QLineEdit.EchoMode.Password)
            edit.setPlaceholderText("六位数字，留空表示没有")
        if field.kind == "serial":
            edit.setPlaceholderText("emulator-5560")
        return edit

    # ---------------------------------------------------------------- 设备动作
    def _open_serial_list(self) -> None:
        if self._http is None:
            self.hint.setText("未连接后端，无法获取设备列表")
            return
        self.hint.setText("正在获取设备列表…")
        self._http.get(f"/api/device/{self.config_id}/serial-list")

    def _restart_adb(self) -> None:
        if self._http is None:
            return
        self.hint.setText("正在重启 ADB…")
        self._http.post(f"/api/device/{self.config_id}/adb-restart", timeout=60.0)

    def _clean_contacts(self) -> None:
        if self._http is None:
            return
        self.hint.setText("正在清理残留触点…")
        self._http.post(f"/api/device/{self.config_id}/clean-stale-contacts", timeout=60.0)

    def _on_json(self, path: str, data) -> None:
        route = path.split("?")[0]
        if route.endswith("/serial-list"):
            serials = [str(x) for x in (data or {}).get("serials") or []]
            self._serials = serials
            if not serials:
                self.hint.setText("没有可用设备（先启动模拟器）")
                return
            chosen, ok = QInputDialog.getItem(self, "选择串口", "adb 设备：", serials, 0, False)
            if ok and chosen:
                for field in self._fields:
                    if field.kind == "serial":
                        field.widget.setText(chosen)
                        break
                self.hint.setText(f"已填入 {chosen}，记得点保存")
        elif route.endswith("/adb-restart"):
            serials = [str(x) for x in (data or {}).get("serials") or []]
            self.hint.setText(f"ADB 已重启，发现 {len(serials)} 个设备")
        elif route.endswith("/clean-stale-contacts"):
            had = bool((data or {}).get("had_stale"))
            self.hint.setText("已清理残留触点" if had else "未检测到残留触点，已清理一次")

    # ---------------------------------------------------------------- 保存
    def _on_save(self) -> None:
        changes = []
        for field in self._fields:
            if field.kind == "readonly":
                continue
            new = field.value()
            old = field.original
            if field.kind == "switch":
                old_norm = 1 if str(old).strip().lower() in ("1", "true") else 0
                if new == old_norm:
                    continue
            elif field.kind in ("int", "combo"):
                try:
                    if int(new) == int(old):
                        continue
                except (TypeError, ValueError):
                    pass
            elif str(new) == str(old or ""):
                continue

            problem = self._validate(field, new)
            if problem:
                self.hint.setText(problem)
                return
            changes.append((field.key, new))

        if not changes:
            self.hint.setText("没有改动")
            return
        self.saved.emit(self.config_id, changes)
        self.hint.setText(f"已提交 {len(changes)} 项")
        self.accept()

    @staticmethod
    def _validate(field: _Field, value) -> str:
        if field.kind == "serial":
            if not SERIAL_RE.match(str(value)):
                return "串口格式不正确：应为 emulator-5560 或 127.0.0.1:16384"
        if field.kind == "password":
            text = str(value)
            if text and len(text) != 6:
                return "二级密码必须是六位数字（留空表示没有）"
        return ""

    def changes(self) -> list:
        return [(f.key, f.value()) for f in self._fields
                if f.kind != "readonly" and str(f.value()) != str(f.original)]


__all__ = ["ConfigSettingsDialog", "SCREEN_MODES", "CONTROL_MODES", "SERIAL_RE", "COLORS"]
