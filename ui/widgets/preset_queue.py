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

from PySide6.QtCore import QMimeData, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QDrag, QFont, QFontMetrics, QPainter, QPalette, QPen,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QHeaderView, QListWidget, QListWidgetItem, QMenu,
    QTreeWidget, QTreeWidgetItem, QWidget,
)

from ui.resources.theme import COLORS, px

PRESET_REORDER_MIME = "application/x-xuan-preset-reorder"
PRESET_TASK_MIME = "application/x-xuan-preset-task"

ROW_H = px(44)

STATUS_TEXT = {
    "waiting": "等待",
    "running": "执行中",
    "done": "已完成",
    "failed": "失败",
    "skipped": "跳过",
}

STATUS_COLORS = {
    "waiting": (COLORS["text_tertiary"], COLORS["surface_alt"]),
    "running": (COLORS["warning"], COLORS["warning_bg"]),
    "done": (COLORS["success"], COLORS["success_bg"]),
    "failed": (COLORS["danger"], COLORS["danger_bg"]),
    "skipped": (COLORS["text_tertiary"], COLORS["surface_alt"]),
}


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
        drag = QDrag(self)
        mime = QMimeData()
        mime.setData(PRESET_REORDER_MIME, str(self._row.index).encode("utf-8"))
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.MoveAction)
        event.accept()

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


class PresetQueueRow(QWidget):
    """单条队列行（自绘）：序号 / 任务名 / 状态或失败标签 / 右侧拖拽手柄。"""

    clicked = Signal(int)
    remove_requested = Signal(int)

    def __init__(self, index: int, entry: dict, editable: bool,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.index = int(index)
        self.entry = dict(entry or {})
        self.editable = bool(editable)
        self._hover = False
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

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.handle.move(max(0, self.width() - self.handle.width() - px(2)),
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
            "QMenu { padding: 2px; } "
            "QMenu::item { padding: 2px 24px 2px 10px; border-radius: 4px; }")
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
        if status == "running":
            bg = QColor(COLORS["primary_bg"])
        elif self._hover:
            bg = QColor(COLORS["surface_alt"])
        else:
            bg = QColor(COLORS["card_bg"])
        painter.fillRect(rect, bg)
        painter.fillRect(QRect(rect.left(), rect.top(), px(3), rect.height()),
                         QColor(fg_status))

        # 序号
        idx_font = QFont(self.font())
        idx_font.setPixelSize(px(12))
        painter.setFont(idx_font)
        painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
        idx_w = px(22)
        idx_rect = QRect(rect.left() + px(8), rect.top(), idx_w, rect.height())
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
        right = rect.right() - handle_w - px(4)
        avail_pill = max(px(40), min(px(130), rect.width() // 2))
        pill_text = pill_metrics.elidedText(pill_text, Qt.TextElideMode.ElideRight,
                                            avail_pill - px(12))
        pill_w = max(px(36), pill_metrics.horizontalAdvance(pill_text) + px(14))
        pill_h = px(20)
        pill_rect = QRect(right - pill_w, rect.top() + (rect.height() - pill_h) // 2,
                          pill_w, pill_h)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(bg_status))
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
        painter.drawText(QRect(name_left, rect.top(), name_w, rect.height()),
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
        self._current_row = -1
        self._empty_text = "从左侧任务树拖任务到此处，组成预设队列（可重复）"
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QListWidget.Shape.NoFrame)
        self.setSpacing(0)
        self.setAcceptDrops(True)
        self.setDragEnabled(False)
        self.setDropIndicatorShown(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.viewport().setAcceptDrops(True)

    # ---------------------------------------------------------------- 数据/状态
    def entries(self) -> list[dict]:
        return [dict(e) for e in self._entries]

    def set_entries(self, entries: list[dict], editable_from: int = 0) -> None:
        """重建行。entries 为条目字典（name/status/label/error）；editable_from 起可编辑。"""
        self._entries = [dict(e) for e in (entries or [])]
        self._editable_from = max(0, min(int(editable_from), len(self._entries)))
        self._current_row = -1
        self._drop_index = None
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
            return px(6)
        index = max(0, min(int(index), count))
        if index >= count:
            rect = self.visualItemRect(self.item(count - 1))
            return rect.bottom() + 1
        rect = self.visualItemRect(self.item(index))
        return rect.top()

    def _set_drop_index(self, index: int | None) -> None:
        self._drop_index = index
        self.viewport().update()

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if not self._has_payload(event.mimeData()):
            event.ignore()
            return
        self._set_drop_index(self._insertion_index(event.position().toPoint()))
        event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if not self._has_payload(event.mimeData()):
            event.ignore()
            return
        self._set_drop_index(self._insertion_index(event.position().toPoint()))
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
        if self._drop_index is not None and self._entries:
            y = self._drop_y(self._drop_index)
            painter.setPen(QPen(QColor(COLORS["primary"]), px(2)))
            painter.drawLine(px(4), y, self.viewport().width() - px(4), y)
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
        palette.setColor(QPalette.ColorRole.Highlight, QColor(0, 0, 0, 0))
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
]
