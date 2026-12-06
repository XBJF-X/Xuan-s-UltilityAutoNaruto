# -*- coding: utf-8 -*-
"""现代日志流：``QAbstractListModel`` + 自绘 delegate（零额外内存）。

为什么不用 QTextBrowser / QML（见 docs/ui-qt-full-rewrite-plan.md 的选型）：
* 富文本每条是一个 ``QTextBlock``，1000 行 +8~20MB 且随文档线性增长；
* QML 要恢复 Qt6Qml/Quick（安装包 +25~30MB、进程 +30~60MB）；
* 每行一个 QWidget 更极端（50~200KB/行）。

本实现的成本只跟"模型里的行对象"有关：环形缓冲封顶 800 行，视图只绘制**可视行**，
delegate 自己画时间戳 / 级别色块 / 消息，所以既有现代观感又不吃内存。

滚轮：子类 ``_LogListView`` 里按"3 行/格"直接推进滚动条。
（历史 bug：以前用 ``QPropertyAnimation`` + ``view.wheelEvent = ...`` 猴补丁，
实测滚轮几乎不动、只能拖滚动块。）
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel, QModelIndex, QRect, QSize, QSortFilterProxyModel, Qt,
)
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QLabel, QLineEdit, QListView, QMenu,
    QPushButton, QStyle, QStyledItemDelegate, QVBoxLayout, QWidget,
)

from ui.resources import icons
from ui.resources.theme import COLORS, px

TIME_ROLE = Qt.ItemDataRole.UserRole + 1
LEVEL_ROLE = Qt.ItemDataRole.UserRole + 2
MESSAGE_ROLE = Qt.ItemDataRole.UserRole + 3
CONFIG_ROLE = Qt.ItemDataRole.UserRole + 4

ROW_H = px(28)
CHIP_W = px(50)
CHIP_H = px(18)
TIME_W = px(64)

#: 级别 → (文字色, 底色)
LEVEL_STYLE = {
    "DEBUG": (COLORS["text_tertiary"], COLORS["surface_alt"]),
    "INFO": (COLORS["success"], COLORS["success_bg"]),
    "WARNING": (COLORS["warning"], COLORS["warning_bg"]),
    "ERROR": (COLORS["danger"], COLORS["danger_bg"]),
    "CRITICAL": (COLORS["danger"], COLORS["danger_bg"]),
}
LEVEL_ORDER = ["DEBUG", "INFO", "WARNING", "ERROR"]


def normalize_level(level: str) -> str:
    level = (level or "").upper()
    if level.startswith("WARN"):
        return "WARNING"
    if level.startswith("ERR") or level.startswith("CRIT"):
        return "ERROR"
    if level.startswith("DEBUG"):
        return "DEBUG"
    return "INFO"


@dataclass
class LogRow:
    level: str
    message: str
    ts: float = 0.0          # 秒级时间戳（0 = 用到达时间）
    config_id: str = ""

    @property
    def clock(self) -> str:
        ts = self.ts or time.time()
        return time.strftime("%H:%M:%S", time.localtime(ts))


class LogModel(QAbstractListModel):
    """环形缓冲：超过 ``max_rows`` 丢最早的（与后端日志节流策略对齐）。"""

    def __init__(self, max_rows: int = 800, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows: list[LogRow] = []
        self._max_rows = max_rows

    # ---- Qt 接口 ----
    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return f"{row.clock} [{row.level}] {row.message}"
        if role == TIME_ROLE:
            return row.clock
        if role == LEVEL_ROLE:
            return normalize_level(row.level)
        if role == MESSAGE_ROLE:
            return row.message
        if role == CONFIG_ROLE:
            return row.config_id
        return None

    # ---- 写入 ----
    def append(self, row: LogRow) -> None:
        if self._max_rows and len(self._rows) >= self._max_rows:
            drop = len(self._rows) - self._max_rows + 1
            self.beginRemoveRows(QModelIndex(), 0, drop - 1)
            del self._rows[:drop]
            self.endRemoveRows()
        pos = len(self._rows)
        self.beginInsertRows(QModelIndex(), pos, pos)
        self._rows.append(row)
        self.endInsertRows()

    def extend(self, rows: list[LogRow]) -> None:
        for row in rows:
            self.append(row)

    def clear(self) -> None:
        if not self._rows:
            return
        self.beginResetModel()
        self._rows.clear()
        self.endResetModel()

    def rows(self) -> list[LogRow]:
        return list(self._rows)

    def plain_text(self) -> str:
        return "\n".join(str(self.data(self.index(i, 0), Qt.ItemDataRole.DisplayRole))
                         for i in range(self.rowCount()))


class LogFilterProxy(QSortFilterProxyModel):
    """级别 + 关键字过滤（在模型层过滤，比 delegate 里逐行判断更省）。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._levels: set[str] = set()
        self._text = ""

    def set_levels(self, levels: set[str]) -> None:
        self._levels = {normalize_level(x) for x in levels}
        self.invalidateFilter()

    def set_text(self, text: str) -> None:
        self._text = (text or "").strip().lower()
        self.invalidateFilter()

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:  # noqa: N802
        model = self.sourceModel()
        idx = model.index(source_row, 0, source_parent)
        level = model.data(idx, LEVEL_ROLE)
        if self._levels and level not in self._levels:
            return False
        if self._text:
            message = str(model.data(idx, MESSAGE_ROLE) or "").lower()
            if self._text not in message:
                return False
        return True


class LogDelegate(QStyledItemDelegate):
    """单行绘制：时间戳 + 级别色块 + 消息（省略号）。"""

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(0, ROW_H)

    def paint(self, painter: QPainter, option, index) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = option.rect
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        if selected:
            painter.fillRect(rect, QColor(COLORS["primary_bg"]))
        elif hovered:
            painter.fillRect(rect, QColor(COLORS["surface"]))

        time_text = str(index.data(TIME_ROLE) or "")
        level = normalize_level(str(index.data(LEVEL_ROLE) or "INFO"))
        message = str(index.data(MESSAGE_ROLE) or "")

        # 时间戳（灰、小字）
        time_font = QFont(option.font)
        time_font.setPixelSize(px(12))
        painter.setFont(time_font)
        painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
        time_rect = QRect(rect.left() + px(10), rect.top(), TIME_W, rect.height())
        painter.drawText(time_rect, int(Qt.AlignmentFlag.AlignVCenter), time_text)

        # 级别色块
        fg, bg = LEVEL_STYLE.get(level, LEVEL_STYLE["INFO"])
        chip = QRect(time_rect.right() + px(4), rect.center().y() - CHIP_H // 2,
                     CHIP_W, CHIP_H)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(bg))
        painter.drawRoundedRect(chip, CHIP_H / 2, CHIP_H / 2)
        level_font = QFont(option.font)
        level_font.setPixelSize(px(11))
        level_font.setBold(True)
        painter.setFont(level_font)
        painter.setPen(QPen(QColor(fg)))
        painter.drawText(chip, int(Qt.AlignmentFlag.AlignCenter), level)

        # 消息（省略 + 悬停看全文）
        msg_font = QFont(option.font)
        msg_font.setPixelSize(px(14))
        painter.setFont(msg_font)
        color = COLORS["danger"] if level == "ERROR" else COLORS["text"]
        painter.setPen(QPen(QColor(color)))
        msg_rect = QRect(chip.right() + px(10), rect.top(),
                         max(0, rect.right() - chip.right() - px(16)), rect.height())
        metrics = painter.fontMetrics()
        painter.drawText(msg_rect, int(Qt.AlignmentFlag.AlignVCenter),
                         metrics.elidedText(message, Qt.TextElideMode.ElideRight,
                                            msg_rect.width()))
        painter.restore()


class _LogListView(QListView):
    """日志列表：自己处理滚轮（3 行/格，像素级）。

    历史 bug：以前把 ``view.wheelEvent`` 换成自定义方法并用 ``QPropertyAnimation``
    缓动，实测滚轮几乎不动、只能拖滚动条。现在改成子类重写 + 直接推进滚动条值。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(ROW_H)

    def wheelEvent(self, event) -> None:  # noqa: N802
        bar = self.verticalScrollBar()
        angle = event.angleDelta().y()
        pixel = event.pixelDelta().y()
        if angle:
            steps = angle / 120.0          # 一格滚轮 = 120
            bar.setValue(bar.value() - int(round(steps * ROW_H * 3)))
            event.accept()
            return
        if pixel:
            bar.setValue(bar.value() - pixel)
            event.accept()
            return
        super().wheelEvent(event)


class LogView(QWidget):
    """日志面板 = 过滤条 + 日志流 + 空态。"""

    def __init__(self, parent: QWidget | None = None, max_rows: int = 800) -> None:
        super().__init__(parent)
        self.model = LogModel(max_rows, self)
        self.proxy = LogFilterProxy(self)
        self.proxy.setSourceModel(self.model)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(px(6))

        # ---- 过滤条 ----
        bar = QHBoxLayout()
        bar.setSpacing(px(6))
        self._chips: dict[str, QPushButton] = {}
        for level in LEVEL_ORDER:
            chip = QPushButton(level.capitalize())
            chip.setCheckable(True)
            chip.setProperty("variant", "chip")
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.toggled.connect(self._apply_filter)
            bar.addWidget(chip)
            self._chips[level] = chip
        bar.addStretch(1)

        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索日志…")
        self.search.setFixedWidth(px(170))
        self.search.textChanged.connect(self._apply_filter)
        bar.addWidget(self.search)

        self.follow_btn = QPushButton("跟随最新")
        self.follow_btn.setCheckable(True)
        self.follow_btn.setChecked(True)
        self.follow_btn.setProperty("variant", "chip")
        self.follow_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.follow_btn.toggled.connect(self._on_follow_toggled)
        bar.addWidget(self.follow_btn)

        self.clear_btn = QPushButton(
            icons.icon("DeleteOutlined", COLORS["text_secondary"], px(14)), "")
        self.clear_btn.setProperty("variant", "text")
        self.clear_btn.setToolTip("清空面板（不影响日志文件）")
        self.clear_btn.setFixedSize(px(26), px(26))
        self.clear_btn.clicked.connect(self.clear)
        bar.addWidget(self.clear_btn)
        root.addLayout(bar)

        # ---- 列表 / 空态 ----
        self.view = _LogListView()
        self.view.setModel(self.proxy)
        self.view.setItemDelegate(LogDelegate(self.view))
        self.view.setUniformItemSizes(True)   # 行高固定 → 只布局可视区，快
        self.view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.view.setMouseTracking(True)      # 悬停高亮需要
        self.view.setFrameShape(QListView.Shape.NoFrame)
        self.view.setWordWrap(False)
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._show_menu)
        self.view.verticalScrollBar().valueChanged.connect(self._on_scrolled)

        self.empty = QLabel("暂无日志")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setProperty("role", "tertiary")

        holder = QWidget()
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 0, 0, 0)
        holder_layout.addWidget(self.view)
        holder_layout.addWidget(self.empty)
        root.addWidget(holder, 1)
        self._update_empty()

    # ---- 对外接口 ----
    def append(self, level: str, message: str, ts: float = 0.0,
               config_id: str = "") -> None:
        self.model.append(LogRow(level, message, ts, config_id))
        self._update_empty()
        if self.follow_btn.isChecked():
            self.view.scrollToBottom()

    def append_many(self, rows: list[LogRow]) -> None:
        self.model.extend(rows)
        self._update_empty()
        if self.follow_btn.isChecked():
            self.view.scrollToBottom()

    def clear(self) -> None:
        self.model.clear()
        self._update_empty()

    # ---- 内部 ----
    def _update_empty(self) -> None:
        has_rows = self.proxy.rowCount() > 0
        self.view.setVisible(has_rows)
        self.empty.setVisible(not has_rows)

    def _apply_filter(self) -> None:
        levels = {lv for lv, chip in self._chips.items() if chip.isChecked()}
        self.proxy.set_levels(levels)
        self.proxy.set_text(self.search.text())
        self._update_empty()
        if self.follow_btn.isChecked():
            self.view.scrollToBottom()

    def _on_follow_toggled(self, on: bool) -> None:
        if on:
            self.view.scrollToBottom()

    def _on_scrolled(self, value: int) -> None:
        """用户手动往上翻时自动取消跟随（和现代日志工具一致）。"""
        bar = self.view.verticalScrollBar()
        at_bottom = value >= bar.maximum() - 4
        if not at_bottom and self.follow_btn.isChecked():
            self.follow_btn.setChecked(False)

    def _show_menu(self, pos) -> None:
        from PySide6.QtWidgets import QApplication

        menu = QMenu(self)
        idx = self.view.indexAt(pos)
        act_copy = menu.addAction(
            icons.icon("ContentCopyOutlined", COLORS["text_secondary"], px(14)), "复制本条")
        act_copy.setEnabled(idx.isValid())
        act_all = menu.addAction("复制全部")
        act_clear = menu.addAction("清空面板")
        chosen = menu.exec(self.view.viewport().mapToGlobal(pos))
        if chosen is act_copy and idx.isValid():
            QApplication.clipboard().setText(str(idx.data(Qt.ItemDataRole.DisplayRole)))
        elif chosen is act_all:
            QApplication.clipboard().setText(self.model.plain_text())
        elif chosen is act_clear:
            self.clear()
