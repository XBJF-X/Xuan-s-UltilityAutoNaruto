# -*- coding: utf-8 -*-
"""配置设置页（二级页 ⚙）：**手写分区**，叠加在"任务队列 + 实时日志"区域上。

为什么不用"批量解析配置字段"的通用表单（上一版的 `ConfigSettingsDialog`）：
配置里的字段语义各不相同——有联动（实例索引跟着截图模式）、有校验（串口/二级密码）、
有专用编辑器（键位要截图 + 拖拽）、还有一批不该出现在界面上的内部字段
（用户名/配置文件版本/配置类型）。批量解析只能把它们全 dump 出来，既不灵活也不好用。

布局（左侧任务树保持可见，和旧版体验一致）：

    ┌ 连接 ────────────────────────────┐
    │ 串口        [ 其他/手动模式必填，可从串口列表选择 ▾ ] │  ← 仅其他显示
    │ 控制模式    MiniTouch（只读）        │
    ├ 截图 ────────────────────────────┤
    │ 截图模式    [ LD ▾ ]                │
    │ 雷电实例索引 [ 3 ] 实际监听串口状态  ← 仅 LD 时显示    │
    │ MuMu实例索引 [ 1 ] 实际监听串口状态  ← 仅 MuMu 时显示  │
    │ 请确认实例索引与多开器内显示一致      │
    ├ 运行 / 账号 / 键位 / 诊断 ──────────┤
    └──────────────────────────────────┘
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox, QFormLayout, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QProgressBar, QScrollArea, QVBoxLayout, QWidget,
)

from ui.resources.theme import px
from ui.dialogs import confirm as confirm_dialog
from ui.widgets.common import (
    compact_button, content_form, fit_combo, fit_content,
    fit_editable_combo_placeholder, hint_label, icon_button,
)
from ui.widgets.controls import NoWheelComboBox, dense_form
from ui.widgets.spin import NoWheelSpinBox
from ui.serial_format import (
    SERIAL_RE, normalize_serial as normalize_serial_value,
    serial_error,
)
SCREEN_MODES = [("DroidCastRaw", 0), ("U2", 2), ("MuMu", 3), ("LD", 4)]
MODE_MUMU, MODE_LD = 3, 4
#: 模拟器定位方式：雷电/MuMu 只按“实例索引 → 运行进程实际监听端口”解析，
#: 不需要/不接受手填串口；其他（手动串口）必须填写串口。
#: 0 仅用于兼容旧配置（按截图模式推断），新建配置默认由 DefaultConfig 给出明确类型。
EMULATOR_TYPES = [
    ("自动（按截图模式，旧配置）", 0),
    ("雷电", 1),
    ("MuMu", 2),
    ("其他（手动串口）", 3),
]
EMULATOR_TYPE_LD, EMULATOR_TYPE_MUMU, EMULATOR_TYPE_OTHER = 1, 2, 3
#: 配置级“结束后执行”：只影响本配置；关闭模拟器包含关闭调度器。
FINISH_ACTIONS = [
    ("无", "none"),
    ("关闭调度器", "close_scheduler"),
    ("关闭模拟器", "close_emulator"),
]

#: 配置级敏感字段的掩码占位串（与后端 `services/config_service.CONFIG_SENSITIVE_KEYS`
#: 走同一个接口契约；值等于它表示"已配置但不可见"，输入框留空即"不修改"）。
SENSITIVE_MASK = "********"


def _panel(title: str) -> tuple[QFrame, QFormLayout]:
    panel = QFrame()
    panel.setObjectName("Panel")
    layout = QVBoxLayout(panel)
    layout.setContentsMargins(px(14), px(10), px(14), px(12))
    layout.setSpacing(px(6))
    head = QLabel(title)
    head.setProperty("role", "panel_title")
    layout.addWidget(head)
    form = content_form(QFormLayout())      # 字段跟着宽度拉伸（固定宽度很丑）
    form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    form.setHorizontalSpacing(px(12))
    form.setVerticalSpacing(px(8))
    layout.addLayout(form)
    return panel, form


class ConfigSettingsPage(QWidget):
    """手写配置页：只放"用户真的会改"的字段。"""

    back = Signal()
    saved = Signal(str)              # config_id
    #: 键位配置预检失败（reason）→ 由 app 弹 toast（本页只负责文案）
    keymap_open_failed = Signal(str)
    reset_corrupt_requested = Signal(str)
    reload_failed = Signal(str)

    def __init__(self, config_id: str, data: dict, http=None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.config_id = config_id
        self._http = http
        raw = data or {}
        self.load_state = str(raw.get("load_state") or "ok")
        self.load_error = str(raw.get("load_error") or "")
        self._reload_seq = 0
        self._reloading_tag: tuple | None = None
        self._reload_failed = False
        self._reload_pending = False
        self._http_tagged = False
        fields = raw.get("setting_dics") if isinstance(raw.get("setting_dics"), dict) else raw
        self.fields = dict(fields or {})
        self.username = str(raw.get("username") or self.fields.get("用户名") or config_id)
        self.config_type = str(raw.get("config_type")
                               or self.fields.get("配置类型") or "持久")
        self.tasks = raw.get("tasks") if isinstance(raw.get("tasks"), dict) else {}
        self._serials: list[str] = []
        self._original = dict(self.fields)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(px(8))

        # ---- 头部 ----
        head = QHBoxLayout()
        head.setSpacing(px(8))
        # 纯箭头 + tooltip（用户要求：不要文字，悬停提示"返回日志面板"）
        self.back_btn = icon_button("ArrowBackBold", "返回日志面板")
        self.back_btn.clicked.connect(self.back)
        head.addWidget(self.back_btn)
        title = QLabel(f"{self.username} · 配置设置")
        title.setProperty("role", "title")
        self.title_label = title
        head.addWidget(title)
        head.addStretch(1)
        self.reload_btn = compact_button("重新载入")
        self.reload_btn.clicked.connect(self._on_reload)
        head.addWidget(self.reload_btn)
        self.save_btn = compact_button("保存", "CheckCircleOutlined", accent=True)
        self.save_btn.clicked.connect(self._on_save)
        head.addWidget(self.save_btn)
        root.addLayout(head)

        self.invalid_banner = QFrame()
        self.invalid_banner.setObjectName("InvalidConfigBanner")
        invalid_layout = QHBoxLayout(self.invalid_banner)
        invalid_layout.setContentsMargins(px(10), px(6), px(8), px(6))
        invalid_layout.setSpacing(px(8))
        self.invalid_label = QLabel("")
        self.invalid_label.setProperty("role", "error_text")
        self.invalid_label.setWordWrap(True)
        invalid_layout.addWidget(self.invalid_label, 1)
        self.reset_invalid_btn = compact_button("重置损坏配置")
        self.reset_invalid_btn.clicked.connect(
            lambda: self.reset_corrupt_requested.emit(self.config_id))
        invalid_layout.addWidget(self.reset_invalid_btn)
        self.invalid_banner.setVisible(False)
        root.addWidget(self.invalid_banner)

        # ---- 滚动区：各分区 ----
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        holder = QWidget()
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 0, 0, 0)
        holder_layout.setSpacing(px(10))

        holder_layout.addWidget(self._build_connection())
        holder_layout.addWidget(self._build_screenshot())
        holder_layout.addWidget(self._build_runtime())
        holder_layout.addWidget(self._build_account())
        holder_layout.addWidget(self._build_keymap())
        holder_layout.addWidget(self._build_diagnostics())
        holder_layout.addStretch(1)
        scroll.setWidget(holder)
        self._scroll = scroll
        root.addWidget(scroll, 1)

        self.hint = QLabel("")
        self.hint.setProperty("role", "tertiary")
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)

        self._apply_mode_visibility()
        dense_form(self)
        self._fit_serial_width()
        self._keymap_pending = False
        self._keymap_dialog = None
        if self._http is not None:
            self._wire_http_signals(self._http)
            self._request_target()
        self._apply_invalid_state()

    def showEvent(self, event) -> None:  # noqa: N802
        """显示后统一 dense：QSS 首次 polish 会按 min-height 重置控件高度。"""
        super().showEvent(event)
        dense_form(self)
        self._fit_serial_width()

    def hideEvent(self, event) -> None:  # noqa: N802
        """离开页面时收起明文，避免密码长期停留在界面上。"""
        if getattr(self, "_password_revealed", False):
            self._hide_password()
        super().hideEvent(event)

    # ---------------------------------------------------------------- 分区
    def _build_connection(self) -> QFrame:
        panel, form = _panel("连接")

        self.emulator_type = NoWheelComboBox()
        self.emulator_type.setEditable(False)
        fit_combo(self.emulator_type)
        for label, value in EMULATOR_TYPES:
            self.emulator_type.addItem(label, value)
        try:
            type_value = int(self.fields.get("模拟器类型") or 0)
        except (TypeError, ValueError):
            type_value = 0
        type_index = self.emulator_type.findData(type_value)
        self.emulator_type.setCurrentIndex(type_index if type_index >= 0 else 0)
        self.emulator_type.currentIndexChanged.connect(self._on_emulator_type_changed)
        form.addRow(QLabel("模拟器类型"), self.emulator_type)

        self.serial_label = QLabel("串口")
        self.serial = NoWheelComboBox()
        self.serial.setEditable(True)
        self.serial.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.serial.lineEdit().setPlaceholderText("必填：emulator-5560 或 127.0.0.1:5557")
        fit_combo(self.serial)
        current = normalize_serial_value(self.fields.get("串口") or "")
        self._fill_serials([current] if current else [])
        self._fit_serial_width()
        serial_row = QWidget()
        self.serial_row = serial_row
        serial_layout = QHBoxLayout(serial_row)
        serial_layout.setContentsMargins(0, 0, 0, 0)
        serial_layout.setSpacing(px(6))
        serial_layout.addWidget(self.serial, 1)
        self.serial_pick = compact_button("串口列表")
        self.serial_pick.clicked.connect(self._open_serial_list)
        serial_layout.addWidget(self.serial_pick)
        form.addRow(self.serial_label, serial_row)
        self.serial_error = QLabel("")
        self.serial_error.setProperty("role", "error_text")
        self.serial_error.setWordWrap(True)
        self.serial_error.setVisible(False)
        form.addRow(self.serial_error)
        self.serial.currentTextChanged.connect(self._on_serial_text_changed)

        control = QLabel("MiniTouch（唯一可用）")
        form.addRow(QLabel("控制模式"), control)
        return panel

    def _fit_serial_width(self) -> None:
        """串口可编辑下拉框：保证占位提示/当前内容完整显示。

        串口为空时选项列表为空，若只靠 ``fit_combo`` 的 AdjustToContents，
        QComboBox 会把宽度按空选项压到 157px，placeholder 被截断。
        """
        if hasattr(self, "serial"):
            fit_editable_combo_placeholder(self.serial, min_w=px(260))

    def _build_screenshot(self) -> QFrame:
        panel, form = _panel("截图")
        self.screen_mode = NoWheelComboBox()
        self.screen_mode.setEditable(False)
        fit_combo(self.screen_mode)
        for label, value in SCREEN_MODES:
            self.screen_mode.addItem(label, value)
        index = self.screen_mode.findData(int(self.fields.get("截图模式") or 0))
        if index >= 0:
            self.screen_mode.setCurrentIndex(index)
        self.screen_mode.currentIndexChanged.connect(self._apply_mode_visibility)
        form.addRow(QLabel("截图模式"), self.screen_mode)

        self.ld_index = self._int_spin(self.fields.get("雷电实例索引"), 0, 9999)
        self.ld_index.valueChanged.connect(self._on_emulator_index_changed)
        self.ld_serial_auto = self._index_status_label()
        self.ld_index_row = self._make_index_row(self.ld_index, self.ld_serial_auto)
        self.ld_row_label = QLabel("雷电实例索引")
        form.addRow(self.ld_row_label, self.ld_index_row)

        self.mumu_index = self._int_spin(self.fields.get("MuMu实例索引"), 0, 99)
        self.mumu_index.valueChanged.connect(self._on_emulator_index_changed)
        self.mumu_serial_auto = self._index_status_label()
        self.mumu_index_row = self._make_index_row(self.mumu_index, self.mumu_serial_auto)
        self.mumu_row_label = QLabel("MuMu 实例索引")
        form.addRow(self.mumu_row_label, self.mumu_index_row)

        self.mode_hint = hint_label("")
        self.mode_hint.setProperty("role", "tertiary")
        form.addRow(self.mode_hint)
        return panel

    @staticmethod
    def _index_status_label() -> QLabel:
        """实例索引右侧的串口解析状态：紧凑单行，完整冲突放 tooltip。"""
        label = QLabel("")
        label.setProperty("role", "tertiary")
        label.setWordWrap(False)
        return label

    @staticmethod
    def _make_index_row(spin: NoWheelSpinBox, status: QLabel) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(px(6))
        layout.addWidget(spin)
        layout.addWidget(status, 1)
        return row

    def _build_runtime(self) -> QFrame:
        panel, form = _panel("运行")
        self.finish_action = NoWheelComboBox()
        for label, value in FINISH_ACTIONS:
            self.finish_action.addItem(label, value)
        current = str(self.fields.get("结束后执行") or "none").strip().lower()
        idx = self.finish_action.findData(current)
        self.finish_action.setCurrentIndex(idx if idx >= 0 else 0)
        self.finish_action.setToolTip(
            "仅影响本配置：关闭模拟器会先关闭调度器再关闭模拟器；全局关机等动作在全局设置中")
        form.addRow(QLabel("结束后执行"), self.finish_action)
        return panel

    def _build_account(self) -> QFrame:
        panel, form = _panel("账号")
        raw = str(self.fields.get("二级密码") or "")
        # 后端只给掩码（F1b）：输入框保持空白 + 「显示」按钮单独取明文，
        # 留空保存 = 不修改（否则空串会把已配置的密码抹掉）。
        self._password_masked = raw == SENSITIVE_MASK
        self._password_revealed = False
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(px(6))
        self.password = QLineEdit("" if self._password_masked else raw)
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        fit_content(self.password, px(140))
        self.password.setPlaceholderText(
            "已配置（留空不修改）" if self._password_masked else "六位数字，留空表示没有")
        row.addWidget(self.password)
        self.password_reveal_btn = compact_button("显示")
        self.password_reveal_btn.setToolTip("显示/隐藏当前二级密码（明文只在本机接口返回，不写日志）")
        self.password_reveal_btn.setVisible(self._password_masked)
        self.password_reveal_btn.clicked.connect(self._toggle_password)
        row.addWidget(self.password_reveal_btn)
        form.addRow(QLabel("二级密码"), holder)
        return panel

    def _toggle_password(self) -> None:
        """「显示/隐藏」切换（用户 2026-12-09 反馈 2）。"""
        if self._password_revealed:
            self._hide_password()
        else:
            self._reveal_password()

    def _reveal_password(self) -> None:
        """「显示」：单键接口取明文（`?reveal=true`），绝不随详情整表返回。"""
        if self._http is None:
            self.hint.setText("未连接后端，无法显示二级密码")
            return
        self.hint.setText("正在读取二级密码…")
        self.password_reveal_btn.setEnabled(False)
        self._http.get(f"/api/configs/{self.config_id}/setting/二级密码?reveal=true",
                       timeout=10.0)

    def _hide_password(self) -> None:
        """隐藏明文：清空输入框并恢复密码模式；空值保存 = 不修改。"""
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setText("")
        self.password.setPlaceholderText("已配置（留空不修改）")
        self._password_masked = True
        self._password_revealed = False
        self.password_reveal_btn.setText("显示")
        self.password_reveal_btn.setEnabled(True)
        self.password_reveal_btn.setVisible(True)
        self.hint.setText("已隐藏二级密码")

    def set_revealed_value(self, key: str, value: str) -> None:
        """拿到明文后填进输入框并取消密码模式（仅二级密码）。"""
        if key != "二级密码":
            return
        plain = str(value or "")
        self.password.setEchoMode(QLineEdit.EchoMode.Normal)
        self.password.setText(plain)
        self.password.setPlaceholderText("六位数字，留空表示没有")
        # 拿到的就是当前真实值 → 作为"原值"，不修改就不会提交
        self._original["二级密码"] = plain
        self._password_masked = False
        self._password_revealed = True
        self.password_reveal_btn.setEnabled(True)
        self.password_reveal_btn.setVisible(True)
        self.password_reveal_btn.setText("隐藏")
        self.hint.setText("已显示二级密码当前值" if plain else "该配置当前没有二级密码")

    def _build_keymap(self) -> QFrame:
        panel, form = _panel("键位")
        keymap = self.fields.get("键位")
        count = len(keymap) if isinstance(keymap, list) else 0
        self.keymap_label = QLabel(f"已保存 {count} 个键位")
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(px(6))
        row_layout.addWidget(self.keymap_label, 1)
        self.keymap_btn = compact_button("打开键位配置")
        self.keymap_btn.clicked.connect(self._open_keymap)
        row_layout.addWidget(self.keymap_btn)
        form.addRow(QLabel("键位"), row)
        # 取图期间的不确定态进度条（用户要求"有感知"）：只在忙时显示
        self.keymap_busy = QProgressBar()
        self.keymap_busy.setRange(0, 0)          # 0/0 = 不确定态滚动
        self.keymap_busy.setTextVisible(False)
        self.keymap_busy.setFixedHeight(px(4))
        self.keymap_busy.setVisible(False)
        form.addRow(self.keymap_busy)
        form.addRow(hint_label("需要模拟器已启动并打开到训练场的键位编辑页（用截图当背景拖动 1~10）"))
        return panel

    def _build_diagnostics(self) -> QFrame:
        panel, form = _panel("诊断")
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(px(6))
        self.clean_btn = compact_button("清理残留触点")
        self.clean_btn.clicked.connect(self._clean_contacts)
        row_layout.addWidget(self.clean_btn)
        row_layout.addStretch(1)
        form.addRow(QLabel("触摸"), row)
        form.addRow(hint_label("连点过程中设备端进程被杀会导致触点一直按着，用这个清一下"))
        return panel

    @staticmethod
    def _int_spin(value, low: int, high: int) -> QWidget:
        spin = NoWheelSpinBox()          # 不响应滚轮，避免滚页面时误改
        spin.setRange(low, high)
        try:
            spin.setValue(int(value))
        except (TypeError, ValueError):
            spin.setValue(low)
        return fit_content(spin, px(90))

    # ---------------------------------------------------------------- 联动
    def _emulator_type_value(self) -> int:
        try:
            return int(self.emulator_type.currentData() or 0)
        except (TypeError, ValueError, AttributeError):
            return 0

    def _screen_mode_value(self) -> int:
        try:
            return int(self.screen_mode.currentData() or 0)
        except (TypeError, ValueError, AttributeError):
            return 0

    def _sync_screen_mode_options(self) -> None:
        """其他（手动串口）无实例索引：截图模式只保留 DroidCastRaw / U2。"""
        if not hasattr(self, "screen_mode"):
            return
        if self._emulator_type_value() == EMULATOR_TYPE_OTHER:
            options = [(label, value) for label, value in SCREEN_MODES
                       if value not in (MODE_MUMU, MODE_LD)]
        else:
            options = list(SCREEN_MODES)
        current = [(self.screen_mode.itemText(i), self.screen_mode.itemData(i))
                   for i in range(self.screen_mode.count())]
        if current == options:
            return
        keep = self._screen_mode_value()
        values = [value for _label, value in options]
        if keep not in values:
            keep = 0
        self.screen_mode.blockSignals(True)
        try:
            self.screen_mode.clear()
            for label, value in options:
                self.screen_mode.addItem(label, value)
            index = self.screen_mode.findData(keep)
            self.screen_mode.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self.screen_mode.blockSignals(False)

    @staticmethod
    def _family_of(type_value: int, mode_value: int) -> str:
        """按类型/截图模式推断 family（与后端 detect_emulator_kind 口径一致）。"""
        if type_value == EMULATOR_TYPE_LD:
            return "ld"
        if type_value == EMULATOR_TYPE_MUMU:
            return "mumu"
        if type_value == EMULATOR_TYPE_OTHER:
            return "other"
        return {MODE_MUMU: "mumu", MODE_LD: "ld"}.get(mode_value, "other")

    def _emulator_family(self) -> str:
        """当前界面选择的 family：ld / mumu / other / ""（自动但无法推断）。"""
        return self._family_of(self._emulator_type_value(),
                               self._screen_mode_value())

    def _serial_editable(self) -> bool:
        """只有其他/手动模式允许编辑串口；LD/MuMu 由实际监听端口确定。"""
        return self._emulator_family() == "other"

    def _serial_required(self) -> bool:
        """只有「其他（手动串口）」必须填写；雷电/MuMu 留空表示自动。"""
        return self._emulator_family() == "other"

    @property
    def serial_auto(self) -> QLabel:
        """当前可见实例索引右侧的串口解析状态（兼容按 family 取活动标签）。"""
        return (self.mumu_serial_auto if self._emulator_family() == "mumu"
                else self.ld_serial_auto)

    def _on_emulator_index_changed(self, *_args) -> None:
        self._target_payload = {}
        self._apply_mode_visibility()

    def _on_emulator_type_changed(self, *_args) -> None:
        """类型是主定位入口：LD/MuMu 时同步截图模式，避免类型/截图互相矛盾。"""
        self._target_payload = {}
        value = self._emulator_type_value()
        desired = {EMULATOR_TYPE_LD: MODE_LD,
                   EMULATOR_TYPE_MUMU: MODE_MUMU}.get(value)
        if desired is not None and hasattr(self, "screen_mode"):
            index = self.screen_mode.findData(desired)
            if index >= 0 and self.screen_mode.currentIndex() != index:
                self.screen_mode.blockSignals(True)
                try:
                    self.screen_mode.setCurrentIndex(index)
                finally:
                    self.screen_mode.blockSignals(False)
        self._apply_mode_visibility()

    def _apply_mode_visibility(self, *_args) -> None:
        self._sync_screen_mode_options()
        # 显式类型对应的截图模式必须一致；初始化/重载时也做一次无信号同步，
        # 避免界面显示“雷电 + MuMu 截图”的混合状态。
        value = self._emulator_type_value()
        desired = {EMULATOR_TYPE_LD: MODE_LD,
                   EMULATOR_TYPE_MUMU: MODE_MUMU}.get(value)
        if desired is not None and hasattr(self, "screen_mode"):
            index = self.screen_mode.findData(desired)
            if index >= 0 and self.screen_mode.currentIndex() != index:
                self.screen_mode.blockSignals(True)
                try:
                    self.screen_mode.setCurrentIndex(index)
                finally:
                    self.screen_mode.blockSignals(False)
        family = self._emulator_family()
        self._last_emulator_family = family
        show_ld = family == "ld"
        show_mumu = family == "mumu"
        editable = family == "other"
        if hasattr(self, "ld_row_label"):
            self.ld_row_label.setVisible(show_ld)
            self.ld_index_row.setVisible(show_ld)
            self.mumu_row_label.setVisible(show_mumu)
            self.mumu_index_row.setVisible(show_mumu)
        if hasattr(self, "screen_mode"):
            # 显式 LD/MuMu 类型固定截图模式；旧自动/其他才允许改截图模式。
            self.screen_mode.setEnabled(self._emulator_type_value() in (0, EMULATOR_TYPE_OTHER))
        if hasattr(self, "serial"):
            self.serial.setEnabled(editable)
            self.serial_label.setVisible(editable)
            self.serial_row.setVisible(editable)
            self.serial_pick.setVisible(editable)
            self.serial.setVisible(editable)
            if not editable:
                self.serial.blockSignals(True)
                try:
                    self.serial.setCurrentText("")
                finally:
                    self.serial.blockSignals(False)
                self.serial_error.setText("")
                self.serial_error.setVisible(False)
            self.serial_label.setText("串口")
            line = self.serial.lineEdit()
            if line is not None:
                line.setPlaceholderText("必填：emulator-5560 或 127.0.0.1:5557")
                self._fit_serial_width()
            target = getattr(self, "_target_payload", None) or {}
            conflict = str(target.get("conflict") or "")
            actual = str(target.get("actual_serial") or "")
            online_serial = str(target.get("online_serial") or "")
            adb_online = bool(target.get("adb_online"))
            note = str(target.get("note") or "")
            status_text, status_tip = "", ""
            if family in ("ld", "mumu"):
                if conflict:
                    status_text = "⚠ 实例目标冲突"
                    status_tip = conflict
                elif actual:
                    if adb_online and online_serial and online_serial != actual:
                        status_text = f"实际串口 {actual}（ADB 在线别名 {online_serial}）"
                    elif adb_online:
                        status_text = f"实际串口 {actual}（ADB 在线）"
                    else:
                        status_text = f"实际串口 {actual}（实例运行，ADB 未在线）"
                    status_tip = note
                elif target:
                    status_text = "实例未运行或监听端口未确认"
                    status_tip = note or status_text
                else:
                    status_text = "启动后按实例监听端口自动确认实际串口"
                    status_tip = status_text
                self._validate_serial_inline()
            for label in (self.ld_serial_auto, self.mumu_serial_auto):
                label.setText(status_text)
                label.setToolTip(status_tip)
        if hasattr(self, "mode_hint"):
            if show_ld or show_mumu:
                self.mode_hint.setText("只需填写实例索引；实际串口由目标实例进程的监听端口自动确认")
            elif self._emulator_type_value() == EMULATOR_TYPE_OTHER:
                self.mode_hint.setText(
                    "其他（手动串口）：请手动填写串口，并确认模拟器已启动；"
                    "截图模式仅可选 DroidCastRaw 或 U2")
            else:
                self.mode_hint.setText("其他/自动模式：请手动填写串口，并确认模拟器已启动")

    # ---------------------------------------------------------------- 动作
    def _fill_serials(self, serials: list[str]) -> None:
        self._serials = [str(x) for x in serials if str(x)]
        current = normalize_serial_value(
            self.serial.currentText() if self.serial.count()
            else self.fields.get("串口") or "")
        self.serial.blockSignals(True)
        try:
            self.serial.clear()
            for serial in self._serials:
                self.serial.addItem(serial)
            if current:
                # 手动输入值必须保留，不能因为设备列表里没有就清掉。
                if self.serial.findText(current) < 0:
                    self.serial.addItem(current)
                self.serial.setCurrentText(current)
            elif self._serials:
                self.serial.setCurrentIndex(0)
        finally:
            self.serial.blockSignals(False)
        self._validate_serial_inline()

    def _on_serial_text_changed(self, text: str) -> None:
        """输入时自动把全角冒号换成半角，并实时显示格式提示。"""
        if not self._serial_editable():
            return
        fixed = normalize_serial_value(text)
        if fixed != text:
            line = self.serial.lineEdit()
            if line is not None:
                pos = line.cursorPosition()
                self.serial.blockSignals(True)
                try:
                    self.serial.setEditText(fixed)
                    line.setCursorPosition(max(0, pos + len(fixed) - len(text)))
                finally:
                    self.serial.blockSignals(False)
        # 手输/清空串口后旧的解析/冲突结果不再对应当前输入；刷新提示，保存后再向后端确认。
        self._target_payload = {}
        self._apply_mode_visibility()

    def _validate_serial_inline(self, text: str | None = None) -> bool:
        if not self._serial_editable():
            if hasattr(self, "serial_error"):
                self.serial_error.setText("")
                self.serial_error.setVisible(False)
            return True
        value = self.serial.currentText() if text is None else text
        error = serial_error(value)
        if hasattr(self, "serial_error"):
            self.serial_error.setText(error)
            self.serial_error.setVisible(bool(error))
        return not error

    def _open_serial_list(self) -> None:
        if not self._serial_editable():
            self.hint.setText("LD/MuMu 的串口由实例监听端口自动确认，无需也不支持手填")
            return
        if self._http is None:
            self.hint.setText("未连接后端，无法获取串口列表")
            return
        from ui.dialogs.serial_list import SerialListDialog

        # 不要先把缓存里的“当前串口”当列表打开：请求返回前应显示“获取中”，
        # 否则用户会看到 1 个串口突然跳成 4 个。当前串口只用于响应后的选中。
        dialog = SerialListDialog(self.config_id, [], self._http,
                                  self.serial.currentText(), self)
        if self._http is not None:
            dialog.set_loading("正在获取串口列表…")
            self._http.get(
                f"/api/device/{self.config_id}/serial-list", timeout=20.0)
        if dialog.exec() == dialog.DialogCode.Accepted:
            chosen = dialog.selected()
            if chosen:
                if self.serial.findText(chosen) < 0:
                    self.serial.addItem(chosen)
                self.serial.setCurrentText(chosen)
                self.hint.setText(f"已选择串口 {chosen}，记得点保存")

    def _open_keymap(self) -> None:
        """打开键位配置：**先真的截一张图**，截到才进窗口。

        用户反馈（第十二轮）：模拟器关掉了，点进去仍然"预检通过"并开始取截图。
        原因是 `/scheduler/precheck` 为了 adb 冷启动容错，把"设备列表为空/查不到串口"
        降级成**警告**，而这里只看 errors —— "预检通过"并不代表能截图。

        现在改用截图接口作**唯一门禁**（截不到就返回 500 + 具体原因），
        并且整个过程都有可见进度（按钮置灰 + 进度条 + 提示文字），不静默等待。
        """
        if self._http is None:
            self.hint.setText("未连接后端，无法打开键位配置")
            return
        self._keymap_pending = True
        self._set_keymap_busy(True, "正在检查模拟器并获取画面…（约 3~10 秒）")
        self._http.get(f"/api/device/{self.config_id}/screenshot", timeout=60.0)

    def _set_keymap_busy(self, busy: bool, text: str = "") -> None:
        """键位获取期间的可见进度（进度条 + 按钮状态 + 提示文字）。"""
        self.keymap_busy.setVisible(busy)
        self.keymap_btn.setEnabled(not busy)
        if text:
            self.hint.setText(text)

    def _show_keymap_dialog(self, prefetched: dict | None = None) -> None:
        from ui.dialogs.keymap import KeymapDialog

        dialog = KeymapDialog(self.config_id, self.fields.get("键位") or [],
                              self._http, self, prefetched=prefetched)
        # 只有专用接口保存成功（对话框收到 ok 回执）才会发出 saved；
        # 失败时对话框保留并提示，页面字段/标签不变。
        dialog.saved.connect(self._on_keymap_saved)
        dialog.finished.connect(self._on_keymap_dialog_finished)
        self._keymap_dialog = dialog
        dialog.show()
        dialog.start()

    def _on_keymap_dialog_finished(self, *_args) -> None:
        self._keymap_dialog = None

    def _on_keymap_saved(self, keymap) -> None:
        """键位专用接口保存成功：同步页面字段/标签并触发配置刷新。"""
        saved = list(keymap) if isinstance(keymap, (list, tuple)) else []
        self.fields["键位"] = saved
        self._original["键位"] = list(saved)
        self.keymap_label.setText(f"已保存 {len(saved)} 个键位")
        self.hint.setText(
            f"键位已保存（{len(saved)} 个键位）；运行中的任务需重新启动后生效")
        self.saved.emit(self.config_id)

    def _clean_contacts(self) -> None:
        if self._http is None:
            return
        self.hint.setText("正在清理残留触点…")
        self._http.post(f"/api/device/{self.config_id}/clean-stale-contacts", timeout=60.0)

    def _on_reload(self) -> None:
        if self._http is None:
            return
        if self.changes():
            if not confirm_dialog.confirm(
                    self, "重新载入配置",
                    "当前有未保存的修改，重新载入将丢弃这些编辑，是否继续？",
                    confirm_text="重新载入", cancel_text="取消", destructive=True):
                self.hint.setText("已取消重新载入（保留未保存修改）")
                return
        self._reload_seq += 1
        seq = self._reload_seq
        tag = ("config.reload", self.config_id, seq)
        self._reloading_tag = tag
        self._reload_failed = False
        self._reload_pending = True
        self.hint.setText("正在重新载入配置…")
        self._call_http("get", f"/api/configs/{self.config_id}", tag=tag)

    def _wire_http_signals(self, http) -> None:
        self._http_tagged = hasattr(http, "json_tagged")
        if self._http_tagged:
            http.json_tagged.connect(self._on_json_tagged)
            if hasattr(http, "failed_tagged"):
                http.failed_tagged.connect(self._on_failed_tagged)
            elif hasattr(http, "failed"):
                http.failed.connect(
                    lambda path, msg: self._on_failed_tagged(path, "", msg))
        else:
            if hasattr(http, "json_ready"):
                http.json_ready.connect(self._on_json)

    def _call_http(self, method: str, path: str, *args, tag=None, **kwargs) -> None:
        if self._http is None:
            return
        fn = getattr(self._http, method)
        if self._http_tagged:
            fn(path, *args, tag=tag, **kwargs)
        else:
            fn(path, *args, **kwargs)

    def _on_json_tagged(self, path: str, tag, data) -> None:
        if (isinstance(tag, tuple) and tag and tag[0] == "config.reload"):
            if (len(tag) > 1 and str(tag[1]) != self.config_id) or (
                    len(tag) > 2 and tag[2] != self._reload_seq):
                return                       # 乱序/旧配置重载回执
            self._reloading_tag = None
            self._reload_pending = False
            if isinstance(data, dict):
                self.apply_loaded(data)
            else:
                self._mark_reload_failed("重新载入返回格式异常")
            return
        self._on_json(path, data)

    def _on_failed_tagged(self, path: str, tag, message: str) -> None:
        if (isinstance(tag, tuple) and tag and tag[0] == "config.reload"):
            if (len(tag) > 1 and str(tag[1]) != self.config_id) or (
                    len(tag) > 2 and tag[2] != self._reload_seq):
                return
            self._mark_reload_failed(str(message))
            return
        if path.split("?")[0].endswith(f"/configs/{self.config_id}"):
            self._mark_reload_failed(str(message))

    def _mark_reload_failed(self, message: str) -> None:
        self._reloading_tag = None
        self._reload_pending = False
        self._reload_failed = True
        self.hint.setText(f"重新载入失败：{message}（请先成功重新载入再保存）")
        self.reload_failed.emit(str(message))

    def _on_failed(self, path: str, message: str) -> None:
        """兼容镜像信号/直接调用：配置重载失败必须留在页面并阻止旧基线保存。"""
        route = path.split("?")[0]
        if (route == f"/api/configs/{self.config_id}"
                or self._reloading_tag is not None):
            self._mark_reload_failed(str(message))

    def apply_loaded(self, data: dict) -> None:
        """M-28：消费重载响应后刷新全部字段/控件/原值/脏状态（丢弃未保存编辑）。"""
        raw = data if isinstance(data, dict) else {}
        fields = raw.get("setting_dics") if isinstance(raw.get("setting_dics"), dict) else raw
        self.fields = dict(fields or {})
        self.username = str(raw.get("username") or self.fields.get("用户名")
                            or self.config_id)
        self.config_type = str(raw.get("config_type")
                               or self.fields.get("配置类型") or self.config_type)
        self.tasks = raw.get("tasks") if isinstance(raw.get("tasks"), dict) else {}
        if "load_state" in raw:
            self.load_state = str(raw.get("load_state") or "ok")
        if "load_error" in raw:
            self.load_error = str(raw.get("load_error") or "")
        self._original = dict(self.fields)
        self._target_payload = {}
        self._serials = []
        if hasattr(self, "title_label"):
            self.title_label.setText(f"{self.username} · 配置设置")
        self._password_revealed = False
        self._reload_failed = False
        self._reloading_tag = None
        self._reload_pending = False

        # 逐控件回填（屏蔽信号，避免触发联动写回/误标脏）
        widgets = [self.emulator_type, self.screen_mode, self.ld_index,
                   self.mumu_index, self.serial, self.finish_action]
        for widget in widgets:
            widget.blockSignals(True)
        try:
            try:
                type_value = int(self.fields.get("模拟器类型") or 0)
            except (TypeError, ValueError):
                type_value = 0
            idx = self.emulator_type.findData(type_value)
            self.emulator_type.setCurrentIndex(idx if idx >= 0 else 0)
            mode = int(self.fields.get("截图模式") or 0)
            idx = self.screen_mode.findData(mode)
            if idx >= 0:
                self.screen_mode.setCurrentIndex(idx)
            for spin, key, low in ((self.ld_index, "雷电实例索引", 0),
                                   (self.mumu_index, "MuMu实例索引", 0)):
                try:
                    spin.setValue(max(low, int(self.fields.get(key) or 0)))
                except (TypeError, ValueError):
                    spin.setValue(low)
            serial = normalize_serial_value(self.fields.get("串口") or "")
            self.serial.clear()
            if serial:
                self.serial.addItem(serial)
                self.serial.setCurrentText(serial)
            finish = str(self.fields.get("结束后执行") or "none").strip().lower()
            idx = self.finish_action.findData(finish)
            self.finish_action.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            for widget in widgets:
                widget.blockSignals(False)

        raw_password = str(self.fields.get("二级密码") or "")
        self._password_masked = raw_password == SENSITIVE_MASK
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setText("" if self._password_masked else raw_password)
        self.password.setPlaceholderText(
            "已配置（留空不修改）" if self._password_masked
            else "六位数字，留空表示没有")
        self.password_reveal_btn.setText("显示")
        self.password_reveal_btn.setEnabled(True)
        self.password_reveal_btn.setVisible(self._password_masked)

        keymap = self.fields.get("键位")
        count = len(keymap) if isinstance(keymap, list) else 0
        self.keymap_label.setText(f"已保存 {count} 个键位")
        self._last_emulator_family = self._emulator_family()
        self._apply_mode_visibility()
        self._apply_invalid_state()
        self.hint.setText("已重新载入最新配置")

    def _apply_invalid_state(self) -> None:
        invalid = str(self.load_state or "").lower() == "invalid"
        if invalid:
            reason = self.load_error or "配置文件损坏"
            self.invalid_label.setText(f"配置损坏（只读）：{reason}；普通保存已禁用")
            self.invalid_banner.show()
            self.reset_invalid_btn.show()
            self.reset_invalid_btn.setEnabled(True)
            self._scroll.setEnabled(False)
            self.save_btn.setEnabled(False)
            self.hint.setText(f"配置损坏（只读）：{reason}")
        else:
            self.invalid_banner.hide()
            self.reset_invalid_btn.hide()
            self.reset_invalid_btn.setEnabled(False)
            self._scroll.setEnabled(True)
            self.save_btn.setEnabled(True)

    def set_load_state(self, load_state: str, load_error: str = "") -> None:
        """H-06：刷新 INVALID 只读态（重置成功后清除提示/启用控件）。"""
        self.load_state = str(load_state or "ok")
        self.load_error = str(load_error or "")
        self._apply_invalid_state()

    def _on_json(self, path: str, data) -> None:
        route = path.split("?")[0]
        if (route == f"/api/configs/{self.config_id}"
                and self._reload_pending and isinstance(data, dict)):
            self._reload_pending = False
            self._reloading_tag = None
            self.apply_loaded(data)
            return
        if route.endswith("/setting/二级密码") and isinstance(data, dict) \
                and "value" in data:
            # 「显示」按钮的单键响应（含 ?reveal=true 的明文）
            self.set_revealed_value("二级密码", str(data.get("value") or ""))
            return
        if route.endswith("/emulator-target") and isinstance(data, dict):
            self._target_payload = dict(data)
            self._apply_mode_visibility()
            return
        if route.endswith("/clean-stale-contacts"):
            had = bool((data or {}).get("had_stale"))
            self.hint.setText("已清理残留触点" if had else "未检测到残留触点，已清理一次")
        elif route.endswith("/serial-list"):
            serials = [str(x) for x in (data or {}).get("serials") or []]
            self._fill_serials(serials)
            self.hint.setText(f"发现 {len(serials)} 个串口")
        elif "/precheck" in route and getattr(self, "_keymap_pending", False):
            self._keymap_pending = False
            errors = [str(x) for x in (data or {}).get("errors") or []]
            if errors:
                # 保留分支仅为兼容：新流程不再用 precheck 当门禁（见 _open_keymap）
                self._set_keymap_busy(False, "无法打开键位配置：" + "；".join(errors))
                self.keymap_open_failed.emit("；".join(errors))
                return
            self._set_keymap_busy(False, "预检通过，正在打开键位配置…")
            self._show_keymap_dialog()
        elif route.endswith("/screenshot") and getattr(self, "_keymap_pending", False):
            # 截图门禁：拿到了图才进窗口（并把这张图直接给对话框，不再截第二次）
            self._keymap_pending = False
            image = (data or {}).get("image") or ""
            if not image:
                reason = str((data or {}).get("detail") or "截图返回空数据")
                self._set_keymap_busy(False, f"无法打开键位配置：{reason}")
                self.keymap_open_failed.emit(reason)
                return
            self._set_keymap_busy(False, "画面已获取，正在打开键位配置…")
            self._show_keymap_dialog(prefetched=data)

    def _request_target(self) -> None:
        """刷新后端解析结果；旧测试/演示模式的 http 可以没有 get。"""
        getter = getattr(self._http, "get", None) if self._http is not None else None
        if callable(getter):
            getter(f"/api/device/{self.config_id}/emulator-target")

    def _on_save(self) -> None:
        if self._http is None:
            return
        if str(self.load_state or "").lower() == "invalid":
            self.hint.setText("配置损坏（只读），请先重置损坏配置")
            return
        if self._reloading_tag is not None:
            self.hint.setText("正在重新载入配置，请稍候再保存")
            return
        if self._reload_failed:
            self.hint.setText("重新载入失败，请先成功重新载入后再保存")
            return
        if self._serial_required() and not normalize_serial_value(self.serial.currentText()):
            self.hint.setText("当前为其他/手动模式：必须填写串口")
            return
        if self._serial_editable() and not self._validate_serial_inline():
            self.hint.setText(serial_error(self.serial.currentText()))
            return
        changes = self.changes()
        if not changes:
            self.hint.setText("没有改动")
            return
        problem = self.validate(changes)
        if problem:
            self.hint.setText(problem)
            return
        for key, value in changes:
            self._http.put(f"/api/configs/{self.config_id}/setting",
                           {"key": key, "value": value})
            self.fields[key] = value
            self._original[key] = value
        self.fields.update(dict(changes))
        self._original.update(dict(changes))
        self.hint.setText(f"已保存 {len(changes)} 项")
        self._request_target()
        self.saved.emit(self.config_id)

    # ---------------------------------------------------------------- 校验
    def changes(self) -> list:
        out = []
        type_value = self._emulator_type_value()
        original_type = int(self._original.get("模拟器类型") or 0)
        if type_value != original_type:
            out.append(("模拟器类型", type_value))

        mode = int(self.screen_mode.currentData() or 0)
        if mode != int(self._original.get("截图模式") or 0):
            out.append(("截图模式", mode))

        family = self._emulator_family()
        if family == "ld":
            value = self.ld_index.value()
            if value != int(self._original.get("雷电实例索引") or 0):
                out.append(("雷电实例索引", value))
        elif family == "mumu":
            value = self.mumu_index.value()
            if value != int(self._original.get("MuMu实例索引") or 0):
                out.append(("MuMu实例索引", value))

        # 只有其他/手动模式提交串口；LD/MuMu 的旧串口值保留为历史数据但不参与解析，
        # 页面也不显示/不提交它，避免旧值看起来仍会影响实际串口。
        if self._serial_editable():
            serial_text = normalize_serial_value(self.serial.currentText())
            original_serial = normalize_serial_value(self._original.get("串口") or "")
            if serial_text != original_serial:
                out.append(("串口", serial_text))

        finish_action = str(self.finish_action.currentData() or "none")
        if finish_action != str(self._original.get("结束后执行") or "none"):
            out.append(("结束后执行", finish_action))
        # 掩码 + 用户没点「显示」也没输入 → 视为不修改（否则空串会抹掉已配置的密码）
        if not (self._password_masked and not self._password_revealed
                and not self.password.text().strip()):
            if self.password.text().strip() != str(self._original.get("二级密码") or ""):
                out.append(("二级密码", self.password.text().strip()))
        return out

    @staticmethod
    def validate(changes: list) -> str:
        for key, value in changes:
            if key == "串口":
                error = serial_error(str(value))
                if error:
                    return error
            if key == "二级密码" and value and len(str(value)) != 6:
                return "二级密码必须是六位数字（留空表示没有）"
        return ""


__all__ = ["ConfigSettingsPage", "SCREEN_MODES", "SERIAL_RE", "MODE_LD", "MODE_MUMU"]
