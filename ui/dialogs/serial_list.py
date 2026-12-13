# -*- coding: utf-8 -*-
"""串口列表弹窗：选串口 + 重启 ADB（替代原来配置页里的"获取设备列表"按钮）。

数据源：
* ``GET /api/device/{id}/serial-list`` → ``{serials: [...]}``
* ``POST /api/device/{id}/adb-restart`` → ``{serials: [...]}``（重启后直接刷新列表）
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout,
    QWidget,
)

from ui.resources.theme import px
from ui.serial_format import normalize_serial, serial_error
from ui.widgets.common import text_button
from ui.widgets.controls import DenseDialog


class SerialListDialog(DenseDialog):
    """选择 adb 串口；「重启 ADB」也在这里（用户要求从配置页移进来）。"""

    chosen = Signal(str)

    def __init__(self, config_id: str, serials: list[str], http=None,
                 current: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("串口列表")
        self.resize(px(420), px(380))
        self.config_id = config_id
        self._http = http
        self._loading = False
        self._current = normalize_serial(current)

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(14), px(16), px(14))
        root.setSpacing(px(10))

        title = QLabel("选择串口")
        title.setProperty("role", "title")
        root.addWidget(title)
        hint = QLabel("当前连接的 adb 设备；列表里没有时可在下方手动输入，"
                      "或点「重启 ADB」")
        hint.setProperty("role", "tertiary")
        hint.setWordWrap(True)
        root.addWidget(hint)

        self.manual = QLineEdit()
        self.manual.setPlaceholderText(
            "手动输入：emulator-5560 或 127.0.0.1:16384")
        self.manual.textChanged.connect(self._on_manual_changed)
        self.manual.returnPressed.connect(self._confirm)
        root.addWidget(self.manual)
        self.manual_error = QLabel("")
        self.manual_error.setProperty("role", "error_text")
        self.manual_error.setWordWrap(True)
        self.manual_error.setVisible(False)
        root.addWidget(self.manual_error)

        self.list = QListWidget()
        self.list.itemClicked.connect(lambda _item: self._clear_manual())
        self.list.itemDoubleClicked.connect(lambda _i: self._confirm())
        root.addWidget(self.list, 1)

        self.status = QLabel("")
        self.status.setProperty("role", "tertiary")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        footer = QHBoxLayout()
        self.restart_btn = text_button("重启 ADB")
        self.restart_btn.clicked.connect(self.restart_adb)
        footer.addWidget(self.restart_btn)
        footer.addStretch(1)
        cancel = text_button("取消")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        self.ok_btn = text_button("确定", "CheckCircleOutlined", "primary")
        self.ok_btn.clicked.connect(self._confirm)
        footer.addWidget(self.ok_btn)
        root.addLayout(footer)

        self.set_serials(serials, current)
        if self._http is not None:
            self._http.json_ready.connect(self._on_json)
            self._http.failed.connect(self._on_http_failed)
        self._refresh_ok_state()

    # ---------------------------------------------------------------- 数据
    def set_loading(self, message: str = "正在获取串口列表…") -> None:
        """请求进行中：列表显示获取中，而不是先显示 1 个再跳成 4 个。"""
        self._loading = True
        self.list.clear()
        item = QListWidgetItem(message)
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        self.list.addItem(item)
        self.ok_btn.setEnabled(False)
        self.status.setText(message)

    def _on_http_failed(self, path: str, err: str) -> None:
        route = path.split("?")[0]
        if not route.endswith("/serial-list"):
            return
        self._loading = False
        self.list.clear()
        item = QListWidgetItem("串口列表获取失败")
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        self.list.addItem(item)
        self.status.setText(f"获取串口列表失败：{err}；可在上方手动输入串口")
        self._refresh_ok_state()

    def set_serials(self, serials: list[str], current: str = "") -> None:
        self._loading = False
        self.list.clear()
        for serial in serials or []:
            item = QListWidgetItem(str(serial))
            self.list.addItem(item)
            if str(serial) == current:
                self.list.setCurrentItem(item)
        if self.list.count() and self.list.currentRow() < 0:
            self.list.setCurrentRow(0)
        self._refresh_ok_state()
        if not self.list.count() and not normalize_serial(self.manual.text()):
            self.status.setText("没有找到设备：请先启动模拟器、重启 ADB，或在下方手动输入串口")

    def _on_manual_changed(self, text: str) -> None:
        fixed = normalize_serial(text)
        if fixed != text:
            self.manual.blockSignals(True)
            try:
                pos = self.manual.cursorPosition()
                self.manual.setText(fixed)
                self.manual.setCursorPosition(
                    max(0, pos + len(fixed) - len(text)))
            finally:
                self.manual.blockSignals(False)
        error = serial_error(fixed)
        self.manual_error.setText(error)
        self.manual_error.setVisible(bool(error))
        self._refresh_ok_state()

    def _clear_manual(self) -> None:
        if self.manual.text():
            self.manual.clear()

    def _refresh_ok_state(self) -> None:
        manual = normalize_serial(self.manual.text())
        self.ok_btn.setEnabled(bool(manual or self.list.count()))
        if manual:
            error = serial_error(manual)
            if error:
                self.status.setText("手动输入的串口格式不正确，请修正后再确定")
            else:
                self.status.setText("将使用手动输入的串口：" + manual)

    def selected(self) -> str:
        manual = normalize_serial(self.manual.text())
        if manual:
            return manual
        if self._loading:
            return ""
        item = self.list.currentItem()
        return item.text() if item is not None else ""

    def restart_adb(self) -> None:
        if self._http is None:
            self.status.setText("未连接后端，无法重启 ADB")
            return
        self.status.setText("正在重启 ADB…")
        self.restart_btn.setEnabled(False)
        self.set_loading("正在重启 ADB 并刷新串口列表…")
        self._http.post(f"/api/device/{self.config_id}/adb-restart", timeout=60.0)

    def _on_json(self, path: str, data) -> None:
        route = path.split("?")[0]
        if route.endswith("/serial-list"):
            serials = [str(x) for x in (data or {}).get("serials") or []]
            current = self.selected() or self._current
            self._current = ""
            self.set_serials(serials, current)
            self.status.setText(f"发现 {len(serials)} 个串口")
            return
        if not route.endswith("/adb-restart"):
            return
        self.restart_btn.setEnabled(True)
        serials = [str(x) for x in (data or {}).get("serials") or []]
        self.set_serials(serials, self.selected())
        self.status.setText(f"ADB 已重启，发现 {len(serials)} 个设备")

    def _confirm(self) -> None:
        manual = normalize_serial(self.manual.text())
        if manual:
            error = serial_error(manual)
            if error:
                self.manual_error.setText(error)
                self.manual_error.setVisible(True)
                self.status.setText("串口格式不正确，请修正后再确定")
                return
        value = self.selected()
        if not value:
            self.status.setText("请选择列表中的设备，或手动输入串口")
            return
        self.chosen.emit(value)
        self.accept()


__all__ = ["SerialListDialog", "Qt"]
