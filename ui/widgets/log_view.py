# -*- coding: utf-8 -*-
"""现代日志流：``QAbstractListModel`` + 自绘 delegate（零额外内存）。

设计要点（M4.4 按用户反馈调整）：

* **标题与过滤项同一行**：``LogView(title="主程序日志")`` 时标题画在过滤条左侧，
  不再单独占一行（二级页的「实时日志」同理）；
* 「跟随最新」改叫 **自动滚动**；清空按钮是**正方形、图标居中**；
* 日志字号比正文小一号（px(13)），级别色块加宽以容下 ``WARNING``；
* 单行放不下的日志**点一下就地展开**（最多 3 行，再点收起）；
* **连续重复行折叠成一行 `×N`**（点一下展开成原始 N 行，再点收起）——
  纯展示层，文件与缓存一律保持全量（`docs/v18-日志优化计划.md` §4）；
* 右键菜单支持 **复制选中（多选）** / 复制本条 / 复制全部（复制一律给展开后的原文）。

为什么不用 QTextBrowser / QML：见 docs/ui-qt-full-rewrite-plan.md 的选型（内存）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel, QAbstractProxyModel, QModelIndex, QRect, QSize, Qt, Signal,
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
#: 折叠行的重复次数（>1 时 delegate 画 `×N`）；展开态返回 1
FOLD_COUNT_ROLE = Qt.ItemDataRole.UserRole + 5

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


@dataclass
class _FoldGroup:
    """一组**连续完全相同**的日志行（折叠显示为一行 ``×N``）。"""

    first: int                      # 首行在源模型里的行号
    count: int
    key: tuple
    expanded: bool = False


class LogFoldProxy(QAbstractProxyModel):
    """等级/文本过滤 + **连续重复行折叠**（展示层，不碰文件与缓存）。

    设计（``docs/v18-日志优化计划.md`` §4）：

    * 折叠键 = ``(级别, 消息, 配置)`` —— 只合并**连续**完全相同的行，时序不乱；
    * 折叠行右侧画 ``×N``，点一下展开成 N 行（首末时间都能看到），再点收起；
    * 视图行 → 源行的映射由 ``_entries`` 维护，复制/选中都按**原文**给；
    * 追加是增量的（只有折叠计数变化时发 ``dataChanged``），不整表 reset，
      否则每来一条日志都会打断选中与滚动位置。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._levels: set[str] = set()
        self._text = ""
        self._groups: list[_FoldGroup] = []
        #: 视图行 → (组下标, 组内偏移)；偏移 -1 表示"折叠中的整组"
        self._entries: list[tuple[int, int]] = []
        #: 整表重建期间不逐行发 insert/dataChanged（reset 内部发这些信号没有意义）
        self._building = False

    # ---------------------------------------------------------------- 过滤
    def set_levels(self, levels: set[str]) -> None:
        self._levels = {normalize_level(x) for x in levels}
        self._rebuild()

    def set_text(self, text: str) -> None:
        self._text = (text or "").strip().lower()
        self._rebuild()

    # ---------------------------------------------------------------- 源模型
    def setSourceModel(self, model) -> None:  # noqa: N802
        old = self.sourceModel()
        if old is not None:
            for sig, slot in (
                (old.rowsInserted, self._on_rows_inserted),
                (old.rowsRemoved, self._on_rows_removed),
                (old.modelReset, self._rebuild),
            ):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        super().setSourceModel(model)
        if model is not None:
            model.rowsInserted.connect(self._on_rows_inserted)
            model.rowsRemoved.connect(self._on_rows_removed)
            model.modelReset.connect(self._rebuild)
        self._rebuild()

    # ---------------------------------------------------------------- Qt 接口
    def index(self, row: int, column: int, parent=QModelIndex()) -> QModelIndex:  # noqa: N802
        if parent.isValid() or row < 0 or row >= len(self._entries) or column != 0:
            return QModelIndex()
        return self.createIndex(row, column)

    def parent(self, index=QModelIndex()) -> QModelIndex:  # noqa: N802
        return QModelIndex()

    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._entries)

    def columnCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else 1

    def mapToSource(self, index: QModelIndex) -> QModelIndex:  # noqa: N802
        model = self.sourceModel()
        if model is None or not index.isValid() or index.row() >= len(self._entries):
            return QModelIndex()
        group_index, offset = self._entries[index.row()]
        group = self._groups[group_index]
        source_row = group.first + (offset if offset >= 0 else 0)
        return model.index(source_row, 0)

    def mapFromSource(self, source_index: QModelIndex) -> QModelIndex:  # noqa: N802
        if not source_index.isValid():
            return QModelIndex()
        wanted = source_index.row()
        for view_row, (group_index, offset) in enumerate(self._entries):
            group = self._groups[group_index]
            if offset >= 0:
                if group.first + offset == wanted:
                    return self.index(view_row, 0)
            elif group.first <= wanted < group.first + group.count:
                return self.index(view_row, 0)
        return QModelIndex()

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or index.row() >= len(self._entries):
            return None
        group_index, offset = self._entries[index.row()]
        group = self._groups[group_index]
        if role == FOLD_COUNT_ROLE:
            return 1 if offset >= 0 else group.count
        source = self.mapToSource(index)
        model = self.sourceModel()
        return model.data(source, role) if model is not None else None

    # ---------------------------------------------------------------- 折叠操作
    def is_folded(self, view_row: int) -> bool:
        """该视图行是否"折叠中且确实重复 >1 次"。"""
        if not (0 <= view_row < len(self._entries)):
            return False
        group_index, offset = self._entries[view_row]
        group = self._groups[group_index]
        return offset < 0 and group.count > 1

    def toggle_expand(self, view_row: int) -> bool:
        """点折叠行：展开成 N 行；再点收起。返回是否处理了。"""
        if not (0 <= view_row < len(self._entries)):
            return False
        group_index, offset = self._entries[view_row]
        group = self._groups[group_index]
        if group.count <= 1:
            return False
        group.expanded = not group.expanded
        self._rebuild_entries()
        # 用 layoutChanged 而不是 reset：保住滚动位置与选中（展开/收起是高频交互）
        self.layoutChanged.emit()
        return True

    def original_lines(self, view_row: int) -> list[str]:
        """该视图行对应的**原始日志行**（折叠行 → 展开后的全部原文）。"""
        if not (0 <= view_row < len(self._entries)):
            return []
        group_index, offset = self._entries[view_row]
        group = self._groups[group_index]
        model = self.sourceModel()
        if model is None:
            return []
        if offset >= 0:
            rows = [group.first + offset]
        else:
            rows = list(range(group.first, group.first + group.count))
        return [str(model.data(model.index(r, 0), Qt.ItemDataRole.DisplayRole))
                for r in rows]

    # ---------------------------------------------------------------- 内部
    def _accepts(self, row: int) -> bool:
        model = self.sourceModel()
        if model is None:
            return False
        index = model.index(row, 0)
        if self._levels and normalize_level(str(model.data(index, LEVEL_ROLE) or "INFO")) \
                not in self._levels:
            return False
        if self._text:
            message = str(model.data(index, MESSAGE_ROLE) or "").lower()
            if self._text not in message:
                return False
        return True

    def _key_of(self, row: int) -> tuple:
        model = self.sourceModel()
        index = model.index(row, 0)
        return (normalize_level(str(model.data(index, LEVEL_ROLE) or "INFO")),
                str(model.data(index, MESSAGE_ROLE) or ""),
                str(model.data(index, CONFIG_ROLE) or ""))

    def _append_row(self, row: int) -> bool:
        """把源模型的一行并入折叠结构（增量；返回是否产生了新视图行）。"""
        if not self._accepts(row):
            return False
        key = self._key_of(row)
        last = self._groups[-1] if self._groups else None
        if (last is not None and last.key == key
                and last.first + last.count == row):
            last.count += 1
            view_row = len(self._entries) - 1
            if last.expanded:
                if self._building:
                    self._entries.append((len(self._groups) - 1, last.count - 1))
                    return False
                self.beginInsertRows(QModelIndex(), view_row + 1, view_row + 1)
                self._entries.append((len(self._groups) - 1, last.count - 1))
                self.endInsertRows()
            elif not self._building:
                self.dataChanged.emit(self.index(view_row, 0), self.index(view_row, 0),
                                      [FOLD_COUNT_ROLE, Qt.ItemDataRole.DisplayRole])
            return False
        group = _FoldGroup(first=row, count=1, key=key)
        if self._building:
            self._groups.append(group)
            self._entries.append((len(self._groups) - 1, -1))
            return True
        position = len(self._entries)
        self.beginInsertRows(QModelIndex(), position, position)
        self._groups.append(group)
        self._entries.append((len(self._groups) - 1, -1))
        self.endInsertRows()
        return True

    def _rebuild_entries(self) -> None:
        self._entries = []
        for group_index, group in enumerate(self._groups):
            if group.expanded:
                for offset in range(group.count):
                    self._entries.append((group_index, offset))
            else:
                self._entries.append((group_index, -1))

    def _rebuild(self, *_args) -> None:
        self.beginResetModel()
        self._building = True
        try:
            self._groups = []
            self._entries = []
            model = self.sourceModel()
            if model is not None:
                for row in range(model.rowCount()):
                    self._append_row(row)
        finally:
            self._building = False
        self.endResetModel()

    def _on_rows_inserted(self, _parent, first: int, last: int) -> None:
        for row in range(first, last + 1):
            self._append_row(row)

    def _on_rows_removed(self, _parent, _first: int, _last: int) -> None:
        # 环形缓冲丢最旧的行：重算（最多 800 行，开销可忽略）
        self._rebuild()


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
        painter.setPen(QPen(QColor(COLORS["on_primary"])))
        painter.drawText(chip, int(Qt.AlignmentFlag.AlignCenter), level[0])

        msg_font = QFont(option.font)
        msg_font.setPixelSize(px(13))
        painter.setFont(msg_font)
        color = COLORS["danger"] if level == "ERROR" else COLORS["text"]
        painter.setPen(QPen(QColor(color)))
        msg_left = chip.right() + px(4)
        # 折叠行的 `×N` 占右侧固定宽度（不折叠/展开态为 0）
        fold_count = int(index.data(FOLD_COUNT_ROLE) or 1)
        fold_w = px(40) if (fold_count > 1 and not expanded) else 0
        width = max(0, rect.right() - msg_left - px(8) - fold_w)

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

        if fold_w:
            painter.setFont(time_font)
            painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
            painter.drawText(
                QRect(rect.right() - fold_w - px(6), rect.top(), fold_w, ROW_H),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                f"×{fold_count}")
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
        elif clean and index.isValid():
            # 折叠行：点一下展开成 N 行，再点收起（与"放不下就地展开"同一套手势）
            model = self.model()
            if isinstance(model, LogFoldProxy) and model.is_folded(index.row()):
                model.toggle_expand(index.row())
                self.viewport().update()
        super().mouseReleaseEvent(event)


class LogView(QWidget):
    """日志面板 = 过滤条（可带标题）+ 日志流 + 空态。"""

    def __init__(self, parent: QWidget | None = None, max_rows: int = 800,
                 title: str = "") -> None:
        super().__init__(parent)
        self.model = LogModel(max_rows, self)
        self.proxy = LogFoldProxy(self)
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
        """复制选中：折叠行给**展开后的全部原文**（与文件一致）。"""
        indexes = sorted(self.view.selectionModel().selectedIndexes(),
                         key=lambda i: i.row())
        lines: list[str] = []
        for i in indexes:
            lines.extend(self.proxy.original_lines(i.row()))
        return "\n".join(lines)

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
            # 折叠行复制也要给原文（N 行），不能只给那一行
            QApplication.clipboard().setText("\n".join(self.proxy.original_lines(idx.row())))
        elif chosen is act_all:
            QApplication.clipboard().setText(self.model.plain_text())
        elif chosen is act_clear:
            self.clear()
