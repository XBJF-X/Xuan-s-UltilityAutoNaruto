# -*- coding: utf-8 -*-
"""二级页：配置详情（点卡片进入）。

职责划分（M4.4 用户反馈后）：

* **左栏「任务分类」= 管理面**：右上「显示禁用」筛选、每个任务右侧绿色拨杆开关、
  **点任务名直接打开该任务配置**（介绍 + 执行参数）；固定宽度、无滚动条（滚轮可用）；
* **中栏「任务队列」= 运行态**：只显示已启用任务；行内 `[优先级] 名字 + 状态`、
  副行 `下次执行: 日期`；**行内不再有「执行」按钮，执行只走右键菜单**（用户要求）；
  固定宽度、无滚动条；
* **右栏「实时日志」**= 该配置独立的日志（主程序日志在首页底部）。

头部（本页自己的功能栏，不再复用首页顶栏）：

    ←  玄不救非  [未启动]  (启动/暂停合并按钮)   📷  📁  ⚙
"""

from __future__ import annotations

import time

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QHBoxLayout, QHeaderView, QLabel, QToolTip,
    QPushButton, QSizePolicy, QStackedWidget, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from ui.resources import icons
from ui.resources.theme import COLORS, px
from ui.widgets.alerts import TaskAlertBanner, alert_map
from ui.widgets.cards import STATE_BADGE, CardData, badge_for
from ui.widgets.common import compact_button, icon_button, set_prop
from ui.widgets.log_view import LogRow, LogView
from ui.widgets.switch import LineSwitch
from ui.widgets.task_list import (TaskList, TaskModel, TaskRow, demo_tasks,
                                  sort_task_rows)
from ui.widgets.video_panel import VideoPanel


class DetailPage(QWidget):
    back = Signal()
    start_requested = Signal(str)
    pause_requested = Signal(str)
    screenshot_requested = Signal(str)
    #: ⚙ = 配置级设置（串口/密码…）；任务参数改由任务树点击打开
    settings_requested = Signal(str)
    #: 📁 = 打开该配置的日志目录
    feedback_requested = Signal(str)
    #: 任务树里点了某个任务 → 打开该任务的配置
    task_config_requested = Signal(str)
    execute_task = Signal(str, str)          # (config_id, task_name)
    toggle_task = Signal(str, str, bool)     # (config_id, task_name, enabled)
    #: ⚙ 请求打开配置设置页（app 拉数据后调 show_config_page）
    config_requested = Signal(str)
    #: 日志面板上的开关（调试模式 / 保存截图）改了值
    #: 日志面板开关变化：(字段名, 值 0/1) —— 值随信号走，避免两个开关串线
    field_changed = Signal(str, object)
    #: 配置设置页保存成功 → 外部刷新配置
    config_changed = Signal(str)
    #: 任务参数页保存：(config_id, task_name, [(参数, 值)])
    task_params_saved = Signal(str, str, list)
    #: 键位配置预检失败（原因）→ app 弹 toast
    keymap_failed = Signal(str)
    reset_config_requested = Signal(str)
    #: 失败条幅点击「关闭」：(config_id, alert_key)
    alert_dismissed = Signal(str, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.card: CardData | None = None
        self._all_tasks: list[TaskRow] = []
        self._current_group: str | None = None
        self._switches: dict[str, LineSwitch] = {}
        self._pending_switches: dict[str, bool] = {}
        self._alerts: list[dict] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(px(14), px(10), px(14), px(12))
        root.setSpacing(px(8))

        # ---------------- 头部 ----------------
        head = QHBoxLayout()
        head.setSpacing(px(10))
        # 返回：只留加粗箭头（去掉"返回"文字）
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

        # 启动/暂停合并成一个按钮：未启动=绿色播放，运行中=红色暂停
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

        # 失败条幅（账号配置 / 任务预设共用；失败原因来自后端 alerts）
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

        # 兼容旧接口（app.py 会 set_connection 更新"实时/离线"提示）
        self.log_hint = QLabel("")
        self.log_hint.setVisible(False)

        # ---------------- 三栏（固定宽度，不用 splitter：中间不留拖拽灰条）----------------
        columns = QWidget()
        columns_layout = QHBoxLayout(columns)
        columns_layout.setContentsMargins(0, 0, 0, 0)
        columns_layout.setSpacing(px(8))

        # 左：任务树（管理面，固定宽度、无滚动条）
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
        left_layout.addLayout(left_head)

        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setFrameShape(QFrame.Shape.NoFrame)
        self.tree.setIndentation(px(12))
        self.tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        # 单列拉伸：否则右侧拨杆会被列宽裁掉
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.tree.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # 不允许"选中"：根节点点一下只展开/收起，子节点点一下打开配置，
        # 也顺带去掉那一小条灰色选中背景（用户反馈）
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.tree.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.tree.itemClicked.connect(self._on_tree_click)
        left_layout.addWidget(self.tree, 1)
        left.setFixedWidth(px(202))
        columns_layout.addWidget(left)

        # 中：实时画面（上，16:9 固定宽）+ 任务队列（下）
        # 2026-12-08：任务队列去掉行内执行按钮后不再需要 292px，列宽收窄，
        # 上方预览（16:9）同步变窄，把宽度让给右侧日志。
        center_width = px(252)
        center = QFrame()
        center.setObjectName("Panel")
        center_layout = QVBoxLayout(center)
        center_layout.setContentsMargins(px(10), px(8), px(10), px(10))
        center_layout.setSpacing(px(6))

        self.preview = VideoPanel("未启动")
        center_layout.addWidget(self.preview, 0, Qt.AlignmentFlag.AlignHCenter)

        center_head = QHBoxLayout()
        center_title = QLabel("任务队列")
        center_title.setProperty("role", "panel_title")
        self.task_count = QLabel("")
        self.task_count.setProperty("role", "tertiary")
        center_head.addWidget(center_title)
        center_head.addWidget(self.task_count)
        center_head.addStretch(1)
        center_layout.addLayout(center_head)

        self.task_model = TaskModel([], self)
        self.task_list = TaskList()
        self.task_list.setModel(self.task_model)
        self.task_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.task_list.execute_requested.connect(self._on_execute)
        center_layout.addWidget(self.task_list, 1)
        center.setFixedWidth(center_width)
        columns_layout.addWidget(center)
        # 画面宽度 = 列宽 - 左右内边距（10+10），高度由 16:9 决定
        self.preview.set_width(center_width - px(20))

        # 右：实时日志（标题与过滤项同一行；右上角挂"调试模式/保存截图"开关）
        right = QFrame()
        right.setObjectName("Panel")
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(px(10), px(8), px(10), px(10))
        right_layout.setSpacing(px(4))
        self.logs = LogView(title="实时日志")
        self.debug_switch = LineSwitch()
        self.debug_switch.setToolTip("开启后任务会输出更多 DEBUG 日志")
        self.shot_switch = LineSwitch()
        self.shot_switch.setToolTip("关闭后不再自动存图（错误/超时/卡死仍会截图）")
        self.logs.set_extra_widgets([("调试模式", self.debug_switch),
                                     ("保存截图", self.shot_switch)])
        self.debug_switch.toggled.connect(lambda on: self._emit_field("调试模式", 1 if on else 0))
        self.shot_switch.toggled.connect(lambda on: self._emit_field("保存截图", 1 if on else 0))
        self.logs.setMinimumWidth(px(520))
        right_layout.addWidget(self.logs, 1)

        # 右侧槽位：日志面板 ↔ 配置设置页 ↔ 任务参数页（页面**只覆盖日志面板**）
        self.right_stack = QStackedWidget()
        self.right_stack.addWidget(right)
        columns_layout.addWidget(self.right_stack, 1)

        root.addWidget(columns, 1)
        self._config_page = None
        self._task_page = None

    # ---------------------------------------------------------------- 数据
    def set_card(self, data: CardData) -> None:
        if self.card is None or self.card.id != data.id:
            self._pending_switches.clear()
        self.card = data
        self.set_config_invalid(
            bool(getattr(data, "is_invalid", False)),
            str(getattr(data, "load_error", "") or ""))
        self.title.setText(data.name)
        # 与卡片用**同一个**取角标函数：否则会出现"卡片写空闲、二级页写执行中"
        # （用户反馈第 4 条的状态不一致）
        text, _fg, _bg = badge_for(data.state, data.current_task)
        key = "idle_run" if (data.state == "running" and not data.current_task) else data.state
        _text, tag = STATE_BADGE.get(key, STATE_BADGE["idle"])
        self.status.setText(text)
        set_prop(self.status, "tag", tag)
        running = data.state in ("running", "starting")
        self._apply_toggle(running)
        # 2026-12-09：启动中允许点「取消启动」（之前 starting 也禁用，
        # 导致启动就绪门禁最长 90s 期间用户完全暂停不了）；停止中仍禁用避免连点。
        self.btn_toggle.setEnabled(data.state != "stopping")
        if data.state == "starting":
            self.btn_toggle.setToolTip("取消启动调度器")
        elif data.state == "stopping":
            self.btn_toggle.setToolTip("正在停止调度器…")
        if getattr(self, "_config_invalid", False):
            self.btn_toggle.setEnabled(False)
        # 不要在这里 reset_follow：set_card 会被每次调度器快照/生命周期刷新调用，
        # 用户关闭「自动滚动」后会被重新勾选并滚到底部。进入二级页时由
        # MainWindow.open_detail 显式恢复默认自动滚动。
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

    # ---- 实时画面（队列上方那个 16:9 面板）----
    def set_preview(self, pixmap: QPixmap) -> None:
        self.preview.set_frame(pixmap)

    def release_preview(self) -> None:
        """离开详情页时释放最新一帧，减少 UI 常驻 QPixmap。"""
        self.preview.clear_frame()

    def set_preview_state(self, state: str) -> None:
        """没画面时给一句人话，别让面板空着。"""
        text, _tag = STATE_BADGE.get(state, STATE_BADGE["idle"])
        self.preview.set_placeholder(text if state != "running" else "等待画面…")
        if state not in ("running", "starting"):
            self.preview.clear_frame()

    def _apply_toggle(self, running: bool) -> None:
        """一个按钮两种形态：绿播放 = 启动；红暂停 = 停止。"""
        self._toggle_running = bool(running)
        if running:
            self.btn_toggle.setIcon(icons.icon("PauseOutlined", COLORS["danger"], px(20)))
            self.btn_toggle.setToolTip("暂停调度器")
        else:
            self.btn_toggle.setIcon(icons.icon("PlayArrowOutlined", COLORS["success"], px(20)))
            self.btn_toggle.setToolTip("启动调度器")

    def refresh_theme(self) -> None:
        """H-09：主题切换后按当前 token 刷新图标/任务树色标与徽章 QSS。"""
        self.back_btn.setIcon(
            icons.icon("ArrowBackBold", COLORS["text"], px(20)))
        if hasattr(self, "_toggle_running"):
            self._apply_toggle(self._toggle_running)
        if getattr(self, "card", None) is not None:
            self._rebuild_tree()

    def is_running(self) -> bool:
        return self.card is not None and self.card.state in ("running", "starting")

    def set_connection(self, ok: bool) -> None:
        self.log_hint.setText("实时" if ok else "离线（历史）")

    def load_tasks(self, rows: list[TaskRow]) -> None:
        """显式加载/切换配置：强制重建任务树。"""
        self._all_tasks = list(rows)
        self._rebuild_tree()
        self.filter_group(None)

    def update_tasks(self, rows: list[TaskRow]) -> None:
        """WS 快照热路径：只有任务结构（成员/分组/启用）变化时才重建任务树。

        调度器运行时快照约每秒推送一次；旧实现每次都 clear + 重建 QTreeWidget，
        用户点击/滚动会被不断打断。这里把状态/时间更新与树结构更新分开：
        - 成员、分组、启用状态没变 → 只更新任务队列模型；
        - 变了 → 才重建树（并保留滚动位置）。
        """
        def _tree_sig(items: list[TaskRow]):
            return tuple(sorted((r.name, r.group, bool(r.enabled), bool(r.failed),
                                 r.failure_label) for r in items))

        old_sig = _tree_sig(self._all_tasks)
        self._all_tasks = list(rows)
        if _tree_sig(self._all_tasks) != old_sig:
            self._rebuild_tree()
        self.filter_group(self._current_group)

    def append_log(self, level: str, message: str, ts: float = 0.0) -> None:
        self.logs.append(level, message, ts)

    def load_logs(self, rows: list[LogRow]) -> None:
        self.logs.clear()
        self.logs.append_many(rows)

    # ---- 配置设置页 / 任务参数页（都叠加在队列&日志区域上）----
    def _on_config_button(self) -> None:
        """点击 ⚙：先收起 tooltip，避免点击瞬间闪出小提示窗（用户反馈 6）。"""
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
        page.hide()                     # 先隐藏，加入堆栈后再显示，避免短暂顶层窗口
        self.right_stack.addWidget(page)
        self.right_stack.setCurrentWidget(page)

    def show_task_page(self, task_name: str, schema: dict, current: dict,
                       intro: str = "") -> None:
        """点任务树里的任务：任务参数页同样叠加在队列+日志区域上。"""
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
        """同步日志面板右上角的两个开关（``blockSignals`` 保证不触发写回）。"""
        for switch, value in ((self.debug_switch, debug), (self.shot_switch, shot)):
            switch.blockSignals(True)
            try:
                switch.setChecked(bool(value))
            finally:
                switch.blockSignals(False)

    def _emit_field(self, key: str, value) -> None:
        """把开关变化**连值一起**发出去（旧实现只发 key，两个开关会串线）。"""
        if self.card is None:
            return
        self.field_changed.emit(key, value)

    # ---------------------------------------------------------------- 内部
    GROUP_ORDER = ["每日", "每周", "每月", "周期", "活动", "任务"]

    def _emit(self, signal) -> None:
        if self.card is not None:
            signal.emit(self.card.id)

    def _on_toggle(self) -> None:
        """合并按钮：运行中就暂停，否则启动。"""
        if self.is_running():
            self._emit(self.pause_requested)
        else:
            self._emit(self.start_requested)

    def _on_screenshot(self) -> None:
        self._emit(self.screenshot_requested)

    def _on_feedback(self) -> None:
        self._emit(self.feedback_requested)

    def _rebuild_tree(self) -> None:
        old_scroll = self.tree.verticalScrollBar().value()
        old_expanded = {}
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            old_expanded[item.data(0, Qt.ItemDataRole.UserRole)] = item.isExpanded()
        self.tree.clear()
        self._switches.clear()
        group_font = QFont(self.font())
        group_font.setPixelSize(px(15))
        group_font.setBold(True)
        child_font = QFont(self.font())
        child_font.setPixelSize(px(14))

        groups: dict[str, list[TaskRow]] = {}
        for row in self._all_tasks:
            groups.setdefault(row.group, []).append(row)
        ordered = sorted(groups.items(),
                         key=lambda kv: (self.GROUP_ORDER.index(kv[0])
                                         if kv[0] in self.GROUP_ORDER
                                         else len(self.GROUP_ORDER)))
        for group, rows in ordered:
            # 两种模式都显示全部任务（含禁用）；不再提供「显示禁用」开关
            item = QTreeWidgetItem([f"{group} ({len(rows)})"])
            item.setData(0, Qt.ItemDataRole.UserRole, group)
            item.setFont(0, group_font)
            item.setSizeHint(0, QSize(0, px(32)))
            for row in rows:
                child = QTreeWidgetItem([row.name])
                child.setData(0, Qt.ItemDataRole.UserRole, ("task", row.name))
                child.setFont(0, child_font)
                child.setSizeHint(0, QSize(0, px(34)))       # 子项上下间距加大
                if row.failed:
                    child.setForeground(0, QColor(COLORS["danger"]))
                    tip = f"{row.name}：{row.failure_label or '失败'}"
                    if row.failure_reason:
                        tip += f" — {row.failure_reason}"
                    child.setToolTip(0, tip)
                elif not row.enabled:
                    child.setForeground(0, QColor(COLORS["text_tertiary"]))
                item.addChild(child)
                switch = LineSwitch()
                switch.setChecked(self._pending_switches.get(row.name, row.enabled))
                switch.setToolTip("启用/禁用该任务")
                switch.toggled.connect(
                    lambda on, name=row.name: self._on_tree_toggle(name, on))
                holder = QWidget()
                holder_layout = QHBoxLayout(holder)
                holder_layout.setContentsMargins(0, 0, px(4), 0)
                holder_layout.setSpacing(px(4))
                holder_layout.addStretch(1)
                if row.failed:
                    badge = QLabel(row.failure_label or "失败")
                    badge.setStyleSheet(
                        f"color: {COLORS['danger']}; background: {COLORS['danger_bg']}; "
                        f"border-radius: {px(7)}px; padding: {px(1)}px {px(6)}px; "
                        f"font-size: {px(10)}px;")
                    badge.setToolTip(row.failure_reason or row.failure_label)
                    holder_layout.addWidget(badge)
                holder_layout.addWidget(switch)
                self.tree.setItemWidget(child, 0, holder)
                self._switches[row.name] = switch
            self.tree.addTopLevelItem(item)
            item.setExpanded(old_expanded.get(group, True))
        self.tree.clearSelection()
        self.tree.verticalScrollBar().setValue(old_scroll)

    def _on_tree_click(self, item: QTreeWidgetItem, _column: int) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(data, tuple):
            # 子节点：打开该任务的配置
            self.task_config_requested.emit(data[1])
            self._select_task(data[1])
        elif data is not None:
            # 根节点：**只做展开/收起**，不再筛选任务队列（用户反馈：那是预期外行为）
            item.setExpanded(not item.isExpanded())

    def _on_tree_toggle(self, name: str, enabled: bool) -> None:
        # 拨杆先反映点击意图，队列与错误标签等后端回执确认再改。
        if self.card is not None:
            self._pending_switches[name] = enabled
            self.toggle_task.emit(self.card.id, name, enabled)

    def apply_task_toggle(self, name: str, enabled: bool | None, *,
                          clear_failure: bool = False, pending: bool = False) -> None:
        """成功后同步任务行。失败时传 None，恢复到最后一次确认的值。"""
        if not pending:
            self._pending_switches.pop(name, None)
        for row in self._all_tasks:
            if row.name == name:
                if enabled is not None:
                    row.enabled = enabled
                if clear_failure:
                    row.failed = False
                    row.failure_label = ""
                    row.failure_reason = ""
                if enabled and not row.failed and row.status in ("disabled", "failed"):
                    row.status = "waiting"
                elif enabled is False and not row.failed and row.status != "running":
                    row.status = "disabled"
                self._rebuild_tree()
                self.filter_group(self._current_group)
                return

    # ---------------------------------------------------------------- 失败条幅/标签
    def set_alerts(self, alerts: list[dict] | None) -> None:
        """更新失败条幅与任务树/队列失败标签（两模式共用；不因旧缓存回退丢失）。"""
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
            if (not row.failed or row.status != "failed"
                    or row.failure_label != label or row.failure_reason != reason):
                row.failed = True
                row.status = "failed"
                row.failure_label = label
                row.failure_reason = reason
                changed = True
        if changed:
            self._rebuild_tree()
            self.filter_group(self._current_group)

    def _on_alert_dismiss(self, key: str) -> None:
        if self.card is not None:
            self.alert_dismissed.emit(self.card.id, str(key))

    def filter_group(self, group: str | None) -> None:
        """账号模式任务队列：显示当前分组内**已启用**任务（任务树始终显示全部任务）。"""
        self._current_group = group
        rows = [r for r in self._all_tasks
                if (group is None or r.group == group) and r.enabled]
        rows = sort_task_rows(rows)
        if rows != self.task_model.rows():
            selected = self.current_task_name()
            self.task_model.set_rows(rows)
            if selected:
                self._select_task(selected)
        self.task_count.setText(f"({len(rows)})")

    def current_task_name(self) -> str | None:
        index = self.task_list.currentIndex()
        if not index.isValid() or not 0 <= index.row() < self.task_model.rowCount():
            return None
        return self.task_model.row_at(index.row()).name

    def _select_task(self, name: str) -> None:
        for i in range(self.task_model.rowCount()):
            if self.task_model.row_at(i).name == name:
                self.task_list.setCurrentIndex(self.task_model.index(i, 0))
                self.task_list.scrollTo(self.task_model.index(i, 0))
                return

    def _on_execute(self, name: str) -> None:
        if self.card is not None:
            self.execute_task.emit(self.card.id, name)


# ---------------------------------------------------------------- 演示数据
def demo_logs(count: int = 26) -> list[LogRow]:
    samples = [
        ("INFO", "调度器已启动（配置 Config_1）"),
        ("DEBUG", "识别到场景: 主场景"),
        ("INFO", "TransitionManager: 主场景->每日分享"),
        ("DEBUG", "元素查找 [分享按钮] 命中，耗时 12ms"),
        ("INFO", "每日分享: 已点击分享，等待 3s"),
        ("WARNING", "网络不畅通 弹窗，已自动关闭（这条故意写长，用来验证超出单行的日志点击可以展开成多行）"),
        ("INFO", "每日分享: 任务完成（1/14）"),
        ("ERROR", "任务失败: 忍界指引（已挂条幅，需手动重启）"),
        ("DEBUG", "连点器已启动（点击间隔 120ms）"),
        ("INFO", "叛忍来袭: 自动参战已开启，声明等待"),
    ]
    now = time.time()
    return [LogRow(level, f"{text} #{i + 1}", now - (count - i) * 3)
            for i, (level, text) in enumerate(samples * 3)][:count]


def demo_tasks_for(_config_id: str) -> list[TaskRow]:
    return demo_tasks()
