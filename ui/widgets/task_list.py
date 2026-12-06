# -*- coding: utf-8 -*-
"""任务队列：卡片式行（``QListView`` + 自绘 delegate，零额外内存）。

和"日志流"同一套思路：不堆 widget，一行一个 delegate 绘制。
行内布局（高 56）：

    ┌────────────────────────────────────────────────────────────┐
    │ 任务名（15px 粗）                            [执行中] [立即执行] │
    │ 优先级 001 · 下次 05:01                                       │
    └────────────────────────────────────────────────────────────┘

* 状态 pill 与日志的级别色块同一套配色；
* 悬停时右侧浮现"立即执行"按钮（**画出来的**，不是真控件 → 不占内存）；
* 点击该按钮 → ``execute_requested(task_name)``，由页面接调度器接口。
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QAbstractListModel, QModelIndex, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QListView, QMenu, QStyle, QStyledItemDelegate, QWidget,
)

from ui.resources.theme import COLORS

NAME_ROLE = Qt.ItemDataRole.UserRole + 1
STATUS_ROLE = Qt.ItemDataRole.UserRole + 2
PRIORITY_ROLE = Qt.ItemDataRole.UserRole + 3
NEXT_ROLE = Qt.ItemDataRole.UserRole + 4
ENABLED_ROLE = Qt.ItemDataRole.UserRole + 5

ROW_H = 56
PILL_W = 58
PILL_H = 20
RUN_W = 76
RUN_H = 26

#: 状态 → (文案, 文字色, 底色)
STATUS_STYLE = {
    "running": ("执行中", COLORS["primary"], COLORS["primary_bg"]),
    "ready": ("就绪", COLORS["success"], COLORS["success_bg"]),
    "waiting": ("等待", COLORS["text_tertiary"], COLORS["surface_alt"]),
    "failed": ("失败", COLORS["danger"], COLORS["danger_bg"]),
    "disabled": ("已禁用", COLORS["text_tertiary"], COLORS["surface_alt"]),
}


@dataclass
class TaskRow:
    name: str
    group: str = "每日"
    priority: int = 0
    status: str = "waiting"      # running / ready / waiting / failed / disabled
    next_run: str = "—"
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
    return QRect(rect.right() - PILL_W - 14, rect.center().y() - PILL_H // 2,
                 PILL_W, PILL_H)


def _run_rect(rect: QRect) -> QRect:
    pill = _pill_rect(rect)
    return QRect(pill.left() - RUN_W - 8, rect.center().y() - RUN_H // 2, RUN_W, RUN_H)


class TaskDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(0, ROW_H)

    def paint(self, painter: QPainter, option, index) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = option.rect
        row = index.data(Qt.ItemDataRole.DisplayRole)
        enabled = bool(index.data(ENABLED_ROLE))
        status = str(index.data(STATUS_ROLE) or "waiting")
        if not enabled:
            status = "disabled"

        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        # 行背景：白底 + 悬停浅灰 + 选中浅蓝（无网格线、无斑马纹）
        painter.fillRect(rect, QColor(COLORS["primary_bg"] if selected else
                                      (COLORS["surface"] if hovered else COLORS["card_bg"])))
        painter.setPen(QPen(QColor(COLORS["border"])))
        painter.drawLine(rect.left() + 12, rect.bottom(), rect.right() - 12, rect.bottom())

        # 任务名
        name_font = QFont(option.font)
        name_font.setPixelSize(15)
        name_font.setBold(True)
        painter.setFont(name_font)
        painter.setPen(QPen(QColor(COLORS["text"] if enabled else COLORS["text_tertiary"])))
        name_rect = QRect(rect.left() + 14, rect.top() + 8, rect.width() - 200, 22)
        painter.drawText(name_rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                         str(row))

        # 第二行：优先级 + 下次执行
        meta_font = QFont(option.font)
        meta_font.setPixelSize(13)
        painter.setFont(meta_font)
        painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
        priority = int(index.data(PRIORITY_ROLE) or 0)
        nxt = str(index.data(NEXT_ROLE) or "—")
        meta = f"优先级 {priority:03d} · 下次执行 {nxt}"
        meta_rect = QRect(rect.left() + 14, rect.top() + 30, rect.width() - 220, 20)
        painter.drawText(meta_rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                         meta)

        # 状态 pill
        text, fg, bg = STATUS_STYLE.get(status, STATUS_STYLE["waiting"])
        pill = _pill_rect(rect)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(bg))
        painter.drawRoundedRect(pill, PILL_H / 2, PILL_H / 2)
        pill_font = QFont(option.font)
        pill_font.setPixelSize(12)
        painter.setFont(pill_font)
        painter.setPen(QPen(QColor(fg)))
        painter.drawText(pill, int(Qt.AlignmentFlag.AlignCenter), text)

        # 悬停时浮现"立即执行"（画出来的按钮，不占额外内存）
        if hovered and enabled:
            run = _run_rect(rect)
            painter.setPen(QPen(QColor(COLORS["primary"])))
            painter.setBrush(QColor(COLORS["primary"]))
            painter.drawRoundedRect(run, 4, 4)
            run_font = QFont(option.font)
            run_font.setPixelSize(12)
            painter.setFont(run_font)
            painter.setPen(QPen(QColor("#ffffff")))
            painter.drawText(run, int(Qt.AlignmentFlag.AlignCenter), "立即执行")
        painter.restore()


class TaskList(QListView):
    """任务队列视图：悬停高亮 + 画出来的"立即执行"点击区。"""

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

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            index = self.indexAt(event.position().toPoint())
            if index.isValid() and bool(index.data(ENABLED_ROLE)):
                rect = self.visualRect(index)
                if _run_rect(rect).contains(event.position().toPoint()):
                    self.execute_requested.emit(str(index.data(Qt.ItemDataRole.DisplayRole)))
                    return
        super().mouseReleaseEvent(event)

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
        TaskRow("每日分享", "每日", 1, "running", "—"),
        TaskRow("金币招财", "每日", 2, "ready", "05:01"),
        TaskRow("任务集会所", "每日", 3, "waiting", "07:30"),
        TaskRow("秘境探险", "每日", 4, "waiting", "—"),
        TaskRow("叛忍来袭", "活动", 5, "waiting", "21:00"),
        TaskRow("要塞争夺战", "活动", 6, "failed", "—"),
        TaskRow("天地战场", "活动", 7, "waiting", "21:00"),
        TaskRow("每周胜场", "每周", 8, "disabled", "—", enabled=False),
        TaskRow("赛季胜场", "每周", 9, "waiting", "周一 05:01"),
    ]
