# -*- coding: utf-8 -*-
"""现代日志流：``QAbstractListModel`` + 自绘 delegate（零额外内存）。

设计要点（M4.4 按用户反馈调整）：

* **标题与过滤项同一行**：``LogView(title="主程序日志")`` 时标题画在过滤条左侧，
  不再单独占一行（二级页的「实时日志」同理）；
* 「跟随最新」改叫 **自动滚动**；清空按钮是**正方形、图标居中**；
* 日志字号比正文小一号（px(13)），级别色块加宽以容下 ``WARNING``；
* **不再省略/截断/折叠**（2026-12-08 用户要求）：多行长日志自动换行、完整显示，
  行高按文本自动计算；连续重复日志也原样显示，不再 `×N` 折叠；
* 右键菜单支持 **复制选中（多选）** / 复制本条 / 复制全部。

为什么不用 QTextBrowser / QML：见 docs/ui-qt-full-rewrite-plan.md 的选型（内存）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel, QAbstractProxyModel, QModelIndex, QRect, QSize, Qt,
    QTimer, Signal,
)
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QLabel, QLineEdit, QListView, QMenu,
    QPushButton, QSizePolicy, QStyle, QStyledItemDelegate, QVBoxLayout, QWidget,
)

from ui.resources import icons
from ui.resources.theme import COLORS, DynamicThemeMap, px

TIME_ROLE = Qt.ItemDataRole.UserRole + 1
LEVEL_ROLE = Qt.ItemDataRole.UserRole + 2
MESSAGE_ROLE = Qt.ItemDataRole.UserRole + 3
CONFIG_ROLE = Qt.ItemDataRole.UserRole + 4

ROW_H = px(26)                 # 单行日志的最小行高（多行按文本自动加高）
CHIP_W = px(20)                # 单字母圆形徽标（D/I/W/E），把宽度让给正文
CHIP_H = px(18)
# 日志时间带日期（不带年），便于区分今天/昨天的历史日志；delegate 会按实际
# 字体宽度展开时间列，TIME_W 仅作最小宽度。
CLOCK_FORMAT = "%m-%d %H:%M:%S"
CLOCK_WIDTH_SAMPLE = "00-00 00:00:00"
TIME_W = px(54)

LEVEL_STYLE = DynamicThemeMap({
    "DEBUG": ("@text_tertiary", "@surface_alt"),
    "INFO": ("@success", "@success_bg"),
    "WARNING": ("@warning", "@warning_bg"),
    "ERROR": ("@danger", "@danger_bg"),
    "CRITICAL": ("@danger", "@danger_bg"),
})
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

    def __post_init__(self) -> None:
        # 时间戳必须在**创建时**固定：旧实现 clock 对 ts=0 回退 time.time()，
        # 每次重绘都显示"当前时间"→ 用户看到同一条日志时间一直变（2026-12-08 反馈）。
        if not self.ts:
            self.ts = time.time()

    @property
    def clock(self) -> str:
        return time.strftime(CLOCK_FORMAT, time.localtime(self.ts))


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

    def replace_rows(self, rows: list[LogRow]) -> None:
        self.beginResetModel()
        self._rows = list(rows)[-self._max_rows:] if self._max_rows else list(rows)
        self.endResetModel()

    def rows(self) -> list[LogRow]:
        return list(self._rows)

    def plain_text(self) -> str:
        return "\n".join(str(self.data(self.index(i, 0), Qt.ItemDataRole.DisplayRole))
                         for i in range(self.rowCount()))


class LogFilterProxy(QAbstractProxyModel):
    """等级/文本过滤（**不再折叠重复行**，每条日志原样显示）。

    2026-12-08 用户反馈日志时间会跳变、要求完整显示：旧实现的"连续重复行折叠"
    会把 N 条压成一行（正文显示 ×N），点击才展开；同时历史/实时日志的 timestamps
    处理复杂，容易让人误以为折叠导致时间乱序。现在直接去掉折叠：源模型每行对应
    视图一行，只保留过滤能力；追加是增量的，避免整表 reset 打断滚动/选中。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._levels: set[str] = set()
        self._text = ""
        self._rows: list[int] = []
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
        if parent.isValid() or row < 0 or row >= len(self._rows) or column != 0:
            return QModelIndex()
        return self.createIndex(row, column)

    def parent(self, index=QModelIndex()) -> QModelIndex:  # noqa: N802
        return QModelIndex()

    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else 1

    def mapToSource(self, index: QModelIndex) -> QModelIndex:  # noqa: N802
        model = self.sourceModel()
        if model is None or not index.isValid() or index.row() >= len(self._rows):
            return QModelIndex()
        return model.index(self._rows[index.row()], 0)

    def mapFromSource(self, source_index: QModelIndex) -> QModelIndex:  # noqa: N802
        if not source_index.isValid():
            return QModelIndex()
        try:
            return self.index(self._rows.index(source_index.row()), 0)
        except ValueError:
            return QModelIndex()

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or index.row() >= len(self._rows):
            return None
        model = self.sourceModel()
        if model is None:
            return None
        return model.data(model.index(self._rows[index.row()], 0), role)

    def original_lines(self, view_row: int) -> list[str]:
        """该视图行对应的原始日志（现在一行就是一行，复制也按整行原文）。"""
        if not (0 <= view_row < len(self._rows)):
            return []
        model = self.sourceModel()
        if model is None:
            return []
        index = model.index(self._rows[view_row], 0)
        return [str(model.data(index, Qt.ItemDataRole.DisplayRole))]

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

    def _rebuild(self, *_args) -> None:
        self.beginResetModel()
        self._building = True
        try:
            model = self.sourceModel()
            self._rows = []
            if model is not None:
                self._rows = [row for row in range(model.rowCount())
                              if self._accepts(row)]
        finally:
            self._building = False
        self.endResetModel()

    def _on_rows_inserted(self, _parent, first: int, last: int) -> None:
        if self._building:
            return
        accepted = [row for row in range(first, last + 1) if self._accepts(row)]
        if not accepted:
            return
        position = len(self._rows)
        self.beginInsertRows(QModelIndex(), position, position + len(accepted) - 1)
        self._rows.extend(accepted)
        self.endInsertRows()

    def _on_rows_removed(self, _parent, _first: int, _last: int) -> None:
        # 环形缓冲丢最旧的行：重算（最多 800 行，开销可忽略）
        self._rebuild()


class LogDelegate(QStyledItemDelegate):
    """自绘日志行：正文自动换行、**完整显示不省略**（用户 2026-12-08 要求）。"""

    def _message_font(self, option) -> QFont:
        font = QFont(option.font if option is not None else QFont())
        font.setPixelSize(px(13))
        return font

    def _time_font(self, option) -> QFont:
        font = QFont(option.font if option is not None else QFont())
        font.setPixelSize(px(11))
        return font

    def _time_width(self, option) -> int:
        """时间列宽按 `MM-DD HH:MM:SS` 实测宽度自适应，避免日期被裁切。"""
        metrics = QFontMetrics(self._time_font(option))
        return max(TIME_W, metrics.horizontalAdvance(CLOCK_WIDTH_SAMPLE) + px(2))

    def _message_left(self, option=None) -> int:
        return px(6) + self._time_width(option) + px(2) + CHIP_W + px(4)

    def _message_width(self, option) -> int:
        view = getattr(option, "widget", None)
        viewport = view.viewport() if view is not None else None
        total = viewport.width() if viewport is not None else 0
        if total <= 0 and option is not None:
            total = option.rect.width()
        if total <= 0:
            total = px(600)
        return max(px(120), total - self._message_left(option) - px(8))

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        message = str(index.data(MESSAGE_ROLE) or "")
        font = self._message_font(option)
        metrics = QFontMetrics(font)
        width = self._message_width(option)
        bounds = metrics.boundingRect(
            QRect(0, 0, width, px(10000)),
            int(Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap
                | Qt.TextFlag.TextWrapAnywhere), message)
        height = max(ROW_H, bounds.height() + px(6))
        return QSize(0, height)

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

        # 时间戳 + 级别色块贴在第一行顶部（多行正文时不会漂到行中间）
        line_center = rect.top() + ROW_H // 2
        time_font = self._time_font(option)
        painter.setFont(time_font)
        painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
        time_rect = QRect(rect.left() + px(6), rect.top(),
                          self._time_width(option), ROW_H)
        painter.drawText(time_rect, int(Qt.AlignmentFlag.AlignVCenter), time_text)

        fg, _bg = LEVEL_STYLE.get(level, LEVEL_STYLE["INFO"])
        chip = QRect(time_rect.right() + px(2), line_center - CHIP_H // 2,
                     CHIP_W, CHIP_H)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(fg))
        painter.drawRoundedRect(chip, CHIP_H / 2, CHIP_H / 2)
        level_font = QFont(option.font)
        level_font.setPixelSize(px(10))
        level_font.setBold(True)
        painter.setFont(level_font)
        painter.setPen(QPen(QColor(COLORS["on_primary"])))
        painter.drawText(chip, int(Qt.AlignmentFlag.AlignCenter), level[0])

        # 正文：固定宽度 + TextWordWrap，自动多行完整显示，没有 elide/展开
        msg_font = self._message_font(option)
        painter.setFont(msg_font)
        color = COLORS["danger"] if level == "ERROR" else COLORS["text"]
        painter.setPen(QPen(QColor(color)))
        body = QRect(self._message_left(option), rect.top() + px(3),
                     self._message_width(option), max(ROW_H, rect.height() - px(6)))
        painter.drawText(body, int(Qt.AlignmentFlag.AlignLeft
                                   | Qt.AlignmentFlag.AlignTop
                                   | Qt.TextFlag.TextWordWrap
                                   | Qt.TextFlag.TextWrapAnywhere), message)
        painter.restore()


class _LogListView(QListView):
    """日志列表：滚轮 3 行/格；点被省略的行就地展开/收起。

    滚轮只移动视图，**不改变自动滚动状态**；自动滚动只由「自动滚动」开关和
    拖动滚动条（非底部）控制，避免鼠标扫过/滚轮误关跟随。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(ROW_H)
        self._press_pos = None
        self._press_mods = Qt.KeyboardModifier.NoModifier
        self._bottom_anchor: int | None = None
        #: 由 LogView 注入：自动滚动开启时高度变化始终贴底；关闭时保留距底部距离
        self._follow_active = None

    def resizeEvent(self, event) -> None:  # noqa: N802
        """宽度变化后重新计算多行日志高度（正文自动换行依赖视口宽度）。

        高度变化时以**底部为基准**：记住调整前距底部的距离，布局更新后按
        “新 maximum - 原距离”恢复滚动位置；原本贴底（自动滚动开启）时继续
        保持贴底，缩小面板后底部最新日志不会被裁掉、不需要再手动翻到底。
        """
        bar = self.verticalScrollBar()
        following = bool(self._follow_active and self._follow_active())
        self._bottom_anchor = 0 if following else max(
            0, bar.maximum() - bar.value())
        super().resizeEvent(event)
        self.scheduleDelayedItemsLayout()
        self._restore_bottom_anchor()
        # 多行日志的延迟布局可能稍后才更新滚动范围，下一轮事件循环再校正一次
        QTimer.singleShot(0, self._restore_bottom_anchor)

    def _restore_bottom_anchor(self) -> None:
        anchor = self._bottom_anchor
        if anchor is None:
            return
        bar = self.verticalScrollBar()
        target = max(bar.minimum(), bar.maximum() - anchor)
        if bar.value() != target:
            bar.setValue(target)

    def wheelEvent(self, event) -> None:  # noqa: N802
        bar = self.verticalScrollBar()
        angle = event.angleDelta().y()
        pixel = event.pixelDelta().y()
        if angle:
            bar.setValue(bar.value() - int(round(angle / 120.0 * ROW_H * 3)))
        elif pixel:
            bar.setValue(bar.value() - pixel)
        else:
            super().wheelEvent(event)
            return
        event.accept()
        # 滚轮只移动视图，不参与自动滚动开关状态；状态只由开关/拖滚动条控制。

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

class LogView(QWidget):
    """日志面板 = 过滤条（可带标题）+ 日志流 + 空态。"""

    #: 折叠状态变化（True=已折叠）；主窗口据此动画/持久化 splitter 高度
    collapsed_changed = Signal(bool)

    def __init__(self, parent: QWidget | None = None, max_rows: int = 800,
                 title: str = "", collapsible: bool = False) -> None:
        super().__init__(parent)
        self.model = LogModel(max_rows, self)
        self.proxy = LogFilterProxy(self)
        self.proxy.setSourceModel(self.model)
        self._collapsible = bool(collapsible)
        self._collapsed = False
        self._collapse_controls: list[QWidget] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(px(6))

        # ---- 过滤条（标题 + 级别 + 搜索 + 自动滚动 + 清空，同一行）----
        bar = QHBoxLayout()
        bar.setSpacing(px(4))
        self._bar_layout = bar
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
        self._collapse_controls = [
            *self._chips.values(), self.search, self.follow_btn,
            self._extra_box, self.clear_btn,
        ]
        self.collapse_btn: QPushButton | None = None
        if self._collapsible:
            # 折叠/展开按钮固定在日志容器右上角（最右侧）。
            btn = QPushButton()
            btn.setProperty("variant", "square")
            btn.setFixedSize(px(24), px(24))
            btn.setIconSize(QSize(px(15), px(15)))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(self._on_collapse_clicked)
            bar.addWidget(btn)
            self.collapse_btn = btn
            self._apply_collapse_button()
        root.addLayout(bar)

        # ---- 列表 / 空态 ----
        self.view = _LogListView()
        # 高度调整的锚点策略：自动滚动开启 → 始终贴底；关闭 → 保持距底部距离
        self.view._follow_active = self.follow_btn.isChecked
        self.view.setModel(self.proxy)
        self.view.setItemDelegate(LogDelegate(self.view))
        self.view.setUniformItemSizes(False)      # 展开行需要不同行高
        self.view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.view.setMouseTracking(True)
        self.view.setFrameShape(QListView.Shape.NoFrame)
        self.view.setWordWrap(False)
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._show_menu)
        # 自动滚动只由开关和拖动滚动条控制：拖离底部暂停，拖回底部恢复。
        # 滚轮/程序滚动都不改状态。
        self.view.verticalScrollBar().sliderMoved.connect(self._on_slider_moved)

        self.empty = QLabel("暂无日志")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setProperty("role", "tertiary")

        holder = QWidget()
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 0, 0, 0)
        holder_layout.addWidget(self.view)
        holder_layout.addWidget(self.empty)
        self._holder = holder
        root.addWidget(holder, 1)
        self._update_empty()

    # ---- 对外接口 ----
    def is_collapsed(self) -> bool:
        return bool(self._collapsed)

    def header_height(self) -> int:
        """折叠后应保留的头部高度（标题 + 折叠按钮所在行）。"""
        self._bar_layout.invalidate()
        hint = self._bar_layout.sizeHint().height()
        return max(px(24), int(hint or 0))

    def collapse_icon_name(self) -> str:
        """按钮图标名：展开态=向下箭头（向下折叠）；折叠态=向上箭头（向上展开）。

        注意方向语义（2026-12-21 用户纠正）：箭头指向“点击后的动作方向”——
        展开时向下收起日志面板，折叠时向上展开日志面板。
        """
        return "ExpandLessOutlined" if self._collapsed else "ExpandMoreOutlined"

    def _apply_collapse_button(self) -> None:
        btn = self.collapse_btn
        if btn is None:
            return
        name = self.collapse_icon_name()
        tip = "展开日志" if self._collapsed else "折叠日志"
        btn.setIcon(icons.icon(name, COLORS["text_secondary"], px(15)))
        btn.setToolTip(tip)
        btn.setAccessibleName(tip)

    def _on_collapse_clicked(self) -> None:
        self.set_collapsed(not self._collapsed, notify=True)

    def set_collapsed(self, collapsed: bool, *, notify: bool = True) -> None:
        """折叠/展开日志内容（保留头部标题与折叠按钮；不丢日志数据）。

        ``notify=False`` 用于主窗口启动恢复/程序化同步，避免重复触发动画。
        """
        if not self._collapsible:
            return
        target = bool(collapsed)
        changed = target != self._collapsed
        self._collapsed = target
        # 内容（列表/空态）整体隐藏；折叠时同时隐藏过滤/搜索/自动滚动/清空，
        # 只保留左侧标题 + 右侧展开按钮，形成一条细栏。
        self._holder.setVisible(not target)
        for widget in self._collapse_controls:
            widget.setVisible(not target)
        self._apply_collapse_button()
        self._bar_layout.invalidate()
        if not target:
            self._update_empty()
            if self.follow_btn.isChecked():
                QTimer.singleShot(0, self._scroll_to_bottom)
        self.updateGeometry()
        if notify and changed:
            self.collapsed_changed.emit(target)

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

    def merge_rows(self, rows: list[LogRow]) -> None:
        """把历史日志与当前已显示日志按时间**归并**（重连补历史时不打乱顺序）。

        旧实现直接 ``append_many``：历史日志会被追加到实时日志后面，界面时间戳
        出现"21:00、20:24、21:00"这种倒序（2026-12-08 用户反馈）。这里按
        ``(ts, level, message, config_id)`` 去重后按 ts 升序重建模型。
        """
        if not rows:
            return
        existing = self.model.rows()
        seen = {(int(r.ts), r.level, r.message, r.config_id) for r in existing}
        merged = list(existing)
        for row in rows:
            key = (int(row.ts), row.level, row.message, row.config_id)
            if key in seen:
                continue
            seen.add(key)
            merged.append(row)
        merged.sort(key=lambda item: item.ts)
        self.model.replace_rows(merged)
        self._update_empty()
        if self.follow_btn.isChecked():
            self._scroll_to_bottom()

    def clear(self) -> None:
        self.model.clear()
        self._update_empty()

    def reset_follow(self) -> None:
        """恢复「自动滚动」为勾选并滚到底部（每次进入二级页调用）。"""
        self.follow_btn.setChecked(True)
        self._scroll_to_bottom()

    # ---- 内部 ----
    def _scroll_to_bottom(self) -> None:
        """程序滚动。不会触发 sliderMoved，因此不会被误判成用户拖滚动条。"""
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
        """复制选中（现在是完整原文；不再有折叠行）。"""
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
            QApplication.clipboard().setText("\n".join(self.proxy.original_lines(idx.row())))
        elif chosen is act_all:
            QApplication.clipboard().setText(self.model.plain_text())
        elif chosen is act_clear:
            self.clear()

    def refresh_theme(self) -> None:
        """H-09：主题切换后按当前颜色重染工具栏图标并重绘列表。"""
        color = COLORS["text_secondary"]
        self.clear_btn.setIcon(icons.icon("DeleteOutlined", color, px(15)))
        if self.collapse_btn is not None:
            self.collapse_btn.setIcon(
                icons.icon(self.collapse_icon_name(), color, px(15)))
        self.view.viewport().update()
        self.update()
