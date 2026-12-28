# -*- coding: utf-8 -*-
"""全局任务提醒横幅（非阻塞、可逐条关闭）。

用于需要用户注意但不弹窗打断的任务告警，例如每周胜场连续多场 OCR 胜场数
没有增长。数据来自 WS ``task.notice`` / legacy ``task_notice``。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from ui.resources.theme import COLORS, px


class TaskNoticeBanner(QFrame):
    """主窗口顶部的非阻塞提醒条：可同时显示多个配置的告警。"""

    dismiss_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TaskNoticeBanner")
        self._notices: list[dict] = []
        self._rows: list[tuple[QWidget, QLabel, QPushButton, str]] = []
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(px(14), px(8), px(10), px(8))
        self._layout.setSpacing(px(4))
        self.refresh_theme()
        self.hide()

    def notices(self) -> list[dict]:
        return [dict(n) for n in self._notices]

    def set_notices(self, notices: list[dict] | None) -> None:
        self._notices = [dict(n) for n in (notices or []) if isinstance(n, dict)]
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._rows = []
        if not self._notices:
            self.hide()
            return
        for notice in self._notices:
            level = str(notice.get("level") or "warning").lower()
            icon = "⛔" if level == "error" else "⚠"
            prefix = "已停止" if str(notice.get("action") or "") == "stopped" else "提醒"
            task = str(notice.get("task_name") or "")
            config_id = str(notice.get("config_id") or "")
            message = str(notice.get("message") or "任务需要处理")
            text = f"{icon} {prefix}｜{config_id} · {task}：{message}"
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(px(8))
            label = QLabel(text)
            label.setObjectName("TaskNoticeText")
            label.setWordWrap(True)
            label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse)
            label.setToolTip(text)
            row_layout.addWidget(label, 1)
            close = QPushButton("关闭")
            close.setFlat(True)
            close.setCursor(Qt.CursorShape.PointingHandCursor)
            close.setObjectName("TaskNoticeClose")
            close.clicked.connect(
                lambda _=False, key=str(notice.get("id") or ""):
                self.dismiss_requested.emit(key))
            row_layout.addWidget(close, 0, Qt.AlignmentFlag.AlignTop)
            self._layout.addWidget(row)
            self._rows.append((row, label, close, level))
        self.refresh_theme()
        self.show()

    def refresh_theme(self) -> None:
        """主题切换重建 QSS；error 条目使用危险色，其余使用警告色。"""
        if not hasattr(self, "_layout"):
            return
        is_error = any(self._level(n) == "error" for n in self._notices)
        border = COLORS["danger"] if is_error else COLORS["warning"]
        bg = COLORS["danger_bg"] if is_error else COLORS["warning_bg"]
        self.setStyleSheet(
            f"QFrame#TaskNoticeBanner {{ background: {bg}; "
            f"border: 1px solid {border}; border-radius: {px(6)}px; }}")
        for _row, label, close, level in getattr(self, "_rows", []):
            color = COLORS["danger"] if level == "error" else COLORS["text"]
            label.setStyleSheet(
                f"QLabel#TaskNoticeText {{ color: {color}; background: transparent; }}")
            close.setStyleSheet(
                f"QPushButton#TaskNoticeClose {{ color: {COLORS['danger']}; "
                "background: transparent; border: none; "
                f"padding: 0 {px(4)}px; }}"
                "QPushButton#TaskNoticeClose:hover { text-decoration: underline; }")
        self.update()

    @staticmethod
    def _level(notice: dict) -> str:
        return str(notice.get("level") or "warning").lower()


__all__ = ["TaskNoticeBanner"]
