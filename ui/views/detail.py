# -*- coding: utf-8 -*-
"""二级页：配置/预设详情（点卡片进入）。

布局（三栏可拖拽，宽度记忆）：

    ← 返回  玄不救非 · Config_1   [运行中]        ▶ 启动  ⏸ 暂停  📷  ⚙
    ┌──────────┬───────────────────────────┬──────────────────────┐
    │ 任务分类  │ 任务队列 (9)               │ 实时日志              │
    │ ▸每日(4) │ 卡片式任务行 + 立即执行     │ 级别 chips + 搜索     │
    │ ▸每周(2) │                           │ 日志流（悬停高亮）     │
    │ ▸活动(3) │                           │ 跟随最新 / 平滑滚动    │
    └──────────┴───────────────────────────┴──────────────────────┘

本页只负责"组装 + 交互"，数据由外部（M3 起是 ``scheduler.snapshot`` / WS）喂进来。
"""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QLabel, QPushButton, QSplitter, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from ui.resources import icons
from ui.resources.theme import COLORS, px
from ui.widgets.cards import CardData, STATE_BADGE
from ui.widgets.common import icon_button, set_prop, text_button
from ui.widgets.log_view import LogRow, LogView
from ui.widgets.task_list import STATUS_STYLE, TaskList, TaskModel, TaskRow


class DetailPage(QWidget):
    back = Signal()
    start_requested = Signal(str)      # config_id
    pause_requested = Signal(str)
    screenshot_requested = Signal(str)
    settings_requested = Signal(str)
    execute_task = Signal(str, str)    # config_id, task_name
    toggle_task = Signal(str, str, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.card: CardData | None = None
        self._all_tasks: list[TaskRow] = []
        self._current_group: str | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 14)
        root.setSpacing(10)

        # ---------------- 头部 ----------------
        head = QHBoxLayout()
        head.setSpacing(10)
        self.back_btn = QPushButton("  返回")
        self.back_btn.setProperty("variant", "text")
        self.back_btn.setIcon(icons.icon("ArrowBackOutlined", COLORS["text_secondary"], 16))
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

        self.btn_start = text_button("启动", "PlayArrowOutlined", "primary")
        self.btn_start.clicked.connect(
            lambda: self.card and self.start_requested.emit(self.card.id))
        self.btn_pause = text_button("暂停", "PauseOutlined")
        self.btn_pause.clicked.connect(
            lambda: self.card and self.pause_requested.emit(self.card.id))
        head.addWidget(self.btn_start)
        head.addWidget(self.btn_pause)

        self.btn_shot = icon_button("CameraOutlined", "截图")
        self.btn_shot.clicked.connect(
            lambda: self.card and self.screenshot_requested.emit(self.card.id))
        self.btn_settings = icon_button("TuneOutlined", "配置参数")
        self.btn_settings.clicked.connect(
            lambda: self.card and self.settings_requested.emit(self.card.id))
        head.addWidget(self.btn_shot)
        head.addWidget(self.btn_settings)
        root.addLayout(head)

        # ---------------- 三栏 ----------------
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        # 左：任务分类
        left = QFrame()
        left.setObjectName("Panel")
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(px(10), px(10), px(10), px(10))
        left_layout.setSpacing(px(6))
        left_title = QLabel("任务分类")
        left_title.setProperty("role", "section")
        left_layout.addWidget(left_title)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setFrameShape(QFrame.Shape.NoFrame)
        # 子项缩进调小（默认 20 太吃宽度，任务名容易被截断），并允许横向滚动看全名
        self.tree.setIndentation(px(10))
        self.tree.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.tree.itemClicked.connect(self._on_tree_click)
        left_layout.addWidget(self.tree, 1)
        left.setMinimumWidth(px(170))
        left.setMaximumWidth(px(300))
        splitter.addWidget(left)

        # 中：任务队列（默认展示全部启用任务；右上角可勾选"显示禁用"）
        center = QFrame()
        center.setObjectName("Panel")
        center_layout = QVBoxLayout(center)
        center_layout.setContentsMargins(px(10), px(10), px(10), px(10))
        center_layout.setSpacing(px(6))
        center_head = QHBoxLayout()
        center_title = QLabel("任务队列")
        center_title.setProperty("role", "section")
        self.task_count = QLabel("")
        self.task_count.setProperty("role", "tertiary")
        center_head.addWidget(center_title)
        center_head.addWidget(self.task_count)
        center_head.addStretch(1)
        self.show_disabled = QCheckBox("显示禁用")
        self.show_disabled.setToolTip("默认只显示启用的任务；勾选后把已禁用的也列出来")
        self.show_disabled.toggled.connect(self._on_show_disabled)
        center_head.addWidget(self.show_disabled)
        center_layout.addLayout(center_head)

        self.task_model = TaskModel([], self)
        self.task_list = TaskList()
        self.task_list.setModel(self.task_model)
        self.task_list.execute_requested.connect(self._on_execute)
        self.task_list.toggle_requested.connect(self._on_toggle)
        center_layout.addWidget(self.task_list, 1)
        # 任务队列固定宽度观感（原前端也是固定宽度列表；窗口变宽不会把行拉变形）
        center.setMinimumWidth(px(380))
        center.setMaximumWidth(px(560))
        splitter.addWidget(center)

        # 右：日志
        right = QFrame()
        right.setObjectName("Panel")
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(10, 10, 10, 10)
        right_layout.setSpacing(6)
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

        splitter.setSizes([px(150), px(380), px(340)])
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

    def _rebuild_tree(self) -> None:
        """任务树只放**分组**（不再有"全部任务"节点：队列默认就是全部）。"""
        self.tree.clear()
        groups: dict[str, list[TaskRow]] = {}
        for row in self._all_tasks:
            groups.setdefault(row.group, []).append(row)
        ordered = sorted(groups.items(),
                         key=lambda kv: (self.GROUP_ORDER.index(kv[0])
                                         if kv[0] in self.GROUP_ORDER
                                         else len(self.GROUP_ORDER)))
        for group, rows in ordered:
            item = QTreeWidgetItem([f"{group} ({len(rows)})"])
            item.setData(0, Qt.ItemDataRole.UserRole, group)
            for row in rows:
                child = QTreeWidgetItem([row.name])
                child.setData(0, Qt.ItemDataRole.UserRole, ("task", row.name))
                item.addChild(child)
            self.tree.addTopLevelItem(item)
            item.setExpanded(True)
        self.tree.clearSelection()
        self.tree.expandAll()

    def _on_tree_click(self, item: QTreeWidgetItem, _column: int) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(data, tuple):
            self._select_task(data[1])
        elif data is None:
            self.filter_group(None)
        else:
            self.filter_group(str(data))

    def filter_group(self, group: str | None) -> None:
        """按分组 + "显示禁用"过滤（默认只显示启用任务）。"""
        self._current_group = group
        show_disabled = bool(getattr(self, "show_disabled", None)
                             and self.show_disabled.isChecked())
        rows = [r for r in self._all_tasks
                if (group is None or r.group == group)
                and (show_disabled or r.enabled)]
        self.task_model.set_rows(rows)
        self.task_count.setText(f"({len(rows)})")

    def _on_show_disabled(self, _checked: bool) -> None:
        self.filter_group(self._current_group)

    def current_task_name(self) -> str | None:
        """当前选中的任务名（参数面板用）。"""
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

    def _on_toggle(self, name: str, enabled: bool) -> None:
        for row in self._all_tasks:
            if row.name == name:
                row.enabled = enabled
                row.status = "waiting" if enabled else "disabled"
                break
        self.filter_group(self._current_group)
        if self.card is not None:
            self.toggle_task.emit(self.card.id, name, enabled)


# ---------------------------------------------------------------- 演示数据
def demo_logs(count: int = 26) -> list[LogRow]:
    """M3 前的假日志（真实数据来自 WS ``log.batch``）。"""
    samples = [
        ("INFO", "调度器已启动（配置 Config_1）"),
        ("DEBUG", "识别到场景: 主场景"),
        ("INFO", "TransitionManager: 主场景->每日分享"),
        ("DEBUG", "元素查找 [分享按钮] 命中，耗时 12ms"),
        ("WARNING", "网络不畅通 弹窗，已自动关闭"),
        ("INFO", "每日分享: 已点击分享，等待 3s"),
        ("DEBUG", "识别到场景: 每日分享-完成"),
        ("INFO", "每日分享: 任务完成（1/14）"),
        ("INFO", "TransitionManager: 每日分享->金币招财"),
        ("DEBUG", "OCR 识别: 金币 x 1288"),
        ("INFO", "金币招财: 已购买 1 次"),
        ("ERROR", "任务失败: 忍界指引（已挂条幅，需手动重启）"),
        ("DEBUG", "连点器已启动（点击间隔 120ms）"),
        ("INFO", "叛忍来袭: 自动参战已开启，声明等待"),
        ("INFO", "叛忍来袭: 战斗结束，回到主场景"),
    ]
    rows: list[LogRow] = []
    base = 1733500000.0
    for i in range(count):
        level, message = samples[i % len(samples)]
        rows.append(LogRow(level, message, base + i * 3))
    return rows


def demo_tasks_for(card_id: str) -> list[TaskRow]:
    from ui.widgets.task_list import demo_tasks

    rows = demo_tasks()
    for i, row in enumerate(rows):
        row.priority = i + 1
    return rows


__all__ = ["DetailPage", "demo_logs", "demo_tasks_for", "STATUS_STYLE"]
