# -*- coding: utf-8 -*-
"""串口列表弹窗：选串口 + 重启 ADB（替代原来配置页里的"获取设备列表"按钮）。

数据源：
* ``GET /api/device/{id}/serial-list`` → ``{serials: [...]}``
* ``POST /api/device/{id}/adb-restart`` → ``{serials: [...]}``（重启后直接刷新列表）
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QVBoxLayout, QWidget,
)

from ui.resources.theme import px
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

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(14), px(16), px(14))
        root.setSpacing(px(10))

        title = QLabel("选择串口")
        title.setProperty("role", "title")
        root.addWidget(title)
        hint = QLabel("当前连接的 adb 设备；找不到就先启动模拟器，或点下面的「重启 ADB」")
        hint.setProperty("role", "tertiary")
        hint.setWordWrap(True)
        root.addWidget(hint)

        self.list = QListWidget()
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

    # ---------------------------------------------------------------- 数据
    def set_serials(self, serials: list[str], current: str = "") -> None:
        self.list.clear()
        for serial in serials or []:
            item = QListWidgetItem(str(serial))
            self.list.addItem(item)
            if str(serial) == current:
                self.list.setCurrentItem(item)
        if self.list.count() and self.list.currentRow() < 0:
            self.list.setCurrentRow(0)
        self.ok_btn.setEnabled(bool(self.list.count()))
        if not self.list.count():
            self.status.setText("没有找到设备：请先启动模拟器，或点「重启 ADB」再试")

    def selected(self) -> str:
        item = self.list.currentItem()
        return item.text() if item is not None else ""

    def restart_adb(self) -> None:
        if self._http is None:
            self.status.setText("未连接后端，无法重启 ADB")
            return
        self.status.setText("正在重启 ADB…")
        self.restart_btn.setEnabled(False)
        self._http.post(f"/api/device/{self.config_id}/adb-restart", timeout=60.0)

    def _on_json(self, path: str, data) -> None:
        if not path.split("?")[0].endswith("/adb-restart"):
            return
        self.restart_btn.setEnabled(True)
        serials = [str(x) for x in (data or {}).get("serials") or []]
        self.set_serials(serials, self.selected())
        self.status.setText(f"ADB 已重启，发现 {len(serials)} 个设备")

    def _confirm(self) -> None:
        value = self.selected()
        if not value:
            return
        self.chosen.emit(value)
        self.accept()


__all__ = ["SerialListDialog", "Qt"]
