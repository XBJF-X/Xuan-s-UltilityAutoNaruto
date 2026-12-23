# -*- coding: utf-8 -*-
"""截图超限提醒（对应 Vue 的 ``ScreenshotLimitDialog``）。

触发：WebSocket ``screenshot.limit`` 事件（``kind == "message"``, type
``screenshot_limit``），载荷形如
``{config_id, run_count, limit, today_count, username?}``。

规则（与 Vue 版一致）：
* **只能由用户手动关闭**：没有关闭按钮、Esc 无效、点遮罩不关；
* 每个配置每次运行只弹一次；多条提醒排队，逐条展示（显示"另有 N 条待查看"）；
* 「一键关闭该配置的截图开关」= ``PUT /api/configs/{id}/setting`` ``{key:"保存截图", value:0}``
  —— 关闭后错误/超时/卡死仍会自动截图，不受该开关影响。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from ui.resources.theme import COLORS, px
from ui.widgets.common import text_button
from ui.widgets.controls import DenseDialog


class ScreenshotLimitDialog(DenseDialog):
    disable_requested = Signal(str)      # config_id

    def __init__(self, alert: dict, config_label: str = "",
                 queue_count: int = 0, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("截图数量已达上限")
        self.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        self.resize(px(560), px(380))
        self.config_id = str(alert.get("config_id") or "")
        self._disabled = False

        root = QVBoxLayout(self)
        root.setContentsMargins(px(18), px(16), px(18), px(16))
        root.setSpacing(px(10))

        title = QLabel("截图数量已达上限")
        title.setProperty("role", "title")
        root.addWidget(title)

        run_count = alert.get("run_count", 0)
        limit = alert.get("limit", 0)
        warning = QLabel(
            f"本次运行已自动保存 <b>{run_count}</b> 张截图，"
            f"已达到「每日截图上限」（<b>{limit}</b> 张）。")
        warning.setWordWrap(True)
        self._warning_label = warning
        self.refresh_theme()
        root.addWidget(warning)

        info = QLabel(
            f"配置：{config_label or self.config_id}\n"
            f"今日截图总数（含手动截图）：{alert.get('today_count', 0)} / {limit} 张")
        info.setProperty("role", "secondary")
        info.setWordWrap(True)
        root.addWidget(info)

        hint = QLabel(
            "继续运行会持续写入截图并删除更早的截图，占用不必要的磁盘读写。\n"
            "可以点下面的按钮直接关掉该配置的「保存截图」开关"
            "（关闭后错误/超时/卡死仍会自动截图，不受该开关影响）。")
        hint.setProperty("role", "tertiary")
        hint.setWordWrap(True)
        root.addWidget(hint)
        root.addStretch(1)

        footer = QHBoxLayout()
        self.queue_label = QLabel(
            f"另有 {queue_count} 条配置超限提醒待查看" if queue_count > 0 else "")
        self.queue_label.setProperty("role", "tertiary")
        footer.addWidget(self.queue_label)
        footer.addStretch(1)

        self.disable_btn = text_button("一键关闭该配置的截图开关")
        self.disable_btn.setEnabled(bool(self.config_id))
        self.disable_btn.clicked.connect(self._on_disable)
        footer.addWidget(self.disable_btn)
        self.ok_btn = text_button("我知道了", "CheckCircleOutlined", "primary")
        self.ok_btn.clicked.connect(self.accept)
        footer.addWidget(self.ok_btn)
        root.addLayout(footer)

    def refresh_theme(self) -> None:
        self._warning_label.setStyleSheet(f"color: {COLORS['warning']};")

    def _on_disable(self) -> None:
        if not self.config_id or self._disabled:
            return
        self._disabled = True
        self.disable_btn.setText("该配置截图开关已关闭")
        self.disable_btn.setEnabled(False)
        self.disable_requested.emit(self.config_id)

    def reject(self) -> None:      # noqa: D102 - 只允许"我知道了"
        return


__all__ = ["ScreenshotLimitDialog"]
