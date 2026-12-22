# -*- coding: utf-8 -*-
"""任务预设队列控件（独立于账号任务队列）。

- ``PresetQueueList``：预设队列列表（由 ``PresetDetailPage`` 使用）；
  * 行内只显示 序号 + 任务名 + 状态/失败标签 + 右侧「三道横」拖拽手柄，不显示下次执行时间；
  * **只有按住右侧手柄拖动**才触发排序，行体点击/右键不启动拖拽，避免误触；
  * 从左侧任务树拖入（MIME ``PRESET_TASK_MIME``）在落点插入新条目，允许重复任务；
  * 右键「从预设队列移除」或 Delete 键移除（不新增 × 按钮）；
  * 运行中只允许拖动/移除/插入未执行段（当前与已处理条目固定），由页面传给
    ``editable_from`` 控制；
  * 无「执行」菜单：预设模式不支持立即执行单个任务（只能走卡片/详情的「执行一次」）。
- ``PresetTaskTree``：预设模式左侧任务树（全部任务、无启用开关、只作为拖拽来源 + 点开参数）。
"""
from __future__ import annotations

from shiboken6 import isValid as _qt_is_valid

from PySide6.QtCore import (
    QMimeData, QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal,
)
from PySide6.QtGui import (
    QColor, QDrag, QFont, QFontMetrics, QPainter, QPalette, QPen, QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QHeaderView, QListWidget, QListWidgetItem, QMenu,
    QTreeWidget, QTreeWidgetItem, QWidget,
)

from ui.resources.theme import COLORS, DynamicThemeMap, SEMANTIC_RGBA, px

PRESET_REORDER_MIME = "application/x-xuan-preset-reorder"
PRESET_TASK_MIME = "application/x-xuan-preset-task"

#: 行高（含上下各 px(2) 的卡片间隔；行内自绘圆角卡片，不再用左侧颜色条）
ROW_H = px(46)

STATUS_TEXT = {
    "waiting": "等待",
    "running": "执行中",
    "done": "已完成",
    "failed": "失败",
    "skipped": "跳过",
}

STATUS_COLORS = DynamicThemeMap({
    "waiting": ("@text_tertiary", "@surface_alt"),
    "running": ("@warning", "@warning_bg"),
    "done": ("@success", "@success_bg"),
    "failed": ("@danger", "@danger_bg"),
    "skipped": ("@text_tertiary", "@surface_alt"),
})


class QueueDragHandle(QWidget):
    """队列行右侧「三道横」拖拽手柄：只有在这里按下并移动才启动排序拖拽。"""

    def __init__(self, row: "PresetQueueRow") -> None:
        super().__init__(row)
        self._row = row
        self._enabled = True
        self._pressed = False
        self._press_pos = QPoint()
        self._hover = False
        self.setFixedSize(px(24), px(30))
        self.setMouseTracking(True)
        self._apply_state()

    def set_drag_enabled(self, enabled: bool, tooltip: str = "") -> None:
        self._enabled = bool(enabled)
        if not self._enabled:
            self._pressed = False
        self._apply_state()
        self.setToolTip(tooltip or ("按住拖动调整顺序" if self._enabled
                                     else "当前条目不可拖动"))

    def _apply_state(self) -> None:
        self.setCursor(Qt.CursorShape.OpenHandCursor if self._enabled
                       else Qt.CursorShape.ArrowCursor)

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self._enabled:
            color = QColor(COLORS["text_secondary"] if self._hover
                           else COLORS["text_tertiary"])
        else:
            color = QColor(COLORS["border"])
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        cx = self.width() / 2
        cy = self.height() / 2
        bar_w = px(12)
        bar_h = px(2)
        for offset in (-px(5), 0, px(5)):
            painter.drawRoundedRect(
                int(cx - bar_w / 2), int(cy + offset - bar_h / 2),
                bar_w, bar_h, 1, 1)
        painter.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self._enabled:
            self._pressed = True
            self._press_pos = event.position().toPoint()
            event.accept()
            return
        event.ignore()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if not (self._pressed and self._enabled):
            return
        delta = event.position().toPoint() - self._press_pos
        if delta.manhattanLength() < QApplication_drag_distance():
            return
        self._pressed = False
        row = self._row
        hotspot = self.mapTo(row, event.position().toPoint())
        row.set_dragging(True)
        self.setCursor(Qt.CursorShape.ClosedHandCursor)
        drag = QDrag(self)
        mime = QMimeData()
        mime.setData(PRESET_REORDER_MIME, str(row.index).encode("utf-8"))
        drag.setMimeData(mime)
        self._apply_drag_appearance(drag, row, hotspot)
        try:
            drag.exec(Qt.DropAction.MoveAction)
        finally:
            if _qt_is_valid(row):
                row.set_dragging(False)
            if _qt_is_valid(self):
                self._apply_state()
        event.accept()

    @staticmethod
    def _apply_drag_appearance(drag, row: "PresetQueueRow",
                               hotspot: QPoint) -> None:
        """拖拽中的移动项突出：源行高亮 + 带阴影的浮动快照（不改变行体布局）。"""
        base = row.grab()
        if base.isNull():
            return
        margin = px(5)
        canvas = QPixmap(base.width() + margin * 2,
                         base.height() + margin * 2)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            # 轻量投影：让被拖动的项像浮起来一样，和原位置明显区分
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(*SEMANTIC_RGBA["scrim_handle"]))
            painter.drawRoundedRect(
                QRectF(margin + px(1), margin + px(2),
                       base.width(), base.height()), px(8), px(8))
            painter.drawPixmap(margin, margin, base)
        finally:
            painter.end()
        set_pixmap = getattr(drag, "setPixmap", None)
        if callable(set_pixmap):
            set_pixmap(canvas)
        set_hotspot = getattr(drag, "setHotSpot", None)
        if callable(set_hotspot):
            set_hotspot(QPoint(hotspot.x() + margin,
                               hotspot.y() + margin))

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._pressed = False
        event.accept()


def QApplication_drag_distance() -> int:
    """拖拽启动阈值（避免测试/无 QApplication 时导入依赖过重）。"""
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError:
        return 6
    return max(4, int(QApplication.startDragDistance()))


class QueueDropIndicator(QWidget):
    """插入位置强调层：画在队列行上方（子控件置顶），避免被行控件遮住。

    - 浅蓝强调带 + 3px 主色插入线 + 两端圆点；从任务树拖入时左侧显示「＋」徽标；
    - 内部拖动排序时左侧显示圆点；两种拖拽都明确标出将要插入的位置。
    """

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._external = True
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.hide()

    def set_external(self, external: bool) -> None:
        external = bool(external)
        if external != self._external:
            self._external = external
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        width, height = self.width(), self.height()
        cy = height / 2
        # 强调带（上下覆盖到相邻卡片边缘，形成"插入槽"的视觉）
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(COLORS["primary_bg"]))
        painter.drawRoundedRect(
            QRectF(px(2), px(1), width - px(4), height - px(2)),
            px(7), px(7))
        # 插入线
        line_w = max(2, px(3))
        painter.setPen(QPen(QColor(COLORS["primary"]), line_w,
                            Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(int(px(18)), int(cy),
                         int(width - px(14)), int(cy))
        # 左侧徽标：树拖入=＋，队列内排序=圆点
        radius = px(8)
        cx = px(10) + radius
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(COLORS["primary"]))
        painter.drawEllipse(QPoint(int(cx), int(cy)), radius, radius)
        if self._external:
            painter.setPen(QPen(QColor(COLORS["on_primary"]),
                                max(2, px(2)), Qt.PenStyle.SolidLine,
                                Qt.PenCapStyle.RoundCap))
            arm = px(4)
            painter.drawLine(int(cx - arm), int(cy), int(cx + arm), int(cy))
            painter.drawLine(int(cx), int(cy - arm), int(cx), int(cy + arm))
        else:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(COLORS["on_primary"]))
            dot = max(2, px(3))
            painter.drawEllipse(QPoint(int(cx), int(cy)), dot, dot)
        # 右端圆点
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(COLORS["primary"]))
        cap = max(2, px(4))
        painter.drawEllipse(QPoint(int(width - px(14)), int(cy)), cap, cap)
        painter.end()


class PresetQueueRow(QWidget):
    """单条队列行（自绘）：序号 / 任务名 / 状态或失败标签 / 右侧拖拽手柄。

    行体是带间隔的圆角卡片（无左侧颜色条、无滚动条）；拖动时源行主色高亮。
    """

    clicked = Signal(int)
    remove_requested = Signal(int)

    def __init__(self, index: int, entry: dict, editable: bool,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.index = int(index)
        self.entry = dict(entry or {})
        self.editable = bool(editable)
        self._hover = False
        self._dragging = False
        self.setMouseTracking(True)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)
        self.handle = QueueDragHandle(self)
        self._sync_handle()

    def update_entry(self, index: int, entry: dict, editable: bool) -> None:
        self.index = int(index)
        self.entry = dict(entry or {})
        self.editable = bool(editable)
        self._sync_handle()
        self._apply_tooltip()
        self.update()

    def _sync_handle(self) -> None:
        status = str(self.entry.get("status") or "waiting")
        can_drag = bool(self.editable) and status == "waiting"
        self.handle.set_drag_enabled(
            can_drag,
            "按住拖动调整顺序" if can_drag else "当前条目不可拖动（已执行/执行中）")
        self.handle.raise_()
        self._apply_tooltip()

    def _apply_tooltip(self) -> None:
        error = str(self.entry.get("error") or "")
        label = str(self.entry.get("label") or "")
        status = str(self.entry.get("status") or "waiting")
        tip = ""
        if status == "failed":
            tip = f"失败：{label or '执行失败'}" + (f" — {error}" if error else "")
        elif status == "skipped":
            tip = "已跳过" + (f"：{error}" if error else "")
        elif error:
            tip = error
        name = str(self.entry.get("name") or "")
        if name and tip:
            tip = f"{name}\n{tip}"
        elif name:
            tip = name
        self.setToolTip(tip)

    def set_dragging(self, dragging: bool) -> None:
        """拖动排序中的源行高亮（手柄拖起时由 QueueDragHandle 设置）。"""
        dragging = bool(dragging)
        if dragging != self._dragging:
            self._dragging = dragging
            self.update()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.handle.move(max(0, self.width() - self.handle.width() - px(6)),
                         max(0, (self.height() - self.handle.height()) // 2))

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.index)
            event.accept()
            return
        super().mousePressEvent(event)

    def build_menu(self) -> QMenu | None:
        """右键菜单：仅「从预设队列移除」（不提供单任务执行）；固定前缀返回 None。"""
        if not self.editable:
            return None
        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ padding: {px(2)}px; }} "
            f"QMenu::item {{ padding: {px(2)}px {px(24)}px {px(2)}px {px(10)}px; "
            f"border-radius: {px(4)}px; }}")
        action = menu.addAction("从预设队列移除")
        action.triggered.connect(
            lambda _=False, idx=self.index: self.remove_requested.emit(idx))
        return menu

    def _show_menu(self, pos: QPoint) -> None:
        menu = self.build_menu()
        if menu is None:
            return
        menu.exec(self.mapToGlobal(pos))

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect()
        status = str(self.entry.get("status") or "waiting")
        fg_status, bg_status = STATUS_COLORS.get(status, STATUS_COLORS["waiting"])

        # 行与行之间留出间隔：整行先铺面板底色，再画内缩的圆角卡片（不再画左侧颜色条）
        painter.fillRect(rect, QColor(COLORS["card_bg"]))
        body = rect.adjusted(px(2), px(2), -px(2), -px(2))
        radius = px(7)
        border_w = 1
        if self._dragging:
            body_bg = QColor(COLORS["primary_bg"])
            border = QColor(COLORS["primary"])
            border_w = max(2, px(2))
        elif status == "running":
            body_bg = QColor(COLORS["primary_bg"])
            border = QColor(COLORS["primary"])
            border.setAlpha(165)
            border_w = max(2, px(2))
        elif status == "failed":
            body_bg = QColor(COLORS["danger_bg"])
            border = QColor(COLORS["danger"])
            border.setAlpha(110)
        elif self._hover:
            body_bg = QColor(COLORS["surface_alt"])
            border = QColor(COLORS["border_strong"])
        elif status == "done":
            body_bg = QColor(COLORS["surface"])
            border = QColor(COLORS["success"])
            border.setAlpha(85)
        else:
            body_bg = QColor(COLORS["surface"])
            border = QColor(COLORS["border"])
        painter.setPen(QPen(border, border_w))
        painter.setBrush(body_bg)
        painter.drawRoundedRect(body, radius, radius)

        # 序号
        idx_font = QFont(self.font())
        idx_font.setPixelSize(px(12))
        painter.setFont(idx_font)
        painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
        idx_w = px(22)
        idx_rect = QRect(body.left() + px(8), body.top(), idx_w, body.height())
        painter.drawText(idx_rect,
                         int(Qt.AlignmentFlag.AlignCenter),
                         str(self.index + 1))

        # 状态/失败标签
        label_text = str(self.entry.get("label") or "")
        if status == "failed":
            pill_text = label_text or "失败"
            if not pill_text.startswith("失败") and label_text:
                pill_text = f"失败·{label_text}"
        elif status == "skipped":
            pill_text = "跳过"
        else:
            pill_text = STATUS_TEXT.get(status, status)
        pill_font = QFont(self.font())
        pill_font.setPixelSize(px(11))
        pill_font.setBold(True)
        pill_metrics = QFontMetrics(pill_font)
        handle_w = self.handle.width() + px(4)
        right = body.right() - handle_w - px(4)
        avail_pill = max(px(40), min(px(130), body.width() // 2))
        pill_text = pill_metrics.elidedText(pill_text, Qt.TextElideMode.ElideRight,
                                            avail_pill - px(12))
        pill_w = max(px(36), pill_metrics.horizontalAdvance(pill_text) + px(14))
        pill_h = px(20)
        pill_rect = QRect(right - pill_w, body.top() + (body.height() - pill_h) // 2,
                          pill_w, pill_h)
        painter.setPen(Qt.PenStyle.NoPen)
        # 失败行底色是浅红，状态胶囊改用卡片底色，避免同色融在一起
        pill_bg = QColor(COLORS["card_bg"] if status == "failed" else bg_status)
        painter.setBrush(pill_bg)
        painter.drawRoundedRect(pill_rect, pill_h // 2, pill_h // 2)
        painter.setFont(pill_font)
        painter.setPen(QPen(QColor(fg_status)))
        painter.drawText(pill_rect, int(Qt.AlignmentFlag.AlignCenter), pill_text)

        # 任务名（在序号与状态标签之间；不显示下次执行时间）
        name_font = QFont(self.font())
        name_font.setPixelSize(px(14))
        name_font.setBold(True)
        painter.setFont(name_font)
        painter.setPen(QPen(QColor(COLORS["text"])))
        name_left = idx_rect.right() + px(4)
        name_right = pill_rect.left() - px(8)
        name_w = max(px(20), name_right - name_left)
        name = str(self.entry.get("name") or "")
        shown = QFontMetrics(name_font).elidedText(
            name, Qt.TextElideMode.ElideRight, name_w)
        painter.drawText(QRect(name_left, body.top(), name_w, body.height()),
                         int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                         shown)
        painter.end()


class PresetQueueList(QListWidget):
    """预设队列列表：手柄排序 / 树拖入插入 / 右键移除 / 空态 / 拖拽落点线。"""

    move_requested = Signal(int, int)       # (from_index, to_index) 最终下标
    task_dropped = Signal(str, int)         # (task_name, insert_index)
    remove_requested = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._entries: list[dict] = []
        self._editable_from = 0
        self._drop_index: int | None = None
        self._drop_external = True
        self._current_row = -1
        self._empty_text = "从左侧任务树拖任务到此处，组成预设队列（可重复）"
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        # 队列不用滚动条（外观要求）：仍支持滚轮/触控板滚动
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QListWidget.Shape.NoFrame)
        self.setSpacing(0)
        self.setAcceptDrops(True)
        self.setDragEnabled(False)
        self.setDropIndicatorShown(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.viewport().setAcceptDrops(True)
        # 插入位置强调层：置顶覆盖在行控件之上（行是子控件，画在列表底层会看不见）
        self._drop_indicator = QueueDropIndicator(self.viewport())
        self._drop_indicator.hide()

    # ---------------------------------------------------------------- 数据/状态
    def entries(self) -> list[dict]:
        return [dict(e) for e in self._entries]

    def set_entries(self, entries: list[dict], editable_from: int = 0) -> None:
        """重建行。entries 为条目字典（name/status/label/error）；editable_from 起可编辑。"""
        self._entries = [dict(e) for e in (entries or [])]
        self._editable_from = max(0, min(int(editable_from), len(self._entries)))
        self._current_row = -1
        self._drop_index = None
        self._drop_indicator.hide()
        self.clear()
        for index, entry in enumerate(self._entries):
            item = QListWidgetItem()
            item.setSizeHint(QSize(0, ROW_H))
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.addItem(item)
            editable = index >= self._editable_from
            row = PresetQueueRow(index, entry, editable, self)
            row.clicked.connect(self._on_row_clicked)
            row.remove_requested.connect(self._on_remove_requested)
            self.setItemWidget(item, row)
        self._drop_indicator.raise_()
        self.viewport().update()

    def clear_entries(self) -> None:
        self.set_entries([], 0)

    def _on_row_clicked(self, index: int) -> None:
        self._current_row = int(index)
        self.setFocus(Qt.FocusReason.MouseFocusReason)

    def _on_remove_requested(self, index: int) -> None:
        if 0 <= index < len(self._entries) and index >= self._editable_from:
            self.remove_requested.emit(index)

    # ---------------------------------------------------------------- 外部拖动/排序接口
    def move_row(self, from_index: int, to_index: int) -> None:
        """程序化移动行（供拖拽回调/测试复用；校验可编辑范围）。"""
        count = len(self._entries)
        if not (0 <= from_index < count and 0 <= to_index < count):
            return
        if from_index < self._editable_from or to_index < self._editable_from:
            return
        if from_index == to_index:
            return
        self.move_requested.emit(int(from_index), int(to_index))

    def drop_task(self, task_name: str, insert_index: int) -> None:
        name = str(task_name or "")
        if not name:
            return
        index = max(self._editable_from,
                    min(int(insert_index), len(self._entries)))
        self.task_dropped.emit(name, index)

    def delete_current(self) -> bool:
        if 0 <= self._current_row < len(self._entries) \
                and self._current_row >= self._editable_from:
            self.remove_requested.emit(self._current_row)
            return True
        return False

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            if self.delete_current():
                event.accept()
                return
        super().keyPressEvent(event)

    # ---------------------------------------------------------------- 拖拽事件
    @staticmethod
    def _has_payload(mime) -> bool:
        return bool(mime is not None and (
            mime.hasFormat(PRESET_REORDER_MIME)
            or mime.hasFormat(PRESET_TASK_MIME)))

    def _insertion_index(self, pos: QPoint) -> int:
        count = self.count()
        if count <= 0:
            return 0
        for index in range(count):
            rect = self.visualItemRect(self.item(index))
            if pos.y() < rect.center().y():
                return index
        return count

    def _drop_y(self, index: int) -> int:
        count = self.count()
        if count <= 0:
            return px(10)
        index = max(0, min(int(index), count))
        if index >= count:
            rect = self.visualItemRect(self.item(count - 1))
            return rect.bottom() + 1
        rect = self.visualItemRect(self.item(index))
        return rect.top()

    def _place_drop_indicator(self) -> None:
        """把插入位置强调层放到当前落点（置顶，保证盖在行卡片上仍然清晰）。"""
        if self._drop_index is None:
            self._drop_indicator.hide()
            return
        indicator = self._drop_indicator
        height = px(22)
        y = self._drop_y(self._drop_index)
        max_top = max(0, self.viewport().height() - height)
        top = max(0, min(int(y - height // 2), max_top))
        indicator.set_external(self._drop_external)
        indicator.setGeometry(0, top, self.viewport().width(), height)
        indicator.show()
        indicator.raise_()
        self.viewport().update()

    def _set_drop_index(self, index: int | None, *,
                        external: bool | None = None) -> None:
        self._drop_index = None if index is None else int(index)
        if external is not None:
            self._drop_external = bool(external)
        self._place_drop_indicator()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._drop_index is not None:
            self._place_drop_indicator()

    def _drop_external_for(self, mime) -> bool:
        # 队列内拖动排序 = 非外部；任务树拖入 = 外部（左侧显示＋）
        return not bool(mime is not None
                        and mime.hasFormat(PRESET_REORDER_MIME))

    def _clamp_drop_index(self, index: int) -> int:
        """运行中只有未执行段可编辑：插入强调位置也钳制到可编辑段起点之后。"""
        return max(self._editable_from, min(int(index), self.count()))

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        mime = event.mimeData()
        if not self._has_payload(mime):
            event.ignore()
            return
        self._set_drop_index(
            self._clamp_drop_index(self._insertion_index(
                event.position().toPoint())),
            external=self._drop_external_for(mime))
        event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        mime = event.mimeData()
        if not self._has_payload(mime):
            event.ignore()
            return
        self._set_drop_index(
            self._clamp_drop_index(self._insertion_index(
                event.position().toPoint())),
            external=self._drop_external_for(mime))
        event.acceptProposedAction()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self._set_drop_index(None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        mime = event.mimeData()
        if not self._has_payload(mime):
            event.ignore()
            return
        pos = event.position().toPoint()
        insertion = self._insertion_index(pos)
        self._set_drop_index(None)
        count = len(self._entries)
        if mime.hasFormat(PRESET_REORDER_MIME):
            try:
                from_index = int(bytes(mime.data(PRESET_REORDER_MIME)).decode("utf-8"))
            except (TypeError, ValueError):
                event.ignore()
                return
            if 0 <= from_index < count and from_index >= self._editable_from:
                insertion = max(self._editable_from, min(insertion, count))
                # 删除源行后插入位置左移一位（若插在源行之后）
                to_index = insertion - 1 if insertion > from_index else insertion
                to_index = max(self._editable_from, min(to_index, count - 1))
                if to_index != from_index:
                    # QDrag.exec 返回后再让页面重建列表（避免拖拽期间删除手柄控件）
                    QTimer.singleShot(
                        0, lambda f=int(from_index), t=int(to_index):
                        self.move_requested.emit(f, t))
            event.acceptProposedAction()
            return
        try:
            name = bytes(mime.data(PRESET_TASK_MIME)).decode("utf-8")
        except (TypeError, ValueError):
            event.ignore()
            return
        insertion = max(self._editable_from, min(insertion, count))
        if name:
            QTimer.singleShot(
                0, lambda n=str(name), i=int(insertion):
                self.task_dropped.emit(n, i))
        event.acceptProposedAction()

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        painter = QPainter(self.viewport())
        if not self._entries:
            painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
            font = QFont(self.font())
            font.setPixelSize(px(12))
            painter.setFont(font)
            painter.drawText(
                self.viewport().rect().adjusted(px(12), px(8), -px(12), -px(8)),
                int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap),
                self._empty_text)
        painter.end()


class PresetTaskTree(QTreeWidget):
    """预设模式任务树：全任务、无开关、可拖到队列（点击仍打开任务参数）。"""

    GROUP_ORDER = ["每日", "每周", "每月", "周期", "活动", "任务"]

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._task_names: set[str] = set()
        self.setHeaderHidden(True)
        self.setFrameShape(QTreeWidget.Shape.NoFrame)
        self.setIndentation(px(12))
        self.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Qt 的拖拽启动要求可选中项（NoSelection 下 startDrag 不会被调用）；
        # 用 SingleSelection + 透明高亮保持"不显示选中底色"的视觉，同时支持拖入队列。
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Highlight,
                         QColor(*SEMANTIC_RGBA["transparent"]))
        palette.setColor(QPalette.ColorRole.HighlightedText, QColor(COLORS["text"]))
        self.setPalette(palette)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.setDragDropOverwriteMode(False)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        # NoSelection 下仍显式记录当前项，保证默认拖拽从鼠标按下的任务开始
        item = self.itemAt(event.position().toPoint())
        if item is not None:
            self.setCurrentItem(item)
        super().mousePressEvent(event)

    @staticmethod
    def mime_for_item(item: QTreeWidgetItem | None) -> QMimeData | None:
        """任务子项 → 拖入队列的 MIME（分组根节点/非法项返回 None，测试可直接断言）。"""
        if item is None:
            return None
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not (isinstance(data, tuple) and len(data) == 2
                and data[0] == "task"):
            return None
        name = str(data[1] or "")
        if not name:
            return None
        mime = QMimeData()
        mime.setData(PRESET_TASK_MIME, name.encode("utf-8"))
        return mime

    def startDrag(self, supported_actions) -> None:  # noqa: N802
        mime = self.mime_for_item(self.currentItem())
        if mime is None:
            return
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.CopyAction)


__all__ = [
    "PRESET_REORDER_MIME", "PRESET_TASK_MIME", "PresetQueueList",
    "PresetQueueRow", "PresetTaskTree", "QueueDragHandle",
    "QueueDropIndicator",
]
