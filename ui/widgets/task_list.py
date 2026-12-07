# -*- coding: utf-8 -*-
"""任务队列：只显示**已启用**任务的状态 + 立即执行 + 下次执行时间。

职责划分（用户要求，M4.3）：
* **任务树**（`ui/views/detail.py` 左栏）负责启用/禁用 + 点开任务配置；
* **任务队列**（本文件）只显示已启用任务的状态与操作，不再切换启用状态。

行布局：

    ┃ [001] 每日分享  执行中              立即执行
    ┃ 下次执行: 2026-12-06 05:01:00

* 状态 pill **跟主标题同一行、紧跟在任务名后面**，不占右侧独立一列；
* 右侧只有一个常驻「立即执行」按钮（自绘 + 命中测试，避免一行一个 QWidget）。

颜色与状态语义沿用原前端 `Dashboard.vue`：执行中=绿、就绪=黄、等待=灰、失败=红。
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QAbstractListModel, QModelIndex, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QListView, QMenu, QStyle, QStyledItemDelegate, QWidget,
)

from ui.resources.theme import COLORS, px

NAME_ROLE = Qt.ItemDataRole.UserRole + 1
STATUS_ROLE = Qt.ItemDataRole.UserRole + 2
PRIORITY_ROLE = Qt.ItemDataRole.UserRole + 3
NEXT_ROLE = Qt.ItemDataRole.UserRole + 4
ENABLED_ROLE = Qt.ItemDataRole.UserRole + 5

ROW_H = px(64)
BAR_W = px(3)
RUN_W = px(60)               # 按钮改窄（文案「执行」）
RUN_H = px(26)
PILL_H = px(20)
BUTTON_GAP = px(8)           # 名字列与右侧按钮之间的最小间隔

#: 状态 → (pill 文案, 主色, 整行底色)
STATUS_STYLE = {
    "running": ("执行中", "#52c41a", "#f6ffee"),
    "ready": ("就绪", "#faad14", "#fffbe6"),
    "waiting": ("等待", "#bbbbbb", ""),
    "failed": ("失败", COLORS["danger"], COLORS["danger_bg"]),
    "disabled": ("已禁用", "#d9d9d9", ""),
}


def pill_color_for(status: str, enabled: bool) -> tuple[str, str, str]:
    """取 (文案, 主色, 行底色)；禁用的任务一律按已禁用渲染。"""
    key = status if enabled else "disabled"
    return STATUS_STYLE.get(key, STATUS_STYLE["waiting"])


def layout_row(rect: QRect, name: str, priority: int, status: str, enabled: bool,
               title_font: QFont, pill_font: QFont) -> dict:
    """计算一行的排版（delegate 画、view 命中测试都必须用这一份）。

    布局（用户确认版）：

        左列：``[状态] [优先级] 任务名``
              ``下次执行: …``
        右列：``[执行]``（竖居中，固定宽度）
    """
    pill_text, _color, _bg = pill_color_for(status, enabled)
    title_metrics = QFontMetrics(title_font)
    prefix = f"[{priority}] "
    prefix_w = title_metrics.horizontalAdvance(prefix)
    pill_w = max(px(48), QFontMetrics(pill_font).horizontalAdvance(pill_text) + px(16))

    x_text = rect.left() + BAR_W + px(10)
    y_title = rect.top() + px(8)
    pill_rect = QRect(x_text, y_title + (px(22) - PILL_H) // 2, pill_w, PILL_H)

    # 右侧按钮固定（竖居中），左列的名字按剩余宽度 elide
    button = QRect(rect.right() - RUN_W - px(10), rect.center().y() - RUN_H // 2,
                   RUN_W, RUN_H)
    name_left = pill_rect.right() + px(8)
    room = max(px(24), button.left() - BUTTON_GAP - (name_left + prefix_w))
    shown = title_metrics.elidedText(name, Qt.TextElideMode.ElideRight, room)
    name_w = title_metrics.horizontalAdvance(shown)

    prefix_rect = QRect(name_left, y_title, prefix_w, px(22))
    name_rect = QRect(name_left + prefix_w, y_title, name_w, px(22))
    return {
        "prefix": prefix, "prefix_rect": prefix_rect,
        "name_rect": name_rect, "shown": shown,
        "pill_rect": pill_rect, "pill_text": pill_text,
        "button_rect": button,
        # 第二行横跨整个左列（从状态 pill 左沿到按钮左侧）
        "meta_rect": QRect(x_text, rect.top() + px(36),
                           max(px(80), button.left() - BUTTON_GAP - x_text), px(18)),
    }


@dataclass
class TaskRow:
    name: str
    group: str = "每日"
    priority: int = 0
    status: str = "waiting"      # running / ready / waiting / failed / disabled
    next_run: str = "—"          # "2026-12-06 05:01:00" 或 "—"
    enabled: bool = True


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
        self.hover_run = -1          # 鼠标是否停在"立即执行"上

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
        painter.setPen(QPen(QColor("#ffffff")))
        painter.drawText(pill, int(Qt.AlignmentFlag.AlignCenter), geometry["pill_text"])

        # ---- 副行：下次执行 ----
        meta_font = QFont(option.font)
        meta_font.setPixelSize(px(13))
        painter.setFont(meta_font)
        painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
        next_run = str(index.data(NEXT_ROLE) or "—")
        meta_rect = geometry["meta_rect"]
        painter.drawText(meta_rect,
                         int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                         painter.fontMetrics().elidedText(
                             f"下次执行: {next_run}", Qt.TextElideMode.ElideRight,
                             meta_rect.width()))

        # ---- 右侧：执行（固定右列）----
        button = geometry["button_rect"]
        hot = self.hover_run == index.row()
        painter.setBrush(QColor(COLORS["primary"] if hot else COLORS["card_bg"]))
        painter.setPen(QPen(QColor(COLORS["primary"]), 1))
        painter.drawRoundedRect(button, px(6), px(6))
        btn_font = QFont(option.font)
        btn_font.setPixelSize(px(12))
        btn_font.setBold(True)
        painter.setFont(btn_font)
        painter.setPen(QPen(QColor("#ffffff" if hot else COLORS["primary"])))
        painter.drawText(button, int(Qt.AlignmentFlag.AlignCenter), "执行")
        painter.restore()


class TaskList(QListView):
    """任务队列视图：每行右侧常驻「执行」，右键菜单也保留执行入口。"""

    execute_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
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

    def _geometry(self, index):
        """用与 delegate 完全相同的字体/算法算这一行的排版（命中测试必须一致）。"""
        title_font = QFont(self.font())
        title_font.setPixelSize(px(15))
        title_font.setBold(True)
        pill_font = QFont(self.font())
        pill_font.setPixelSize(px(12))
        pill_font.setBold(True)
        return layout_row(
            self.visualRect(index), self._row_name(index),
            int(index.data(PRIORITY_ROLE) or 0),
            str(index.data(STATUS_ROLE) or "waiting"),
            bool(index.data(ENABLED_ROLE)), title_font, pill_font)

    def _in_run_button(self, index, pos) -> bool:
        return self._geometry(index)["button_rect"].contains(pos)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        index = self.indexAt(event.position().toPoint())
        if index.isValid() and self._in_run_button(index, event.position().toPoint()):
            self.execute_requested.emit(self._row_name(index))
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        index = self.indexAt(event.position().toPoint())
        delegate = self._delegate()
        hot = -1
        if index.isValid() and self._in_run_button(index, event.position().toPoint()):
            hot = index.row()
        if hot != delegate.hover_run:
            delegate.hover_run = hot
            self.viewport().update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        delegate = self._delegate()
        if delegate.hover_run != -1:
            delegate.hover_run = -1
            self.viewport().update()
        super().leaveEvent(event)

    def _show_menu(self, pos) -> None:
        index = self.indexAt(pos)
        if not index.isValid():
            return
        menu = QMenu(self)
        act_run = menu.addAction("执行")
        chosen = menu.exec(self.viewport().mapToGlobal(pos))
        if chosen is act_run:
            self.execute_requested.emit(self._row_name(index))


def demo_tasks() -> list[TaskRow]:
    """演示数据（真实数据来自 ``scheduler.snapshot``）。"""
    return [
        TaskRow("每日分享", "每日", 1, "running", "2026-12-06 05:01:00"),
        TaskRow("金币招财", "每日", 2, "ready", "2026-12-06 05:01:00"),
        TaskRow("任务集会所", "每日", 3, "waiting", "2026-12-06 07:30:00"),
        TaskRow("秘境探险", "每日", 4, "waiting", "2026-12-06 05:01:00"),
        TaskRow("叛忍来袭", "活动", 5, "waiting", "2026-12-09 21:00:00"),
        TaskRow("要塞争夺战", "活动", 6, "failed", "—"),
        TaskRow("天地战场", "活动", 7, "waiting", "2026-12-09 21:00:00"),
        TaskRow("每周胜场", "每周", 8, "disabled", "—", enabled=False),
        TaskRow("赛季胜场", "每周", 9, "waiting", "2026-12-07 05:01:00"),
    ]
