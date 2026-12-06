# -*- coding: utf-8 -*-
"""任务队列：卡片式行（``QListView`` + 自绘 delegate，零额外内存）。

样式对齐**原 Vue 前端的任务列表**（`frontend/src/views/Dashboard.vue`）：

* 主行是 ``[001] 每日分享``（优先级放方括号里，不再塞副标题）；
* 副行是 ``下次执行 2026-12-04 13:25:47``（**带日期**）；
* 状态用**彩色 pill + 整行左侧色条 + 淡背景**区分：
  执行中=绿 `#52c41a`（行底 `#f6ffee`）、就绪=黄 `#faad14`（`#fffbe6`）、
  等待=灰 `#bbb`、失败=红、已禁用=浅灰；
* **没有**悬停浮现的"立即执行"按钮（原前端也是右键菜单），点击行只做选中；
* 行高/字号/间距全部走 ``theme.px()``，跟全局 1.5× 缩放一起放大。

列表本身由 ``DetailPage`` 限定宽度区间（固定宽度观感，不随窗口拉伸变形）。
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QAbstractListModel, QModelIndex, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QListView, QMenu, QStyle, QStyledItemDelegate, QWidget,
)

from ui.resources.theme import COLORS, px

NAME_ROLE = Qt.ItemDataRole.UserRole + 1
STATUS_ROLE = Qt.ItemDataRole.UserRole + 2
PRIORITY_ROLE = Qt.ItemDataRole.UserRole + 3
NEXT_ROLE = Qt.ItemDataRole.UserRole + 4
ENABLED_ROLE = Qt.ItemDataRole.UserRole + 5

ROW_H = px(58)
PILL_W = px(58)
PILL_H = px(22)
BAR_W = px(3)

#: 状态 → (pill 文案, pill 底色, 整行底色)
STATUS_STYLE = {
    "running": ("执行中", "#52c41a", "#f6ffee"),
    "ready": ("就绪", "#faad14", "#fffbe6"),
    "waiting": ("等待", "#bbbbbb", ""),
    "failed": ("失败", COLORS["danger"], COLORS["danger_bg"]),
    "disabled": ("已禁用", "#d9d9d9", ""),
}


@dataclass
class TaskRow:
    name: str
    group: str = "每日"
    priority: int = 0
    status: str = "waiting"      # running / ready / waiting / failed / disabled
    next_run: str = "—"          # "2026-12-04 13:25:47" 或 "—"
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


def _pill_rect(rect: QRect) -> QRect:
    return QRect(rect.right() - PILL_W - px(14), rect.center().y() - PILL_H // 2,
                 PILL_W, PILL_H)


class TaskDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(0, ROW_H)

    def paint(self, painter: QPainter, option, index) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = option.rect
        enabled = bool(index.data(ENABLED_ROLE))
        status = str(index.data(STATUS_ROLE) or "waiting")
        if not enabled:
            status = "disabled"
        pill_text, pill_color, row_bg = STATUS_STYLE.get(status, STATUS_STYLE["waiting"])

        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        # 行底：状态淡背景 → 悬停灰 → 选中浅蓝（原前端就是状态色打底）
        bg = QColor(COLORS["primary_bg"]) if selected else (
            QColor(COLORS["surface"]) if hovered else QColor(row_bg or COLORS["card_bg"]))
        painter.fillRect(rect, bg)

        # 左侧状态色条
        painter.fillRect(QRect(rect.left(), rect.top(), BAR_W, rect.height()),
                         QColor(pill_color))

        x_text = rect.left() + BAR_W + px(12)
        right_limit = rect.right() - PILL_W - px(22)

        # 主行：[001] 任务名
        title_font = QFont(painter.font())
        title_font.setPixelSize(px(15))
        title_font.setBold(True)
        painter.setFont(title_font)
        priority = int(index.data(PRIORITY_ROLE) or 0)
        prefix = f"[{priority:03d}] "
        prefix_width = painter.fontMetrics().horizontalAdvance(prefix)
        painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
        title_rect = QRect(x_text, rect.top() + px(8), right_limit - x_text, px(22))
        painter.drawText(title_rect,
                         int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                         prefix)

        name = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        painter.setPen(QPen(QColor(COLORS["text"] if enabled else COLORS["text_tertiary"])))
        name_rect = QRect(x_text + prefix_width, title_rect.top(),
                          max(0, right_limit - x_text - prefix_width), px(22))
        painter.drawText(name_rect,
                         int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                         painter.fontMetrics().elidedText(
                             name, Qt.TextElideMode.ElideRight, name_rect.width()))

        # 副行：下次执行（带日期）
        meta_font = QFont(painter.font())
        meta_font.setPixelSize(px(13))
        meta_font.setBold(False)
        painter.setFont(meta_font)
        painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
        next_run = str(index.data(NEXT_ROLE) or "—")
        meta = f"下次执行 {next_run}"
        meta_rect = QRect(x_text, rect.top() + px(32), right_limit - x_text, px(18))
        painter.drawText(meta_rect,
                         int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                         painter.fontMetrics().elidedText(
                             meta, Qt.TextElideMode.ElideRight, meta_rect.width()))

        # 状态 pill（原前端 Tag：实心色 + 白字）
        pill = _pill_rect(rect)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(pill_color))
        painter.drawRoundedRect(pill, px(6), px(6))
        pill_font = QFont(painter.font())
        pill_font.setPixelSize(px(12))
        pill_font.setBold(True)
        painter.setFont(pill_font)
        painter.setPen(QPen(QColor("#ffffff")))
        painter.drawText(pill, int(Qt.AlignmentFlag.AlignCenter), pill_text)
        painter.restore()


class TaskList(QListView):
    """任务队列视图：右键菜单（立即执行 / 启用·禁用），不带悬停按钮。"""

    execute_requested = Signal(str)
    toggle_requested = Signal(str, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setUniformItemSizes(True)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setFrameShape(QListView.Shape.NoFrame)
        self.setItemDelegate(TaskDelegate(self))   # 卡片式行的关键
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)

    def _show_menu(self, pos) -> None:
        index = self.indexAt(pos)
        if not index.isValid():
            return
        name = str(index.data(Qt.ItemDataRole.DisplayRole))
        enabled = bool(index.data(ENABLED_ROLE))
        menu = QMenu(self)
        act_run = menu.addAction("立即执行")
        act_toggle = menu.addAction("禁用" if enabled else "启用")
        chosen = menu.exec(self.viewport().mapToGlobal(pos))
        if chosen is act_run:
            self.execute_requested.emit(name)
        elif chosen is act_toggle:
            self.toggle_requested.emit(name, not enabled)


def demo_tasks() -> list[TaskRow]:
    """M3 前的假数据（真实数据来自 ``scheduler.snapshot``）。"""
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
