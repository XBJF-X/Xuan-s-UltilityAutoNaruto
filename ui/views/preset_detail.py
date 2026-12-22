# -*- coding: utf-8 -*-
"""任务预设二级页（独立 UI 类，避免把预设分支堆进账号配置 DetailPage）。

布局与账号详情页保持一致（左任务树 / 中预览+队列 / 右日志），但：
- 左侧任务树显示全部任务、**无启用开关**，只作为拖入队列的来源 + 点击打开任务参数；
- 中间下方是「任务预设队列」（``PresetQueueList``）：允许重复任务、右侧三道横手柄
  拖拽排序（仅手柄可拖）、从任务树拖入、右键/Delete 移除、无「下次执行时间」、
  无单任务「执行」；运行中只允许编辑未执行段；
- 队列头部显示执行进度/任务数；详情页顶部共用失败条幅；任务树/队列显示失败标签；
- 配置设置页与账号模式相同（已无预设顺序面板）。
"""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPixmap
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QSizePolicy,
    QStackedWidget, QToolTip, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from ui.resources import icons
from ui.resources.theme import COLORS, px
from ui.widgets.alerts import TaskAlertBanner, alert_map
from ui.widgets.cards import STATE_BADGE, CardData, badge_for
from ui.widgets.common import compact_button, icon_button, set_prop
from ui.widgets.log_view import LogRow, LogView
from ui.widgets.preset_queue import PresetQueueList, PresetTaskTree
from ui.widgets.task_list import TaskRow
from ui.widgets.video_panel import VideoPanel


class PresetDetailPage(QWidget):
    """任务预设详情页：任务树（拖入源）+ 预设队列 + 预览 + 日志 + 失败条幅。"""

    back = Signal()
    start_requested = Signal(str)
    pause_requested = Signal(str)
    screenshot_requested = Signal(str)
    settings_requested = Signal(str)
    feedback_requested = Signal(str)
    task_config_requested = Signal(str)
    config_requested = Signal(str)
    field_changed = Signal(str, object)
    config_changed = Signal(str)
    task_params_saved = Signal(str, str, list)
    keymap_failed = Signal(str)
    alert_dismissed = Signal(str, str)
    reset_config_requested = Signal(str)
    #: 预设队列编辑结果：(config_id, 完整队列名列表)
    preset_queue_changed = Signal(str, list)

    GROUP_ORDER = ["每日", "每周", "每月", "周期", "活动", "任务"]

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.card: CardData | None = None
        self._all_tasks: list[TaskRow] = []
        self._alerts: list[dict] = []
        self._saved_queue: list[str] = []
        self._runtime_entries: list[dict] = []
        self._runtime_progress: dict = {}
        self._running = False
        self._last_task_name = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(px(14), px(10), px(14), px(12))
        root.setSpacing(px(8))

        # ---------------- 头部（与账号详情页一致）----------------
        head = QHBoxLayout()
        head.setSpacing(px(10))
        self.back_btn = QPushButton()
        self.back_btn.setProperty("variant", "square")
        self.back_btn.setFixedSize(px(30), px(30))
        self.back_btn.setIcon(icons.icon("ArrowBackBold", COLORS["text"], px(20)))
        self.back_btn.setIconSize(QSize(px(20), px(20)))
        self.back_btn.setToolTip("返回首页")
        self.back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_btn.clicked.connect(self.back)
        head.addWidget(self.back_btn)

        self.title = QLabel("—")
        self.title.setProperty("role", "title")
        head.addWidget(self.title)

        self.status = QLabel("未启动")
        self.status.setProperty("tag", "idle")
        self.status.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        head.addWidget(self.status)

        self.btn_toggle = QPushButton()
        self.btn_toggle.setProperty("variant", "square")
        self.btn_toggle.setFixedSize(px(32), px(32))
        self.btn_toggle.setIconSize(QSize(px(20), px(20)))
        self.btn_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_toggle.clicked.connect(self._on_toggle)
        head.addWidget(self.btn_toggle)
        head.addStretch(1)

        self.btn_shot = icon_button("CameraOutlined", "截一张图（保存到日志目录）")
        self.btn_shot.clicked.connect(self._on_screenshot)
        head.addWidget(self.btn_shot)

        self.btn_log = icon_button("FolderOpenOutlined", "打开该配置的日志目录")
        self.btn_log.clicked.connect(self._on_feedback)
        head.addWidget(self.btn_log)

        self.btn_config = icon_button("TuneOutlined", "配置设置（串口/密码/分辨率…）")
        self.btn_config.clicked.connect(self._on_config_button)
        head.addWidget(self.btn_config)
        root.addLayout(head)

        self.alert_banner = TaskAlertBanner(self)
        self.alert_banner.dismiss_requested.connect(self._on_alert_dismiss)
        root.addWidget(self.alert_banner)
        self.invalid_banner = QFrame()
        self.invalid_banner.setObjectName("InvalidConfigBanner")
        invalid_layout = QHBoxLayout(self.invalid_banner)
        invalid_layout.setContentsMargins(px(10), px(6), px(8), px(6))
        invalid_layout.setSpacing(px(8))
        self.invalid_label = QLabel("")
        self.invalid_label.setWordWrap(True)
        self.invalid_label.setProperty("role", "error_text")
        invalid_layout.addWidget(self.invalid_label, 1)
        self.reset_invalid_btn = compact_button("重置损坏配置", accent=False)
        self.reset_invalid_btn.clicked.connect(self._emit_reset_config)
        invalid_layout.addWidget(self.reset_invalid_btn)
        self.invalid_banner.setVisible(False)
        self._config_invalid = False
        root.addWidget(self.invalid_banner)

        self.log_hint = QLabel("")
        self.log_hint.setVisible(False)

        # ---------------- 三栏 ----------------
        columns = QWidget()
        columns_layout = QHBoxLayout(columns)
        columns_layout.setContentsMargins(0, 0, 0, 0)
        columns_layout.setSpacing(px(8))

        # 左：任务树（全任务、无开关、可拖入队列）
        left = QFrame()
        left.setObjectName("Panel")
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(px(10), px(8), px(10), px(10))
        left_layout.setSpacing(px(6))
        left_head = QHBoxLayout()
        left_title = QLabel("任务分类")
        left_title.setProperty("role", "panel_title")
        left_head.addWidget(left_title)
        left_head.addStretch(1)
        left_hint = QLabel("拖入队列")
        left_hint.setProperty("role", "tertiary")
        left_hint.setToolTip("把任务拖到中间的任务预设队列；可重复拖入同一任务")
        left_head.addWidget(left_hint)
        left_layout.addLayout(left_head)

        self.tree = PresetTaskTree()
        self.tree.itemClicked.connect(self._on_tree_click)
        left_layout.addWidget(self.tree, 1)
        left.setFixedWidth(px(214))
        columns_layout.addWidget(left)

        # 中：实时画面 + 预设队列
        center_width = px(326)
        center = QFrame()
        center.setObjectName("Panel")
        center_layout = QVBoxLayout(center)
        center_layout.setContentsMargins(px(10), px(8), px(10), px(10))
        center_layout.setSpacing(px(6))

        self.preview = VideoPanel("未启动")
        center_layout.addWidget(self.preview, 0, Qt.AlignmentFlag.AlignHCenter)

        center_head = QHBoxLayout()
        center_head.setSpacing(px(6))
        center_title = QLabel("任务预设队列")
        center_title.setProperty("role", "panel_title")
        center_head.addWidget(center_title)
        center_head.addStretch(1)
        self.queue_progress_label = QLabel("共 0 个任务")
        self.queue_progress_label.setProperty("role", "tertiary")
        self.queue_progress_label.setToolTip("队列顺序即执行顺序；支持重复任务")
        center_head.addWidget(self.queue_progress_label)
        center_layout.addLayout(center_head)

        self.queue_progress = QProgressBar()
        self.queue_progress.setRange(0, 100)
        self.queue_progress.setValue(0)
        self.queue_progress.setTextVisible(False)
        self.queue_progress.setFixedHeight(px(4))
        self.queue_progress.setVisible(False)
        self.queue_progress.setStyleSheet(
            f"QProgressBar {{ background: {COLORS['surface_alt']}; "
            f"border: none; border-radius: {px(2)}px; }}"
            f"QProgressBar::chunk {{ background: {COLORS['primary']}; "
            f"border-radius: {px(2)}px; }}"
        )
        center_layout.addWidget(self.queue_progress)

        self.queue_list = PresetQueueList()
        self.queue_list.move_requested.connect(self._on_queue_move)
        self.queue_list.task_dropped.connect(self._on_queue_task_dropped)
        self.queue_list.remove_requested.connect(self._on_queue_remove)
        center_layout.addWidget(self.queue_list, 1)
        center.setFixedWidth(center_width)
        columns_layout.addWidget(center)
        self.preview.set_width(center_width - px(20))

        # 右：实时日志（配置页/任务参数页覆盖其上）
        right = QFrame()
        right.setObjectName("Panel")
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(px(10), px(8), px(10), px(10))
        right_layout.setSpacing(px(4))
        self.logs = LogView(title="实时日志")
        from ui.widgets.switch import LineSwitch
        self.debug_switch = LineSwitch()
        self.debug_switch.setToolTip("开启后任务会输出更多 DEBUG 日志")
        self.shot_switch = LineSwitch()
        self.shot_switch.setToolTip("关闭后不再自动存图（错误/超时/卡死仍会截图）")
        self.logs.set_extra_widgets([("调试模式", self.debug_switch),
                                     ("保存截图", self.shot_switch)])
        self.debug_switch.toggled.connect(
            lambda on: self._emit_field("调试模式", 1 if on else 0))
        self.shot_switch.toggled.connect(
            lambda on: self._emit_field("保存截图", 1 if on else 0))
        self.logs.setMinimumWidth(px(480))
        right_layout.addWidget(self.logs, 1)

        self.right_stack = QStackedWidget()
        self.right_stack.addWidget(right)
        columns_layout.addWidget(self.right_stack, 1)
        root.addWidget(columns, 1)

        self._config_page = None
        self._task_page = None
        # 兼容旧接口/测试：这些属性在本页不使用
        self._switches: dict = {}
        self._refresh_queue_view()

    # ---------------------------------------------------------------- 数据
    def is_preset(self) -> bool:
        return True

    def set_card(self, data: CardData) -> None:
        self.card = data
        self.set_config_invalid(
            bool(getattr(data, "is_invalid", False)),
            str(getattr(data, "load_error", "") or ""))
        self.title.setText(data.name)
        text, _fg, _bg = badge_for(data.state, data.current_task)
        key = "idle_run" if (data.state == "running" and not data.current_task) else data.state
        _text, tag = STATE_BADGE.get(key, STATE_BADGE["idle"])
        self.status.setText(text)
        set_prop(self.status, "tag", tag)
        running = data.state in ("running", "starting")
        self._apply_toggle(running)
        self.btn_toggle.setEnabled(data.state != "stopping")
        if data.state == "starting":
            self.btn_toggle.setToolTip("取消启动调度器")
        elif data.state == "stopping":
            self.btn_toggle.setToolTip("正在停止调度器…")
        if getattr(self, "_config_invalid", False):
            self.btn_toggle.setEnabled(False)
        # 自动滚动只在进入二级页（MainWindow.open_detail）恢复默认；
        # 快照/状态刷新调用 set_card 时不得重置用户手动关闭的开关。
        self.set_preview_state(data.state)

    def set_config_invalid(self, invalid: bool, reason: str = "") -> None:
        """H-06：INVALID 配置只读提示 + 原因，仅此时显示重置损坏配置按钮。"""
        self._config_invalid = bool(invalid)
        self.invalid_label.setText(
            f"配置损坏（只读）：{reason or '配置文件损坏'}；普通保存已禁用")
        self.invalid_banner.setVisible(self._config_invalid)
        self.reset_invalid_btn.setVisible(self._config_invalid)
        self.reset_invalid_btn.setEnabled(self._config_invalid)
        self.btn_toggle.setEnabled(
            (not self._config_invalid)
            and getattr(self.card, "state", "") != "stopping")

    def _emit_reset_config(self) -> None:
        if self._config_invalid and self.card is not None:
            self.reset_config_requested.emit(self.card.id)

    def set_preview(self, pixmap: QPixmap) -> None:
        self.preview.set_frame(pixmap)

    def release_preview(self) -> None:
        self.preview.clear_frame()

    def set_preview_state(self, state: str) -> None:
        text, _tag = STATE_BADGE.get(state, STATE_BADGE["idle"])
        self.preview.set_placeholder(text if state != "running" else "等待画面…")
        if state not in ("running", "starting"):
            self.preview.clear_frame()

    def _apply_toggle(self, running: bool) -> None:
        self._toggle_running = bool(running)
        if running:
            self.btn_toggle.setIcon(icons.icon("PauseOutlined", COLORS["danger"], px(20)))
            self.btn_toggle.setToolTip("暂停预设执行")
        else:
            self.btn_toggle.setIcon(icons.icon("PlayArrowOutlined", COLORS["success"], px(20)))
            self.btn_toggle.setToolTip("执行一次（按任务预设队列顺序）")

    def refresh_theme(self) -> None:
        """H-09：主题切换后刷新图标/任务树颜色与进度条 QSS。"""
        self.back_btn.setIcon(
            icons.icon("ArrowBackBold", COLORS["text"], px(20)))
        if hasattr(self, "_toggle_running"):
            self._apply_toggle(self._toggle_running)
        self.queue_progress.setStyleSheet(
            f"QProgressBar {{ background: {COLORS['surface_alt']}; "
            f"border: none; border-radius: {px(2)}px; }}"
            f"QProgressBar::chunk {{ background: {COLORS['primary']}; "
            f"border-radius: {px(2)}px; }}")
        self._rebuild_tree()

    def is_running(self) -> bool:
        return self.card is not None and self.card.state in ("running", "starting")

    def set_connection(self, ok: bool) -> None:
        self.log_hint.setText("实时" if ok else "离线（历史）")

    # ---------------------------------------------------------------- 任务树（全任务/无开关）
    def load_tasks(self, rows: list[TaskRow]) -> None:
        self._all_tasks = list(rows)
        self._last_task_name = ""
        self._rebuild_tree()

    def update_tasks(self, rows: list[TaskRow]) -> None:
        def _sig(items: list[TaskRow]):
            return tuple(sorted((r.name, r.group, bool(r.failed), r.failure_label)
                                for r in items))
        old = _sig(self._all_tasks)
        self._all_tasks = list(rows)
        if _sig(self._all_tasks) != old:
            self._rebuild_tree()

    def _rebuild_tree(self) -> None:
        old_scroll = self.tree.verticalScrollBar().value()
        old_expanded = {}
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            old_expanded[item.data(0, Qt.ItemDataRole.UserRole)] = item.isExpanded()
        self.tree.clear()
        group_font = QFont(self.font())
        group_font.setPixelSize(px(15))
        group_font.setBold(True)
        child_font = QFont(self.font())
        child_font.setPixelSize(px(14))
        groups: dict[str, list[TaskRow]] = {}
        for row in self._all_tasks:
            groups.setdefault(row.group, []).append(row)
        ordered = sorted(
            groups.items(),
            key=lambda kv: (self.GROUP_ORDER.index(kv[0])
                            if kv[0] in self.GROUP_ORDER else len(self.GROUP_ORDER)))
        for group, rows in ordered:
            item = QTreeWidgetItem([f"{group} ({len(rows)})"])
            item.setData(0, Qt.ItemDataRole.UserRole, group)
            item.setFont(0, group_font)
            item.setSizeHint(0, QSize(0, px(32)))
            for row in rows:
                label = row.failure_label or ("失败" if row.failed else "")
                text = row.name if not label else f"{row.name}  [{label}]"
                child = QTreeWidgetItem([text])
                child.setData(0, Qt.ItemDataRole.UserRole, ("task", row.name))
                child.setFont(0, child_font)
                child.setSizeHint(0, QSize(0, px(32)))
                if row.failed or label:
                    child.setForeground(0, QColor(COLORS["danger"]))
                    tip = f"{row.name}：{label or '失败'}"
                    if row.failure_reason:
                        tip += f" — {row.failure_reason}"
                    child.setToolTip(0, tip)
                else:
                    child.setToolTip(0, "点击配置参数；拖到右侧任务预设队列")
                item.addChild(child)
            self.tree.addTopLevelItem(item)
            item.setExpanded(old_expanded.get(group, True))
        self.tree.verticalScrollBar().setValue(old_scroll)

    def _on_tree_click(self, item: QTreeWidgetItem, _column: int) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(data, tuple) and data and data[0] == "task":
            self._last_task_name = str(data[1])
            self.tree.clearSelection()
            self.task_config_requested.emit(self._last_task_name)
        elif data is not None:
            self.tree.clearSelection()
            item.setExpanded(not item.isExpanded())

    def current_task_name(self) -> str | None:
        return self._last_task_name or None

    # ---------------------------------------------------------------- 失败条幅/标签
    def set_alerts(self, alerts: list[dict] | None) -> None:
        self._alerts = [dict(a) for a in (alerts or []) if isinstance(a, dict)]
        self.alert_banner.set_alerts(self._alerts)
        amap = alert_map(self._alerts)
        changed = False
        for row in self._all_tasks:
            alert = amap.get(row.name)
            if not alert:
                continue
            label = str(alert.get("label") or "失败")
            reason = str(alert.get("reason") or "")
            if (not row.failed or row.failure_label != label
                    or row.failure_reason != reason):
                row.failed = True
                row.failure_label = label
                row.failure_reason = reason
                changed = True
        if changed:
            self._rebuild_tree()
        self._refresh_queue_view()

    def _on_alert_dismiss(self, key: str) -> None:
        if self.card is not None:
            self.alert_dismissed.emit(self.card.id, str(key))

    # ---------------------------------------------------------------- 预设队列
    def set_preset_queue(self, queue: list[str] | None) -> None:
        """更新保存的任务预设队列（空闲时显示；运行中只更新缓存，不改运行时计划）。"""
        self._saved_queue = [str(n) for n in (queue or []) if isinstance(n, str)]
        if not (self._running and self._runtime_entries):
            self._refresh_queue_view()
        else:
            self._refresh_progress()

    def set_preset_runtime(self, entries: list[dict] | None,
                           progress: dict | None,
                           running: bool) -> None:
        """更新运行时计划/进度；停止后传 (None, None, False) 回到保存队列视图。"""
        self._running = bool(running)
        self._runtime_entries = [
            {"index": int(e.get("index", i)), "name": str(e.get("name") or ""),
             "status": str(e.get("status") or "waiting"),
             "error": str(e.get("error") or ""),
             "label": str(e.get("label") or "")}
            for i, e in enumerate(entries or []) if isinstance(e, dict)
        ] if entries is not None else []
        self._runtime_progress = dict(progress or {}) if isinstance(progress, dict) else {}
        self._refresh_queue_view()

    def _failed_overlay(self) -> dict[str, dict]:
        return alert_map(self._alerts) if not self._running else {}

    def _editable_entries(self) -> list[dict]:
        """用于编辑的条目基础列表（不含空闲时的失败覆盖状态）。"""
        if self._running and self._runtime_entries:
            return [dict(e) for e in self._runtime_entries]
        return [{"index": i, "name": name, "status": "waiting",
                 "error": "", "label": ""}
                for i, name in enumerate(self._saved_queue)]

    @staticmethod
    def _editable_from(entries: list[dict]) -> int:
        """运行中：已处理/当前条目固定，只有 waiting 后缀可编辑。"""
        count = 0
        for entry in entries:
            if str(entry.get("status") or "waiting") == "waiting":
                break
            count += 1
        return count

    def _refresh_progress(self) -> None:
        if self._running and self._runtime_entries:
            entries = self._runtime_entries
            total = len(entries)
            done = sum(1 for e in entries if e.get("status") == "done")
            failed = sum(1 for e in entries if e.get("status") == "failed")
            skipped = sum(1 for e in entries if e.get("status") == "skipped")
            processed = done + failed + skipped
            self.queue_progress_label.setText(
                f"执行进度 {processed}/{total} · 共 {total} 个任务"
                + (f" · 失败 {failed}" if failed else ""))
            self.queue_progress.setVisible(True)
            self.queue_progress.setRange(0, max(1, total))
            self.queue_progress.setValue(min(processed, total))
        elif self._running:
            total = len(self._saved_queue)
            processed = 0
            self.queue_progress_label.setText(
                f"执行进度 {processed}/{total} · 共 {total} 个任务")
            self.queue_progress.setVisible(total > 0)
            self.queue_progress.setRange(0, max(1, total))
            self.queue_progress.setValue(0)
        else:
            total = len(self._saved_queue)
            self.queue_progress_label.setText(f"共 {total} 个任务")
            self.queue_progress.setVisible(False)

    def _refresh_queue_view(self) -> None:
        self._refresh_progress()
        entries = self._editable_entries()
        editable_from = self._editable_from(entries) if (
            self._running and self._runtime_entries) else 0
        overlay = self._failed_overlay()
        display: list[dict] = []
        for index, entry in enumerate(entries):
            item = dict(entry)
            item["index"] = index
            alert = overlay.get(item["name"]) if item.get("status") == "waiting" else None
            if alert is not None:
                item["status"] = "failed"
                item["label"] = str(alert.get("label") or "失败")
                item["error"] = str(alert.get("reason") or "")
            display.append(item)
        self.queue_list.set_entries(display, editable_from)

    def _apply_local_edit(self, entries: list[dict]) -> None:
        names = [str(e.get("name") or "") for e in entries]
        if self._running and self._runtime_entries:
            for index, entry in enumerate(entries):
                entry["index"] = index
            self._runtime_entries = entries
        else:
            self._saved_queue = list(names)
        self._refresh_queue_view()
        if self.card is not None:
            self.preset_queue_changed.emit(self.card.id, list(names))

    def _on_queue_move(self, from_index: int, to_index: int) -> None:
        entries = self._editable_entries()
        editable_from = self._editable_from(entries) if (
            self._running and self._runtime_entries) else 0
        if not (0 <= from_index < len(entries) and 0 <= to_index < len(entries)):
            return
        if from_index < editable_from or to_index < editable_from:
            return
        item = entries.pop(from_index)
        entries.insert(to_index, item)
        self._apply_local_edit(entries)

    def _on_queue_task_dropped(self, task_name: str, insert_index: int) -> None:
        name = str(task_name or "")
        if not name:
            return
        entries = self._editable_entries()
        editable_from = self._editable_from(entries) if (
            self._running and self._runtime_entries) else 0
        index = max(editable_from, min(int(insert_index), len(entries)))
        entries.insert(index, {"index": index, "name": name, "status": "waiting",
                               "error": "", "label": ""})
        self._apply_local_edit(entries)

    def _on_queue_remove(self, index: int) -> None:
        entries = self._editable_entries()
        editable_from = self._editable_from(entries) if (
            self._running and self._runtime_entries) else 0
        if not (0 <= index < len(entries)) or index < editable_from:
            return
        entries.pop(index)
        self._apply_local_edit(entries)

    # ---------------------------------------------------------------- 日志/右栏
    def append_log(self, level: str, message: str, ts: float = 0.0) -> None:
        self.logs.append(level, message, ts)

    def load_logs(self, rows: list[LogRow]) -> None:
        self.logs.clear()
        self.logs.append_many(rows)

    def _on_config_button(self) -> None:
        QToolTip.hideText()
        self._emit(self.config_requested)

    def show_config_page(self, data: dict, http=None) -> None:
        if self.card is None:
            return
        old = self._config_page
        if old is not None:
            self.right_stack.removeWidget(old)
            old.deleteLater()
        from ui.views.config_page import ConfigSettingsPage

        page = ConfigSettingsPage(self.card.id, data, http, self)
        page.back.connect(self.show_work_page)
        page.saved.connect(self.config_changed)
        page.reset_corrupt_requested.connect(self.reset_config_requested.emit)
        self._config_page = page
        page.hide()
        self.right_stack.addWidget(page)
        self.right_stack.setCurrentWidget(page)

    def show_task_page(self, task_name: str, schema: dict, current: dict,
                       intro: str = "") -> None:
        if self.card is None:
            return
        old = self._task_page
        if old is not None:
            self.right_stack.removeWidget(old)
            old.deleteLater()
        from ui.views.task_page import TaskParamsPage

        page = TaskParamsPage(self.card.id, task_name, schema, current, intro, self)
        page.back.connect(self.show_work_page)
        page.saved.connect(self.task_params_saved)
        self._task_page = page
        self.right_stack.addWidget(page)
        self.right_stack.setCurrentWidget(page)

    def show_work_page(self) -> None:
        self.right_stack.setCurrentIndex(0)

    def set_toggles(self, debug: bool, shot: bool) -> None:
        for switch, value in ((self.debug_switch, debug), (self.shot_switch, shot)):
            switch.blockSignals(True)
            try:
                switch.setChecked(bool(value))
            finally:
                switch.blockSignals(False)

    def _emit_field(self, key: str, value) -> None:
        if self.card is not None:
            self.field_changed.emit(key, value)

    def _emit(self, signal) -> None:
        if self.card is not None:
            signal.emit(self.card.id)

    def _on_toggle(self) -> None:
        if self.is_running():
            self._emit(self.pause_requested)
        else:
            self._emit(self.start_requested)

    def _on_screenshot(self) -> None:
        self._emit(self.screenshot_requested)

    def _on_feedback(self) -> None:
        self._emit(self.feedback_requested)


__all__ = ["PresetDetailPage"]
