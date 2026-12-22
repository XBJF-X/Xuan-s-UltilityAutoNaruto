# -*- coding: utf-8 -*-
"""任务队列：只显示**已启用**任务的状态 + 下次执行时间。

职责划分（用户要求，M4.3）：
* **任务树**（`ui/views/detail.py` 左栏）负责启用/禁用 + 点开任务配置；
* **任务队列**（本文件）只显示已启用任务的状态，不再切换启用状态；
* 执行入口只保留**右键菜单「执行」**（用户 2026-12-08 要求去掉行内执行按钮，
  并压低菜单项高度）。

行布局：

    ┃ [001] 每日分享  执行中
    ┃ 下次执行: 2026-12-06 05:01:00

* 状态 pill **跟主标题同一行、紧跟在任务名后面**，不占右侧独立一列；
* 右键任务行弹出紧凑菜单（仅「执行」）。

颜色与状态语义沿用原前端 `Dashboard.vue`：执行中=绿、就绪=黄、等待=灰、失败=红。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from PySide6.QtCore import QAbstractListModel, QModelIndex, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QListView, QMenu, QStyle, QStyledItemDelegate, QWidget,
)

from ui.resources.theme import COLORS, DynamicThemeMap, px

NAME_ROLE = Qt.ItemDataRole.UserRole + 1
STATUS_ROLE = Qt.ItemDataRole.UserRole + 2
PRIORITY_ROLE = Qt.ItemDataRole.UserRole + 3
NEXT_ROLE = Qt.ItemDataRole.UserRole + 4
ENABLED_ROLE = Qt.ItemDataRole.UserRole + 5
FAILURE_ROLE = Qt.ItemDataRole.UserRole + 6
FAILURE_REASON_ROLE = Qt.ItemDataRole.UserRole + 7

ROW_H = px(64)
BAR_W = px(3)
PILL_H = px(20)
#: 右键菜单项高度：比全局 QMenu 的 6px padding 更低，避免菜单"太胖"
MENU_ITEM_STYLE = (
    f"QMenu {{ padding: {px(2)}px; }} "
    f"QMenu::item {{ padding: {px(2)}px {px(24)}px {px(2)}px {px(10)}px; "
    f"border-radius: {px(4)}px; }}")

#: 状态 → (pill 文案, 主色 token, 整行底色 token)；访问时按当前主题解析（H-09/L-03）
STATUS_STYLE = DynamicThemeMap({
    "running": ("执行中", "@success", "@success_bg"),
    "ready": ("就绪", "@warning", "@warning_bg"),
    "waiting": ("等待", "@text_tertiary", ""),
    "failed": ("失败", "@danger", "@danger_bg"),
    "disabled": ("已禁用", "@disabled", ""),
})

#: 任务队列排序的状态优先级：执行 → 就绪 → 等待 → 失败 → 禁用
STATUS_ORDER = {
    "running": 0,
    "ready": 1,
    "waiting": 2,
    "failed": 3,
    "disabled": 4,
}


def _time_sort_value(value: datetime | None) -> float:
    """时间排序值：None 排最后；aware/naive 统一转 timestamp 避免混合比较异常。"""
    if value is None:
        return float("inf")
    try:
        return float(value.timestamp())
    except (OverflowError, OSError, ValueError):
        return float("inf")


def sort_task_rows(rows: list["TaskRow"]) -> list["TaskRow"]:
    """任务队列统一排序：状态 → 下次执行时间 → 优先级 → 创建时间 → 名称。

    - 禁用的任务按 disabled 处理，与 UI 灰色“已禁用”一致；
    - 下次执行时间/创建时间缺失时排在同类最后；
    - 名称使用 Unicode 字典序（无额外依赖）。
    """
    def key(row: "TaskRow"):
        status = row.status if row.enabled else "disabled"
        return (
            STATUS_ORDER.get(status, STATUS_ORDER["waiting"]),
            _time_sort_value(row.next_execute_at),
            int(row.priority or 0),
            _time_sort_value(row.create_time_at),
            row.name,
        )

    return sorted(rows, key=key)


def pill_color_for(status: str, enabled: bool) -> tuple[str, str, str]:
    """取 (文案, 主色, 行底色)；禁用的任务一律按已禁用渲染。"""
    key = status if enabled else "disabled"
    return STATUS_STYLE.get(key, STATUS_STYLE["waiting"])


def layout_row(rect: QRect, name: str, priority: int, status: str, enabled: bool,
               title_font: QFont, pill_font: QFont) -> dict:
    """计算一行的排版（delegate 画、view 命中测试都必须用这一份）。

    布局（用户确认版）：

        单列：``[状态] [优先级] 任务名``
              ``下次执行: …``
        （执行只走右键菜单，行内不再有按钮——用户 2026-12-08 要求）
    """
    pill_text, _color, _bg = pill_color_for(status, enabled)
    title_metrics = QFontMetrics(title_font)
    prefix = f"[{priority}] "
    prefix_w = title_metrics.horizontalAdvance(prefix)
    pill_w = max(px(48), QFontMetrics(pill_font).horizontalAdvance(pill_text) + px(16))

    x_text = rect.left() + BAR_W + px(10)
    y_title = rect.top() + px(8)
    pill_rect = QRect(x_text, y_title + (px(22) - PILL_H) // 2, pill_w, PILL_H)

    # 无行内执行按钮：名字与第二行都占满整行宽度
    name_left = pill_rect.right() + px(8)
    right_pad = px(10)
    room = max(px(24), rect.right() - right_pad - (name_left + prefix_w))
    shown = title_metrics.elidedText(name, Qt.TextElideMode.ElideRight, room)
    name_w = title_metrics.horizontalAdvance(shown)

    prefix_rect = QRect(name_left, y_title, prefix_w, px(22))
    name_rect = QRect(name_left + prefix_w, y_title, name_w, px(22))
    return {
        "prefix": prefix, "prefix_rect": prefix_rect,
        "name_rect": name_rect, "shown": shown,
        "pill_rect": pill_rect, "pill_text": pill_text,
        # 第二行横跨整行（从状态 pill 左沿到行尾）
        "meta_rect": QRect(x_text, rect.top() + px(36),
                           max(px(80), rect.right() - right_pad - x_text), px(18)),
    }


@dataclass
class TaskRow:
    name: str
    group: str = "每日"
    priority: int = 0
    status: str = "waiting"      # running / ready / waiting / failed / disabled
    next_run: str = "—"          # 展示用："12-06 05:01" 或 "—"
    enabled: bool = True
    #: 排序用完整时间（快照格式解析）；展示仍用 next_run
    next_execute_at: datetime | None = None
    create_time_at: datetime | None = None
    #: 失败事实（来自 alerts / 任务快照）：任务树与队列共用失败标签
    failed: bool = False
    failure_label: str = ""
    failure_reason: str = ""


class TaskModel(QAbstractListModel):
    def __init__(self, rows: list[TaskRow] | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows: list[TaskRow] = list(rows or [])

    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return row.name
        if role == NAME_ROLE:
            return row.name
        if role == STATUS_ROLE:
            return row.status
        if role == PRIORITY_ROLE:
            return row.priority
        if role == NEXT_ROLE:
            return row.next_run
        if role == ENABLED_ROLE:
            return row.enabled
        if role == FAILURE_ROLE:
            return row.failure_label
        if role == FAILURE_REASON_ROLE:
            return row.failure_reason
        if role == Qt.ItemDataRole.ToolTipRole:
            if row.failure_reason:
                label = row.failure_label or "失败"
                return f"{row.name}：{label} — {row.failure_reason}"
            return row.name
        return None

    def set_rows(self, rows: list[TaskRow]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def row_at(self, index: int) -> TaskRow:
        return self._rows[index]

    def rows(self) -> list[TaskRow]:
        return list(self._rows)


class TaskDelegate(QStyledItemDelegate):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(0, ROW_H)

    def paint(self, painter: QPainter, option, index) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = option.rect
        enabled = bool(index.data(ENABLED_ROLE))
        status = str(index.data(STATUS_ROLE) or "waiting")
        _pill_text, pill_color, row_bg = pill_color_for(status, enabled)

        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        bg = QColor(COLORS["primary_bg"]) if selected else (
            QColor(COLORS["surface"]) if hovered else QColor(row_bg or COLORS["card_bg"]))
        painter.fillRect(rect, bg)
        painter.fillRect(QRect(rect.left(), rect.top(), BAR_W, rect.height()),
                         QColor(pill_color))

        # ---- 排版（与命中测试共用 layout_row）----
        title_font = QFont(option.font)
        title_font.setPixelSize(px(15))
        title_font.setBold(True)
        pill_font = QFont(option.font)
        pill_font.setPixelSize(px(12))
        pill_font.setBold(True)
        name = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        geometry = layout_row(rect, name, int(index.data(PRIORITY_ROLE) or 0),
                              status, enabled, title_font, pill_font)

        # ---- 主行：[优先级] 任务名  状态 ----
        painter.setFont(title_font)
        painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
        painter.drawText(geometry["prefix_rect"],
                         int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                         geometry["prefix"])
        painter.setPen(QPen(QColor(COLORS["text"] if enabled else COLORS["text_tertiary"])))
        painter.drawText(geometry["name_rect"],
                         int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                         geometry["shown"])

        pill = geometry["pill_rect"]
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(pill_color))
        painter.drawRoundedRect(pill, PILL_H // 2, PILL_H // 2)
        painter.setFont(pill_font)
        painter.setPen(QPen(QColor(COLORS["on_primary"])))
        painter.drawText(pill, int(Qt.AlignmentFlag.AlignCenter), geometry["pill_text"])

        # ---- 副行：失败标签（失败行） / 下次执行 ----
        meta_font = QFont(option.font)
        meta_font.setPixelSize(px(13))
        painter.setFont(meta_font)
        meta_rect = geometry["meta_rect"]
        failure_label = str(index.data(FAILURE_ROLE) or "")
        if status == "failed" and failure_label:
            painter.setPen(QPen(QColor(COLORS["danger"])))
            meta_text = f"失败: {failure_label}"
        else:
            painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
            next_run = str(index.data(NEXT_ROLE) or "—")
            meta_text = f"下次执行: {next_run}"
        painter.drawText(meta_rect,
                         int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                         painter.fontMetrics().elidedText(
                             meta_text, Qt.TextElideMode.ElideRight,
                             meta_rect.width()))

        painter.restore()


class TaskList(QListView):
    """任务队列视图：行内不再有「执行」按钮，右键菜单保留唯一执行入口。"""

    execute_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setUniformItemSizes(True)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setFrameShape(QListView.Shape.NoFrame)
        self.setItemDelegate(TaskDelegate(self))
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)

    def _delegate(self) -> TaskDelegate:
        return self.itemDelegate()

    def _row_name(self, index) -> str:
        return str(index.data(Qt.ItemDataRole.DisplayRole) or "")

    def build_menu(self, index) -> QMenu:
        """构造任务行右键菜单（仅「执行」；菜单项压低到 ~25px 高）。"""
        menu = QMenu(self)
        menu.setStyleSheet(MENU_ITEM_STYLE)
        act_run = menu.addAction("执行")
        act_run.triggered.connect(
            lambda _checked=False, name=self._row_name(index):
            self.execute_requested.emit(name))
        return menu

    def _show_menu(self, pos) -> None:
        index = self.indexAt(pos)
        if not index.isValid():
            return
        menu = self.build_menu(index)
        menu.exec(self.viewport().mapToGlobal(pos))


def demo_tasks() -> list[TaskRow]:
    """演示数据（真实数据来自 ``scheduler.snapshot``）。"""
    return [
        TaskRow("每日分享", "每日", 1, "running", "12-06 05:01"),
        TaskRow("金币招财", "每日", 2, "ready", "12-06 05:01"),
        TaskRow("任务集会所", "每日", 3, "waiting", "12-06 07:30"),
        TaskRow("秘境探险", "每日", 4, "waiting", "12-06 05:01"),
        TaskRow("叛忍来袭", "活动", 5, "waiting", "12-09 21:00"),
        TaskRow("要塞争夺战", "活动", 6, "failed", "—"),
        TaskRow("天地战场", "活动", 7, "waiting", "12-09 21:00"),
        TaskRow("每周胜场", "每周", 8, "disabled", "—", enabled=False),
        TaskRow("赛季胜场", "每周", 9, "waiting", "12-07 05:01"),
    ]
