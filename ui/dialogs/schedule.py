# -*- coding: utf-8 -*-
"""预约启动对话框（Todo B1，统一待办 T2；Windows 任务计划版）。

用户选一个时间，到点由后端自动跑「一键启动」链（开模拟器 → 等 adb → 开火影），
可选顺带启动调度器。原则不变：**模拟器只能由本程序拉起**，后端走的是与手动
点「一键启动」完全相同的 `EmulatorController` 链路。

约束（2026-12-15 起）：
* 预约写入当前配置的「预约启动」字段；每个配置独立；
* 同时登记 Windows 任务计划（只负责到点唤醒 Xuan）；软件未运行也会被拉起，
  由 Xuan 自己执行启动链并保持托盘运行；
* 任务计划状态在本窗口实时展示；注册失败直接报错，不写入预约；
* 到点触发后一次模式自动消失，每天模式顺延；可随时取消（同时删任务计划）。
"""

from __future__ import annotations

from PySide6.QtCore import QDateTime, QTime, QTimer
from PySide6.QtWidgets import (
    QDateTimeEdit, QDialog, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QStackedWidget, QTimeEdit, QVBoxLayout, QWidget,
)

from ui.api.client import HttpClient
from ui.resources.theme import px
from ui.widgets.checkbox import CheckMark
from ui.widgets.common import compact_button
from ui.widgets.controls import NoWheelComboBox, dense_form

#: 预约列表刷新间隔（后端到点触发后条目会自己消失）
REFRESH_MS = 5000

MODE_CHOICES = [
    ("只预约启动一次", "once"),
    ("每天定时启动", "daily"),
]


class ScheduleStartDialog(QDialog):
    """登记/查看/取消预约启动。"""

    def __init__(self, http: HttpClient, config_id: str, config_name: str = "",
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("预约启动")
        self.resize(px(540), px(460))
        self._http = http
        self.config_id = config_id
        self._items: list[dict] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(14), px(16), px(14))
        root.setSpacing(px(10))

        title = QLabel(f"预约启动 · {config_name or config_id}")
        title.setProperty("role", "title")
        root.addWidget(title)
        hint = QLabel("到点由 Windows 任务计划唤醒 Xuan，再自动执行「开模拟器 → 等 adb → 开火影」；"
                      "可选只启动一次，或每天同一时刻重复启动。预约写入本配置，"
                      "软件未运行也会被唤醒（需已登录 Windows；睡眠唤醒取决于电源/硬件设置）。")
        hint.setProperty("role", "tertiary")
        hint.setWordWrap(True)
        root.addWidget(hint)

        # ---- 预约类型（用户 2026-12-09 反馈 3：类型在前，时间在后） ----
        row_mode = QHBoxLayout()
        row_mode.addWidget(QLabel("预约类型"))
        self.mode_box = NoWheelComboBox()
        self.mode_box.setEditable(False)
        for label, _value in MODE_CHOICES:
            self.mode_box.addItem(label)
        self.mode_box.setMinimumWidth(px(170))
        self.mode_box.currentIndexChanged.connect(self._on_mode_changed)
        row_mode.addWidget(self.mode_box)
        row_mode.addStretch(1)
        root.addLayout(row_mode)

        # ---- 时间：一次=月日时分，每天=HH:mm ----
        row_time = QHBoxLayout()
        row_time.addWidget(QLabel("启动时间"))
        self.time_stack = QStackedWidget()
        self.time_edit = QTimeEdit()
        self.time_edit.setDisplayFormat("HH:mm")
        self.time_edit.setWrapping(True)
        self.time_edit.setMinimumWidth(px(110))
        # 默认 5 分钟后：比"整点"更接近用户随手预约的真实意图
        self.time_edit.setTime(QTime.currentTime().addSecs(300))

        self.datetime_edit = QDateTimeEdit()
        self.datetime_edit.setCalendarPopup(True)
        self.datetime_edit.setDisplayFormat("MM-dd HH:mm")
        self.datetime_edit.setMinimumWidth(px(170))
        default_at = QDateTime.currentDateTime().addSecs(300)
        default_at = default_at.addSecs(-default_at.time().second())
        self.datetime_edit.setDateTime(default_at)
        self.datetime_edit.setMinimumDateTime(
            QDateTime.currentDateTime().addSecs(60))
        self.time_stack.addWidget(self.datetime_edit)
        self.time_stack.addWidget(self.time_edit)
        row_time.addWidget(self.time_stack)
        row_time.addStretch(1)
        root.addLayout(row_time)
        self._on_mode_changed()

        self.start_scheduler = CheckMark("启动火影后同时启动调度器")
        self.start_scheduler.setChecked(False)
        root.addWidget(self.start_scheduler)

        row_btn = QHBoxLayout()
        row_btn.addStretch(1)
        self.submit_btn = compact_button("预约启动", "RefreshOutlined", accent=True)
        self.submit_btn.clicked.connect(self._on_submit)
        row_btn.addWidget(self.submit_btn)
        root.addLayout(row_btn)

        self.status = QLabel("")
        self.status.setProperty("role", "tertiary")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        # ---- 已有预约 ----
        label = QLabel("已登记的预约")
        label.setProperty("role", "section")
        root.addWidget(label)
        self.list_widget = QListWidget()
        self.list_widget.setWordWrap(True)
        self.list_widget.setSpacing(px(2))
        root.addWidget(self.list_widget, 1)
        row_cancel = QHBoxLayout()
        self.cancel_btn = compact_button("取消选中的预约")
        self.cancel_btn.clicked.connect(self._on_cancel)
        row_cancel.addWidget(self.cancel_btn)
        row_cancel.addStretch(1)
        close = compact_button("关闭")
        close.clicked.connect(self.accept)
        row_cancel.addWidget(close)
        root.addLayout(row_cancel)
        dense_form(self)

        if self._http is not None:
            self._http.json_ready.connect(self._on_json)
            self._http.failed.connect(self._on_failed)
            self._timer = QTimer(self)
            self._timer.setInterval(REFRESH_MS)
            self._timer.timeout.connect(self.refresh)
            self._timer.start()
            self.refresh()
        else:
            self.status.setText("未连接后端：只能查看界面（预约需要后端）")

    # ---------------------------------------------------------------- 请求
    def _current_mode(self) -> str:
        return MODE_CHOICES[self.mode_box.currentIndex()][1]

    def _on_mode_changed(self, *_args) -> None:
        if not hasattr(self, "time_stack"):
            return
        once = self._current_mode() == "once"
        self.time_stack.setCurrentWidget(
            self.datetime_edit if once else self.time_edit)
        self.datetime_edit.setMinimumDateTime(
            QDateTime.currentDateTime().addSecs(60))

    def payload(self) -> dict:
        mode = self._current_mode()
        if mode == "once":
            return {
                "at": self.datetime_edit.dateTime().toString("yyyy-MM-ddTHH:mm"),
                "mode": mode,
                "start_scheduler": bool(self.start_scheduler.isChecked()),
            }
        return {
            "time": self.time_edit.time().toString("HH:mm"),
            "mode": mode,
            "start_scheduler": bool(self.start_scheduler.isChecked()),
        }

    def showEvent(self, event) -> None:  # noqa: N802
        """显示后统一 dense：QSS 首次 polish 会按 min-height 重置控件高度。"""
        super().showEvent(event)
        dense_form(self)

    def refresh(self) -> None:
        if self._http is not None:
            self._http.get("/api/device/schedule-start", timeout=10.0)

    def _on_submit(self) -> None:
        if self._http is None:
            return
        if self._current_mode() == "once":
            if self.datetime_edit.dateTime() <= QDateTime.currentDateTime():
                self.status.setText("预约时间必须晚于当前时间")
                return
        data = self.payload()
        self.submit_btn.setEnabled(False)
        self.status.setText("正在登记预约并注册 Windows 任务计划…")
        # 注册任务计划需要调用 schtasks，留足 30 秒；失败直接由后端报错返回
        self._http.post(f"/api/device/{self.config_id}/schedule-start", data, timeout=30.0)

    def _on_cancel(self) -> None:
        if self._http is None:
            return
        current = self.list_widget.currentItem()
        if current is None:
            self.status.setText("先在列表里选中一条预约")
            return
        entry_id = current.data(0x0100)
        if not entry_id:
            return
        self._http.delete(f"/api/device/schedule-start/{entry_id}", timeout=10.0)

    # ---------------------------------------------------------------- 响应
    def _on_json(self, path: str, data) -> None:
        route = path.split("?")[0]
        result = data if isinstance(data, dict) else {}
        if route == "/api/device/schedule-start" and "items" in result:
            self._apply_items(result.get("items") or [])
            return
        if route.endswith("/schedule-start") and "entry" in result:
            entry = result.get("entry") or {}
            task = entry.get("task") if isinstance(entry.get("task"), dict) else {}
            self.submit_btn.setEnabled(True)
            if task.get("registered") is True:
                task_text = "Windows 任务计划已登记"
            elif task.get("registered") is None:
                task_text = "任务计划状态待确认"
            else:
                task_text = "任务计划待确认"
            self.status.setText(
                f"已预约：{entry.get('at', '')}（{task_text}）")
            self.refresh()
            return
        if "/schedule-start/" in route:
            self.status.setText("已取消预约" if result.get("ok") else "取消失败（可能已被触发）")
            self.refresh()

    _TASK_STATE_LABELS = {
        "Ready": "就绪",
        "Running": "运行中",
        "Disabled": "已禁用",
        "Queued": "排队中",
        "Unknown": "未知",
    }

    @classmethod
    def _task_state_label(cls, state: str) -> str:
        state = str(state or "").strip()
        return cls._TASK_STATE_LABELS.get(state, state or "未知")

    @classmethod
    def _task_status_text(cls, entry: dict) -> str:
        task = entry.get("task")
        if not isinstance(task, dict):
            return "任务计划：状态未知"
        if task.get("registered") is True:
            state = str(task.get("state") or "Ready")
            text = f"任务计划：已登记（{cls._task_state_label(state)}）"
            if state == "Disabled":
                text += " · 已禁用"
            result = task.get("last_task_result")
            # 267011 = 任务计划“尚未运行过”，不算上次结果
            if (task.get("last_run") and result not in (None, 0, "")
                    and result != 267011):
                text += f" · 上次结果 {result}"
            return text
        if task.get("registered") is False:
            return "任务计划：未登记（异常）"
        err = str(task.get("error") or "查询失败")
        if len(err) > 36:
            err = err[:36] + "…"
        return f"任务计划：状态异常（{err}）"

    @classmethod
    def _task_tooltip(cls, entry: dict) -> str:
        task = entry.get("task")
        task = task if isinstance(task, dict) else {}
        name = task.get("name") or entry.get("task_name") or "—"
        lines = [f"任务计划：{name}"]
        if task.get("registered") is True:
            state = str(task.get("state") or "Ready")
            lines.append(f"状态：{cls._task_state_label(state)}（{state}）")
            if task.get("next_run"):
                lines.append(f"下次运行：{task['next_run']}")
            if task.get("last_run"):
                lines.append(f"上次运行：{task['last_run']}")
            result = task.get("last_task_result")
            try:
                result_int = int(result or 0)
            except (TypeError, ValueError):
                result_int = None
            if task.get("last_run"):
                if result_int == 0:
                    lines.append("上次结果：成功（0）")
                else:
                    lines.append(f"上次结果：错误码 {result}")
            elif result not in (None, 0, 267011):
                lines.append(f"上次结果：错误码 {result}")
            if task.get("missed_runs"):
                lines.append(f"错过次数：{task['missed_runs']}")
            if task.get("error"):
                lines.append(f"错误：{task['error']}")
        elif task.get("registered") is False:
            lines.append("未在 Windows 任务计划中找到该任务")
            if task.get("error"):
                lines.append(f"错误：{task['error']}")
        elif task:
            lines.append("无法查询任务计划状态")
            if task.get("error"):
                lines.append(f"错误：{task['error']}")
        else:
            lines.append("尚未查询到任务计划状态")
        return "\n".join(lines)

    def _apply_items(self, items: list) -> None:
        # 每个配置独立：只展示当前配置的预约（修复旧版全局列表串配置）
        filtered: list[dict] = []
        for entry in items or []:
            if not isinstance(entry, dict):
                continue
            cid = str(entry.get("config_id") or "")
            if cid and self.config_id and cid != self.config_id:
                continue
            filtered.append(entry)
        self._items = filtered
        self.list_widget.clear()
        for entry in self._items:
            prefix = "每天 " if entry.get("mode") == "daily" else ""
            at_text = str(entry.get("at", ""))
            if len(at_text) >= 16:
                if prefix:
                    at_text = at_text[11:16]   # 每天模式只显示 HH:MM
                else:
                    at_text = at_text[5:16]    # 一次模式显示 MM-dd HH:MM（用户反馈 3）
            first = (f"{prefix}{at_text} · {entry.get('config_id', '')}"
                     f"（{self._countdown(entry)}）")
            if entry.get("start_scheduler"):
                first += " · 启动调度器"
            second = self._task_status_text(entry)
            item = QListWidgetItem(f"{first}\n{second}")
            item.setData(0x0100, entry.get("id"))
            item.setToolTip(self._task_tooltip(entry))
            self.list_widget.addItem(item)
        if not self._items and not self.status.text():
            self.status.setText("暂无预约")

    @staticmethod
    def _countdown(entry: dict) -> str:
        seconds = int(entry.get("in_seconds") or 0)
        if seconds <= 0:
            return "即将触发"
        hours, rest = divmod(seconds, 3600)
        minutes = rest // 60
        if hours:
            return f"还有 {hours} 小时 {minutes} 分"
        return f"还有 {max(1, minutes)} 分钟"

    def _on_failed(self, path: str, message: str) -> None:
        if "schedule-start" not in path:
            return
        self.submit_btn.setEnabled(True)
        if "/schedule-start/" in path:
            self.status.setText(f"取消失败：{message}")
        else:
            # 注册任务计划失败/参数错误/保存失败都直接显示后端原文，不假装预约成功
            self.status.setText(f"预约失败：{message}")


__all__ = ["ScheduleStartDialog", "MODE_CHOICES", "REFRESH_MS"]
