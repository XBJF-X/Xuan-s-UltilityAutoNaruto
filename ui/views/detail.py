# -*- coding: utf-8 -*-
"""二级页：配置详情（点卡片进入）。

职责划分（M4.3 用户反馈后）：

* **左栏「任务分类」= 任务的管理面**：右上角可切换"显示禁用"，每个任务右侧有
  启用/禁用快捷开关，**点任务名直接打开该任务的配置**（介绍 + 执行参数）；
* **中栏「任务队列」= 运行态视图**：只显示已启用任务的状态、下次执行时间，
  每行右侧一个常驻「立即执行」；
* **右栏「实时日志」**= 该配置独立的日志（主程序日志在首页底部）。

布局（三栏可拖拽）：

    ← 返回  玄不救非 · Config_1   [运行中]    ▶启动 ⏸暂停  📷截图  📁日志  ⚙配置设置
    ┌ 任务分类 ────────┐┌ 任务队列 ────────┐┌ 实时日志 ─────────┐
    │ 每日 (4)      [ ]││ [001] 每日 执行中 ││ 23:47:10 INFO ... │
    │  每日分享     ●  ││ 下次执行: ...     ││                   │
    └──────────────────┘└───────────────────┘└───────────────────┘
"""

from __future__ import annotations

import time

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QHeaderView, QLabel, QPushButton, QSplitter,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from ui.resources import icons
from ui.resources.theme import COLORS, px
from ui.widgets.cards import STATE_BADGE, CardData
from ui.widgets.common import icon_button, set_prop
from ui.widgets.log_view import LogRow, LogView
from ui.widgets.task_list import TaskList, TaskModel, TaskRow, demo_tasks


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

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.card: CardData | None = None
        self._all_tasks: list[TaskRow] = []
        self._current_group: str | None = None
        self._switches: dict[str, QCheckBox] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(px(14), px(10), px(14), px(12))
        root.setSpacing(px(8))

        # ---------------- 头部（二级页自己的功能栏）----------------
        head = QHBoxLayout()
        head.setSpacing(px(8))
        self.back_btn = QPushButton("  返回")
        self.back_btn.setProperty("variant", "text")
        self.back_btn.setIcon(icons.icon("ArrowBackOutlined", COLORS["text_secondary"], px(16)))
        self.back_btn.setIconSize(QSize(px(16), px(16)))
        self.back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_btn.clicked.connect(self.back)
        head.addWidget(self.back_btn)

        self.title = QLabel("—")
        self.title.setProperty("role", "title")
        head.addWidget(self.title)
        self.subtitle = QLabel("")
        self.subtitle.setProperty("role", "tertiary")
        head.addWidget(self.subtitle)

        self.status = QLabel("未启动")
        self.status.setProperty("tag", "idle")
        head.addWidget(self.status)
        head.addStretch(1)

        self.btn_start = QPushButton("启动")
        self.btn_start.setProperty("variant", "primary")
        self.btn_start.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_start.clicked.connect(self._on_start)
        head.addWidget(self.btn_start)

        self.btn_pause = QPushButton("暂停")
        self.btn_pause.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_pause.clicked.connect(self._on_pause)
        head.addWidget(self.btn_pause)

        self.btn_shot = icon_button("CameraOutlined", "截一张图（保存到日志目录）")
        self.btn_shot.clicked.connect(self._on_screenshot)
        head.addWidget(self.btn_shot)

        self.btn_log = icon_button("FolderOpenOutlined", "打开该配置的日志目录")
        self.btn_log.clicked.connect(self._on_feedback)
        head.addWidget(self.btn_log)

        self.btn_config = icon_button("TuneOutlined", "配置设置（串口/密码/分辨率…）")
        self.btn_config.clicked.connect(lambda: self._emit(self.settings_requested))
        head.addWidget(self.btn_config)
        root.addLayout(head)

        # ---------------- 三栏 ----------------
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        # 左：任务树（管理面）
        left = QFrame()
        left.setObjectName("Panel")
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(px(10), px(8), px(10), px(10))
        left_layout.setSpacing(px(6))
        left_head = QHBoxLayout()
        left_title = QLabel("任务分类")
        left_title.setProperty("role", "section")
        left_head.addWidget(left_title)
        left_head.addStretch(1)
        self.show_disabled = QCheckBox("显示禁用")
        self.show_disabled.setToolTip("任务树与任务队列是否显示已禁用的任务")
        self.show_disabled.toggled.connect(self._on_show_disabled)
        left_head.addWidget(self.show_disabled)
        left_layout.addLayout(left_head)

        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setFrameShape(QFrame.Shape.NoFrame)
        self.tree.setIndentation(px(10))
        self.tree.setTextElideMode(Qt.TextElideMode.ElideNone)
        # 单列拉伸：否则右侧开关会被列宽裁掉
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.tree.itemClicked.connect(self._on_tree_click)
        left_layout.addWidget(self.tree, 1)
        left.setMinimumWidth(px(190))
        left.setMaximumWidth(px(320))
        splitter.addWidget(left)

        # 中：任务队列（运行态）
        center = QFrame()
        center.setObjectName("Panel")
        center_layout = QVBoxLayout(center)
        center_layout.setContentsMargins(px(10), px(8), px(10), px(10))
        center_layout.setSpacing(px(6))
        center_head = QHBoxLayout()
        center_title = QLabel("任务队列")
        center_title.setProperty("role", "section")
        self.task_count = QLabel("")
        self.task_count.setProperty("role", "tertiary")
        center_head.addWidget(center_title)
        center_head.addWidget(self.task_count)
        center_head.addStretch(1)
        center_layout.addLayout(center_head)

        self.task_model = TaskModel([], self)
        self.task_list = TaskList()
        self.task_list.setModel(self.task_model)
        self.task_list.execute_requested.connect(self._on_execute)
        center_layout.addWidget(self.task_list, 1)
        center.setMinimumWidth(px(390))
        center.setMaximumWidth(px(580))
        splitter.addWidget(center)

        # 右：实时日志
        right = QFrame()
        right.setObjectName("Panel")
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(px(10), px(8), px(10), px(10))
        right_layout.setSpacing(px(6))
        right_head = QHBoxLayout()
        right_title = QLabel("实时日志")
        right_title.setProperty("role", "section")
        self.log_hint = QLabel("最多保留 800 条")
        self.log_hint.setProperty("role", "tertiary")
        right_head.addWidget(right_title)
        right_head.addWidget(self.log_hint)
        right_head.addStretch(1)
        right_layout.addLayout(right_head)
        self.logs = LogView()
        right_layout.addWidget(self.logs, 1)
        splitter.addWidget(right)

        splitter.setSizes([px(190), px(400), px(340)])
        splitter.setStretchFactor(1, 1)
        root.addWidget(splitter, 1)

    # ---------------------------------------------------------------- 数据
    def set_card(self, data: CardData) -> None:
        self.card = data
        self.title.setText(data.name)
        self.subtitle.setText(f"{data.id} · {'任务预设' if data.kind == 'preset' else '账号配置'}")
        text, tag = STATE_BADGE.get(data.state, STATE_BADGE["idle"])
        self.status.setText(text)
        set_prop(self.status, "tag", tag)
        running = data.state in ("running", "starting")
        self.btn_pause.setEnabled(running)
        self.btn_start.setEnabled(not running)

    def set_connection(self, ok: bool) -> None:
        self.log_hint.setText("实时" if ok else "离线（历史）")

    def load_tasks(self, rows: list[TaskRow]) -> None:
        self._all_tasks = list(rows)
        self._rebuild_tree()
        self.filter_group(None)

    def append_log(self, level: str, message: str, ts: float = 0.0) -> None:
        self.logs.append(level, message, ts)

    def load_logs(self, rows: list[LogRow]) -> None:
        self.logs.clear()
        self.logs.append_many(rows)

    # ---------------------------------------------------------------- 内部
    #: 任务树分组顺序（与后端 TaskType 语义一致；未知分组排最后）
    GROUP_ORDER = ["每日", "每周", "每月", "周期", "活动", "任务"]

    def _emit(self, signal) -> None:
        if self.card is not None:
            signal.emit(self.card.id)

    def _on_start(self) -> None:
        self._emit(self.start_requested)

    def _on_pause(self) -> None:
        self._emit(self.pause_requested)

    def _on_screenshot(self) -> None:
        self._emit(self.screenshot_requested)

    def _on_feedback(self) -> None:
        self._emit(self.feedback_requested)

    def _rebuild_tree(self) -> None:
        """任务树：分组 + 每个任务一个右侧开关；不再有"全部任务"节点。"""
        self.tree.clear()
        self._switches.clear()
        show_disabled = self.show_disabled.isChecked()
        groups: dict[str, list[TaskRow]] = {}
        for row in self._all_tasks:
            groups.setdefault(row.group, []).append(row)
        ordered = sorted(groups.items(),
                         key=lambda kv: (self.GROUP_ORDER.index(kv[0])
                                         if kv[0] in self.GROUP_ORDER
                                         else len(self.GROUP_ORDER)))
        for group, rows in ordered:
            visible = [r for r in rows if show_disabled or r.enabled]
            item = QTreeWidgetItem([f"{group} ({len(rows)})"])
            item.setData(0, Qt.ItemDataRole.UserRole, group)
            for row in visible:
                child = QTreeWidgetItem([row.name])
                child.setData(0, Qt.ItemDataRole.UserRole, ("task", row.name))
                child.setSizeHint(0, QSize(0, px(26)))
                if not row.enabled:
                    child.setForeground(0, QColor(COLORS["text_tertiary"]))
                item.addChild(child)
                switch = QCheckBox()
                switch.setChecked(row.enabled)
                switch.setProperty("role", "switch")
                switch.setToolTip("启用/禁用该任务")
                switch.toggled.connect(
                    lambda on, name=row.name: self._on_tree_toggle(name, on))
                holder = QWidget()
                holder_layout = QHBoxLayout(holder)
                holder_layout.setContentsMargins(0, 0, px(4), 0)
                holder_layout.addStretch(1)
                holder_layout.addWidget(switch)
                self.tree.setItemWidget(child, 0, holder)
                self._switches[row.name] = switch
            self.tree.addTopLevelItem(item)
            item.setExpanded(True)
        self.tree.clearSelection()

    def _on_tree_click(self, item: QTreeWidgetItem, _column: int) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(data, tuple):
            # 点任务名 = 打开该任务的配置（介绍 + 执行参数）
            self.task_config_requested.emit(data[1])
            self._select_task(data[1])
        elif data is not None:
            self.filter_group(str(data))

    def _on_tree_toggle(self, name: str, enabled: bool) -> None:
        for row in self._all_tasks:
            if row.name == name:
                row.enabled = enabled
                row.status = "waiting" if enabled else "disabled"
                break
        self.filter_group(self._current_group)
        if self.card is not None:
            self.toggle_task.emit(self.card.id, name, enabled)

    def _on_show_disabled(self, _checked: bool) -> None:
        self._rebuild_tree()
        self.filter_group(self._current_group)

    def filter_group(self, group: str | None) -> None:
        """队列只显示**已启用**任务（是否包含禁用由"显示禁用"决定）。"""
        self._current_group = group
        show_disabled = self.show_disabled.isChecked()
        rows = [r for r in self._all_tasks
                if (group is None or r.group == group)
                and (show_disabled or r.enabled)]
        self.task_model.set_rows(rows)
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
        ("WARNING", "网络不畅通 弹窗，已自动关闭"),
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

