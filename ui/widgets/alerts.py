# -*- coding: utf-8 -*-
"""任务失败条幅（详情页共用：账号配置 / 任务预设）。

数据源：后端 ``alerts``（``TaskFailureStore.snapshot()``，任务级 + 框架级）。
- 账号配置与预设模式都在详情页顶部显示，失败标记不因停止/旧快照回退而丢失；
- 任务预设的窗口校验失败会带 ("不在可执行窗口" + 建议改用账号配置模式) 的原因；
- 关闭按钮只移除提示（调用后端 dismiss），不改变任务关闭状态。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ui.resources.theme import COLORS, px
from ui.state.config_ui_state import is_active_failure


def alert_key(alert: dict) -> str:
    """条幅关闭键：系统条目固定 ``system``，任务条目为任务名。"""
    if str(alert.get("scope") or "") == "system":
        return "system"
    return str(alert.get("task_name") or alert.get("key") or "")


def task_alerts(alerts: list[dict] | None) -> list[dict]:
    return [a for a in (alerts or [])
            if isinstance(a, dict) and str(a.get("scope") or "") == "task"]


def alert_map(alerts: list[dict] | None) -> dict[str, dict]:
    """任务名 → 最近失败条目（同任务按任务名累计，保留后端顺序最后一个）。"""
    result: dict[str, dict] = {}
    for alert in task_alerts(alerts):
        name = str(alert.get("task_name") or "")
        if name:
            result[name] = alert
    return result


def task_failure_text(row) -> str:
    """任务树/队列失败标签文案：优先展示具体原因标签（如“不在可执行窗口”）。"""
    label = str(getattr(row, "failure_label", "") or "").strip()
    return label or "失败"


class TaskAlertBanner(QFrame):
    """详情页顶部失败条幅：列出 alerts，支持逐条关闭。"""

    dismiss_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TaskAlertBanner")
        self.refresh_theme()
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(px(10), px(6), px(8), px(6))
        self._layout.setSpacing(px(2))
        self._rows: list[tuple[QWidget, str]] = []
        self._alerts: list[dict] = []
        self.hide()

    def alerts(self) -> list[dict]:
        return list(self._alerts)

    def set_alerts(self, alerts: list[dict] | None) -> None:
        self._alerts = [dict(a) for a in (alerts or []) if isinstance(a, dict)]
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._rows = []
        if not self._alerts:
            self.hide()
            return
        for alert in self._alerts:
            scope = str(alert.get("scope") or "task")
            label = str(alert.get("label") or "执行失败")
            reason = str(alert.get("reason") or "")
            task = str(alert.get("task_name") or "")
            detail = str(alert.get("detail") or "")
            count = alert.get("count") or 1
            if scope == "system":
                text = f"框架级错误：{label}"
                if reason:
                    text += f" — {reason}"
            else:
                text = f"任务失败：{task or '未知任务'}（{label}"
                try:
                    count_int = int(count)
                except (TypeError, ValueError):
                    count_int = 1
                if count_int > 1:
                    text += f"，累计 {count_int} 次"
                text += "）"
                if reason:
                    text += f" — {reason}"
                if detail and detail not in reason:
                    text += f"（{detail}）"
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(px(6))
            lbl = QLabel(text)
            lbl.setObjectName("AlertText")
            lbl.setWordWrap(True)
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            lbl.setToolTip(text)
            row_layout.addWidget(lbl, 1)
            close = QPushButton("关闭")
            close.setFlat(True)
            close.setCursor(Qt.CursorShape.PointingHandCursor)
            close.setStyleSheet(
                self._close_style())
            key = alert_key(alert)
            close.clicked.connect(lambda _=False, k=key: self.dismiss_requested.emit(k))
            row_layout.addWidget(close, 0, Qt.AlignmentFlag.AlignTop)
            self._layout.addWidget(row)
            self._rows.append((row, key))
        self.show()

    @staticmethod
    def _close_style() -> str:
        return (
            f"QPushButton {{ color: {COLORS['danger']}; background: transparent; "
            f"border: none; padding: 0 {px(4)}; }}"
            f"QPushButton:hover {{ text-decoration: underline; }}")

    def refresh_theme(self) -> None:
        """H-09：主题切换后重建条幅/关闭按钮 QSS（不保留导入期/构造期色值）。"""
        self.setStyleSheet(
            f"QFrame#TaskAlertBanner {{ background: {COLORS['danger_bg']}; "
            f"border: 1px solid {COLORS['danger']}; border-radius: {px(6)}px; }}"
            f"QLabel#AlertText {{ color: {COLORS['danger']}; background: transparent; }}")
        style = self._close_style()
        for row, _key in getattr(self, "_rows", []):
            for button in row.findChildren(QPushButton):
                button.setStyleSheet(style)
        self.update()


__all__ = ["TaskAlertBanner", "alert_key", "alert_map", "task_alerts",
           "task_failure_text", "is_active_failure"]
