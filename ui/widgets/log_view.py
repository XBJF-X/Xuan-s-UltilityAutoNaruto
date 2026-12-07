# -*- coding: utf-8 -*-
"""现代日志流：``QAbstractListModel`` + 自绘 delegate（零额外内存）。

设计要点（M4.4 按用户反馈调整）：

* **标题与过滤项同一行**：``LogView(title="主程序日志")`` 时标题画在过滤条左侧，
  不再单独占一行（二级页的「实时日志」同理）；
* 「跟随最新」改叫 **自动滚动**；清空按钮是**正方形、图标居中**；
* 日志字号比正文小一号（px(13)），级别色块加宽以容下 ``WARNING``；
* 单行放不下的日志**点一下就地展开**（最多 3 行，再点收起）；
* 右键菜单支持 **复制选中（多选）** / 复制本条 / 复制全部。

为什么不用 QTextBrowser / QML：见 docs/ui-qt-full-rewrite-plan.md 的选型（内存）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel, QModelIndex, QRect, QSize, QSortFilterProxyModel, Qt, Signal,
)
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QLabel, QLineEdit, QListView, QMenu,
    QPushButton, QSizePolicy, QStyle, QStyledItemDelegate, QVBoxLayout, QWidget,
)

from ui.resources import icons
from ui.resources.theme import COLORS, px

TIME_ROLE = Qt.ItemDataRole.UserRole + 1
LEVEL_ROLE = Qt.ItemDataRole.UserRole + 2
MESSAGE_ROLE = Qt.ItemDataRole.UserRole + 3
CONFIG_ROLE = Qt.ItemDataRole.UserRole + 4

ROW_H = px(26)
EXPAND_H = px(26 * 3)          # 展开后最多 3 行
CHIP_W = px(20)                # 单字母圆形徽标（D/I/W/E），把宽度让给正文
CHIP_H = px(18)
TIME_W = px(54)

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
    ts: float = 0.0
    config_id: str = ""

    @property
    def clock(self) -> str:
        return time.strftime("%H:%M:%S", time.localtime(self.ts or time.time()))


class LogModel(QAbstractListModel):
    """环形缓冲：超过 ``max_rows`` 丢最早的。"""

    def __init__(self, max_rows: int = 800, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows: list[LogRow] = []
        self._max_rows = max_rows

    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return f"{row.clock} [{normalize_level(row.level)}] {row.message}"
        if role == TIME_ROLE:
            return row.clock
        if role == LEVEL_ROLE:
            return normalize_level(row.level)
        if role == MESSAGE_ROLE:
            return row.message
        if role == CONFIG_ROLE:
            return row.config_id
        return None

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
        if self._levels and model.data(idx, LEVEL_ROLE) not in self._levels:
            return False
        if self._text:
            message = str(model.data(idx, MESSAGE_ROLE) or "").lower()
            if self._text not in message:
                return False
        return True


class LogDelegate(QStyledItemDelegate):
    """单行绘制；放不下的日志点一下展开成 3 行。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.expanded: set[int] = set()
        self.elided: set[int] = set()

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(0, EXPAND_H if index.row() in self.expanded else ROW_H)

    def paint(self, painter: QPainter, option, index) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = option.rect
        row = index.row()
        expanded = row in self.expanded
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        if selected:
            painter.fillRect(rect, QColor(COLORS["primary_bg"]))
        elif hovered:
            painter.fillRect(rect, QColor(COLORS["surface"]))

        time_text = str(index.data(TIME_ROLE) or "")
        level = normalize_level(str(index.data(LEVEL_ROLE) or "INFO"))
        message = str(index.data(MESSAGE_ROLE) or "")

        # 时间戳 + 级别色块（展开时也贴在第一行顶部）
        line_center = rect.top() + ROW_H // 2
        time_font = QFont(option.font)
        time_font.setPixelSize(px(11))
        painter.setFont(time_font)
        painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
        time_rect = QRect(rect.left() + px(6), rect.top(), TIME_W, ROW_H)
        painter.drawText(time_rect, int(Qt.AlignmentFlag.AlignVCenter), time_text)

        fg, bg = LEVEL_STYLE.get(level, LEVEL_STYLE["INFO"])
        chip = QRect(time_rect.right() + px(2), line_center - CHIP_H // 2, CHIP_W, CHIP_H)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(fg))       # 实心圆 + 白字：宽度最小、区分度最高
        painter.drawRoundedRect(chip, CHIP_H / 2, CHIP_H / 2)
        level_font = QFont(option.font)
        level_font.setPixelSize(px(10))
        level_font.setBold(True)
        painter.setFont(level_font)
        painter.setPen(QPen(QColor("#ffffff")))
        painter.drawText(chip, int(Qt.AlignmentFlag.AlignCenter), level[0])

        msg_font = QFont(option.font)
        msg_font.setPixelSize(px(13))
        painter.setFont(msg_font)
        color = COLORS["danger"] if level == "ERROR" else COLORS["text"]
        painter.setPen(QPen(QColor(color)))
        msg_left = chip.right() + px(4)
        width = max(0, rect.right() - msg_left - px(8))

        if expanded:
            body = QRect(msg_left, rect.top() + px(3), width, rect.height() - px(6))
            painter.drawText(body, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
                                       | Qt.TextFlag.TextWordWrap), message)
            self.elided.discard(row)
        else:
            metrics = painter.fontMetrics()
            shown = metrics.elidedText(message, Qt.TextElideMode.ElideRight, width)
            if shown != message:
                self.elided.add(row)
            else:
                self.elided.discard(row)
            painter.drawText(QRect(msg_left, rect.top(), width, ROW_H),
                             int(Qt.AlignmentFlag.AlignVCenter), shown)
        painter.restore()


class _LogListView(QListView):
    """日志列表：滚轮 3 行/格；点被省略的行就地展开/收起。

    ``user_scrolled`` 只在**用户主动滚动**（滚轮 / 拖滚动条）时发出——
    程序自动滚动（追加日志）绝不能触发它，否则"自动滚动"会被自己关掉。
    """

    user_scrolled = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(ROW_H)
        self._press_pos = None
        self._press_mods = Qt.KeyboardModifier.NoModifier

    def wheelEvent(self, event) -> None:  # noqa: N802
        bar = self.verticalScrollBar()
        before = bar.value()
        angle = event.angleDelta().y()
        pixel = event.pixelDelta().y()
        if angle:
            bar.setValue(before - int(round(angle / 120.0 * ROW_H * 3)))
        elif pixel:
            bar.setValue(before - pixel)
        else:
            super().wheelEvent(event)
            return
        event.accept()
        # 只有**真的往上翻了**才算"用户想看历史"。
        # 旧实现只要滚轮事件就发 user_scrolled：鼠标扫过日志区、或已经在底部还往下滚，
        # 都会把"自动滚动"关掉（用户反馈：一进二级页自动滚动就没了）。
        if bar.value() < before:
            self.user_scrolled.emit()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.RightButton:
            # 右键只把"当前项"移过去，**不清空已有多选**（否则右键菜单前选择就没了）
            index = self.indexAt(event.position().toPoint())
            if index.isValid() and not self.selectionModel().isSelected(index):
                self.setCurrentIndex(index)
            event.accept()
            return
        self._press_pos = event.position().toPoint()
        self._press_mods = event.modifiers()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        pos = event.position().toPoint()
        index = self.indexAt(pos)
        delegate = self.itemDelegate()
        # 只有"干净的一次左键点击"才展开/收起：
        # 拖动选择、Ctrl/Shift 多选、右键都不触发展开（用户反馈）
        clean = (event.button() == Qt.MouseButton.LeftButton
                 and self._press_pos is not None
                 and (pos - self._press_pos).manhattanLength() <= 4
                 and not (self._press_mods & (Qt.KeyboardModifier.ControlModifier
                                              | Qt.KeyboardModifier.ShiftModifier)))
        if (clean and index.isValid() and isinstance(delegate, LogDelegate)
                and index.row() in delegate.elided | delegate.expanded):
            row = index.row()
            if row in delegate.expanded:
                delegate.expanded.discard(row)
            else:
                delegate.expanded.add(row)
            self.scheduleDelayedItemsLayout()
            self.viewport().update()
        super().mouseReleaseEvent(event)


class LogView(QWidget):
    """日志面板 = 过滤条（可带标题）+ 日志流 + 空态。"""

    def __init__(self, parent: QWidget | None = None, max_rows: int = 800,
                 title: str = "") -> None:
        super().__init__(parent)
        self.model = LogModel(max_rows, self)
        self.proxy = LogFilterProxy(self)
        self.proxy.setSourceModel(self.model)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(px(6))

        # ---- 过滤条（标题 + 级别 + 搜索 + 自动滚动 + 清空，同一行）----
        bar = QHBoxLayout()
        bar.setSpacing(px(4))
        self.title_label = QLabel(title)
        self.title_label.setProperty("role", "section")
        if title:
            bar.addWidget(self.title_label)
        self._chips: dict[str, QPushButton] = {}
        for level in LEVEL_ORDER:
            # 单字母 chip（D/I/W/E），完整级别放 tooltip —— 省宽度，窗口能更窄
            chip = QPushButton(level[0])
            chip.setCheckable(True)
            chip.setProperty("variant", "chipmini")
            chip.setToolTip(level.capitalize())
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.toggled.connect(self._apply_filter)
            bar.addWidget(chip)
            self._chips[level] = chip
        bar.addStretch(1)

        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索日志…")
        self.search.setMinimumWidth(px(56))
        self.search.setMaximumWidth(px(140))
        self.search.textChanged.connect(self._apply_filter)
        bar.addWidget(self.search)

        self.follow_btn = QPushButton("自动滚动")
        self.follow_btn.setCheckable(True)
        self.follow_btn.setChecked(True)
        self.follow_btn.setProperty("variant", "chip")
        self.follow_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.follow_btn.toggled.connect(self._on_follow_toggled)
        bar.addWidget(self.follow_btn)

        # 可选的额外开关槽（二级页在这里放「调试模式 / 保存截图」）
        self._extra_box = QWidget()
        self._extra_layout = QHBoxLayout(self._extra_box)
        self._extra_layout.setContentsMargins(0, 0, 0, 0)
        self._extra_layout.setSpacing(px(6))
        bar.addWidget(self._extra_box)

        # 正方形 + 图标居中（QSS 里去掉 padding，否则图标会偏）
        self.clear_btn = QPushButton()
        self.clear_btn.setProperty("variant", "square")
        self.clear_btn.setToolTip("清空面板（不影响日志文件）")
        self.clear_btn.setFixedSize(px(24), px(24))
        self.clear_btn.setIcon(icons.icon("DeleteOutlined", COLORS["text_secondary"], px(15)))
        self.clear_btn.setIconSize(QSize(px(15), px(15)))
        self.clear_btn.clicked.connect(self.clear)
        bar.addWidget(self.clear_btn)
        root.addLayout(bar)

        # ---- 列表 / 空态 ----
        self.view = _LogListView()
        self.view.setModel(self.proxy)
        self.view.setItemDelegate(LogDelegate(self.view))
        self.view.setUniformItemSizes(False)      # 展开行需要不同行高
        self.view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.view.setMouseTracking(True)
        self.view.setFrameShape(QListView.Shape.NoFrame)
        self.view.setWordWrap(False)
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._show_menu)
        # 只有"用户主动往上翻"才取消自动滚动（程序追加日志导致的 valueChanged 不算）
        self.view.user_scrolled.connect(self._on_user_scrolled)
        # 拖滚动条：只有拖离底部才取消（拖到底部反而应该恢复）
        self.view.verticalScrollBar().sliderMoved.connect(self._on_slider_moved)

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
    def set_extra_widgets(self, items: list) -> None:
        """在「自动滚动」右侧插入额外控件：``[(文案, widget), ...]``。

        **只在构造后调用一次**（重复调用会把已有控件 reparent，导致它们变成独立窗口）。
        """
        if self._extra_layout.count():
            return
        for label, widget in items:
            text = QLabel(label)
            text.setProperty("role", "tertiary")
            text.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            self._extra_layout.addWidget(text)
            self._extra_layout.addWidget(widget)

    def append(self, level: str, message: str, ts: float = 0.0,
               config_id: str = "") -> None:
        self.model.append(LogRow(level, message, ts, config_id))
        self._update_empty()
        if self.follow_btn.isChecked():
            self._scroll_to_bottom()

    def append_many(self, rows: list[LogRow]) -> None:
        self.model.extend(rows)
        self._update_empty()
        if self.follow_btn.isChecked():
            self._scroll_to_bottom()

    def clear(self) -> None:
        self.model.clear()
        delegate = self.view.itemDelegate()
        if isinstance(delegate, LogDelegate):
            delegate.expanded.clear()
            delegate.elided.clear()
        self._update_empty()

    def reset_follow(self) -> None:
        """恢复「自动滚动」为勾选并滚到底部（每次进入二级页调用）。"""
        self.follow_btn.setChecked(True)
        self._scroll_to_bottom()

    # ---- 内部 ----
    def _scroll_to_bottom(self) -> None:
        """程序滚动。**不会**触发 user_scrolled / sliderMoved，所以不会被误判成用户上翻。"""
        self.view.scrollToBottom()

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
            self._scroll_to_bottom()

    def _on_follow_toggled(self, on: bool) -> None:
        if on:
            self._scroll_to_bottom()

    def _on_user_scrolled(self) -> None:
        """用户主动**往上翻** → 取消自动滚动（程序滚动不会走到这里）。"""
        if self.follow_btn.isChecked():
            self.follow_btn.setChecked(False)

    def _on_slider_moved(self, value: int) -> None:
        """拖动滚动条：拖离底部才取消；拖回底部则恢复跟随。"""
        bar = self.view.verticalScrollBar()
        at_bottom = value >= bar.maximum() - 2
        if at_bottom:
            if not self.follow_btn.isChecked():
                self.follow_btn.setChecked(True)
        elif self.follow_btn.isChecked():
            self.follow_btn.setChecked(False)

    def selected_text(self) -> str:
        indexes = sorted(self.view.selectionModel().selectedIndexes(),
                         key=lambda i: i.row())
        return "\n".join(str(i.data(Qt.ItemDataRole.DisplayRole)) for i in indexes)

    def _show_menu(self, pos) -> None:
        from PySide6.QtWidgets import QApplication

        menu = QMenu(self)
        idx = self.view.indexAt(pos)
        selected = self.selected_text()
        count = len(self.view.selectionModel().selectedIndexes())
        act_selected = menu.addAction(f"复制选中（{count} 条）" if count > 1 else "复制选中")
        act_selected.setEnabled(bool(selected))
        act_copy = menu.addAction(
            icons.icon("ContentCopyOutlined", COLORS["text_secondary"], px(14)), "复制本条")
        act_copy.setEnabled(idx.isValid())
        act_all = menu.addAction("复制全部")
        act_clear = menu.addAction("清空面板")
        chosen = menu.exec(self.view.viewport().mapToGlobal(pos))
        if chosen is act_selected:
            QApplication.clipboard().setText(selected)
        elif chosen is act_copy and idx.isValid():
            QApplication.clipboard().setText(str(idx.data(Qt.ItemDataRole.DisplayRole)))
        elif chosen is act_all:
            QApplication.clipboard().setText(self.model.plain_text())
        elif chosen is act_clear:
            self.clear()
