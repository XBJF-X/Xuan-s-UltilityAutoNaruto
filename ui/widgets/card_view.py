# -*- coding: utf-8 -*-
"""卡片墙：``QListView``（IconMode，自动换行）+ 自绘 delegate。

实测收益（docs/ui-qt-full-rewrite-plan.md §10.7）：同样是 6 张卡，
一行一个 QWidget 要 187~195MB 工作集，本实现只要 74.4MB / 私有 36MB；
并且视图只绘制**可视卡片**，配置数量增长（几十上百个）也不会线性吃内存。
"""

from __future__ import annotations

from PySide6.QtCore import (
    QAbstractListModel, QItemSelectionModel, QModelIndex, QRect, QSize, Qt, Signal,
)
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QListView, QMenu, QStyle, QStyledItemDelegate, QWidget,
)

from ui.resources import icons
from ui.resources.theme import COLORS, px
from ui.widgets.cards import (
    ACCOUNT_ACTIONS, CARD_MODE_LARGE, CARD_MODE_SMALL, PRESET_ACTIONS,
    CardData, card_metrics, draw_card, normalize_card_mode,
)

DATA_ROLE = Qt.ItemDataRole.UserRole + 1


class CardModel(QAbstractListModel):
    """卡片模型：只存 ``CardData``，绘制交给 delegate（没有任何子控件）。"""

    def __init__(self, cards: list[CardData] | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._cards: list[CardData] = list(cards or [])

    # ---- Qt 接口 ----
    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._cards)

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self._cards):
            return None
        card = self._cards[index.row()]
        if role == DATA_ROLE:
            return card
        if role == Qt.ItemDataRole.DisplayRole:
            return card.name
        if role == Qt.ItemDataRole.ToolTipRole:
            text = f"{card.name}（{card.id}）"
            if getattr(card, "is_invalid", False):
                text += f" · 配置损坏（只读）：{card.load_error or '配置文件损坏'}"
                return text
            if card.failed_count > 0 or card.failed_label:
                label = card.failed_label or "任务失败"
                text += f" · 失败：{label}"
                if card.failed_count > 1:
                    text += f"（{card.failed_count} 项）"
            return text
        return None

    # ---- 写入 ----
    def set_cards(self, cards: list[CardData]) -> None:
        self.beginResetModel()
        self._cards = list(cards)
        self.endResetModel()

    def update_card(self, card: CardData) -> None:
        for row, existing in enumerate(self._cards):
            if existing.id == card.id:
                self._cards[row] = card
                idx = self.index(row, 0)
                self.dataChanged.emit(idx, idx, [DATA_ROLE, Qt.ItemDataRole.DisplayRole])
                return

    def insert_card(self, card: CardData) -> None:
        """追加一张卡（新建/复制配置），不触发整表 reset。"""
        row = len(self._cards)
        self.beginInsertRows(QModelIndex(), row, row)
        self._cards.append(card)
        self.endInsertRows()

    def remove_card(self, card_id: str) -> bool:
        """按 id 删除一张卡（删除配置），不触发整表 reset。"""
        for row, existing in enumerate(self._cards):
            if existing.id == card_id:
                self.beginRemoveRows(QModelIndex(), row, row)
                self._cards.pop(row)
                self.endRemoveRows()
                return True
        return False

    def card_at(self, row: int) -> CardData | None:
        if 0 <= row < len(self._cards):
            return self._cards[row]
        return None

    def cards(self) -> list[CardData]:
        return list(self._cards)

    def ids(self) -> list[str]:
        return [c.id for c in self._cards]


class CardDelegate(QStyledItemDelegate):
    def __init__(self, parent=None, mode: str = CARD_MODE_LARGE) -> None:
        super().__init__(parent)
        self._mode = normalize_card_mode(mode)

    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        self._mode = normalize_card_mode(mode)

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        m = card_metrics(self._mode)
        return QSize(m.width, m.height)

    def paint(self, painter: QPainter, option, index) -> None:
        card = index.data(DATA_ROLE)
        if not isinstance(card, CardData):
            return
        m = card_metrics(self._mode)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        rect = QRect(option.rect.left(), option.rect.top(), m.width, m.height)
        draw_card(painter, rect, card, hovered=hovered, selected=selected,
                  mode=self._mode)


class CardView(QListView):
    """卡片墙视图：单击选中、双击进详情、右键菜单（对全部选中卡生效）。"""

    #: 双击卡片（进入详情）
    card_activated = Signal(str)
    #: 右键菜单动作：选中卡片 id 列表 + 动作 key（单卡时列表长度为 1）
    card_action = Signal(list, str)
    #: 卡片档位切换（large / medium / small）
    size_mode_changed = Signal(str)
    #: 卡片之间的最小/最大间距（按视口宽度自适应，见 `_update_grid`）
    MIN_GAP = px(8)
    MAX_GAP = px(24)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._size_mode = CARD_MODE_LARGE
        self.setObjectName("CardWall")
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setFlow(QListView.Flow.LeftToRight)
        self.setWrapping(True)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        # 自己定网格尺寸（含间距），否则 IconMode 会把 spacing 算两次
        self.setSpacing(0)
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QListView.Shape.NoFrame)
        self.setContentsMargins(0, 0, 0, 0)
        self.viewport().setContentsMargins(0, 0, 0, 0)
        self.setMouseTracking(True)          # 悬停描边需要
        self._card_delegate = CardDelegate(self, self._size_mode)
        self.setItemDelegate(self._card_delegate)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)
        self.doubleClicked.connect(self._on_double_clicked)
        self._action_gate = None        # (card, action) -> (enabled, reason)
        self._launch_busy_checker = None  # (config_id) -> bool（一键启动中显示停止）
        self.verticalScrollBar().rangeChanged.connect(self._on_scroll_range_changed)
        self._update_grid()

    def set_action_gate(self, gate) -> None:
        """由主窗口注入右键菜单门禁（启动前检查模拟器/火影状态）。"""
        self._action_gate = gate

    def set_launch_busy_checker(self, checker) -> None:
        """注入一键启动占用查询：进行中把菜单“一键启动”改名为“停止一键启动”。"""
        self._launch_busy_checker = checker

    # ---- 卡片档位 ----
    def size_mode(self) -> str:
        return self._size_mode

    def card_metrics(self):
        return card_metrics(self._size_mode)

    @property
    def preview_enabled(self) -> bool:
        """小档（无预览）时卡片墙不应再请求缩略图/实时画面。"""
        return self._size_mode != CARD_MODE_SMALL

    def set_size_mode(self, mode: str) -> None:
        """切换大/中/小三档：更新 delegate 尺寸、网格与布局，尽量保留选中。"""
        normalized = normalize_card_mode(mode)
        if normalized == self._size_mode:
            return
        self._size_mode = normalized
        self._card_delegate.set_mode(normalized)
        self._update_grid()
        # QListView 会缓存 item size / 布局；切档后主动重排一次（保留选中集合）。
        self.doItemsLayout()
        self.viewport().update()
        self.size_mode_changed.emit(normalized)

    # ---- 网格自适应 ----
    def _update_grid(self) -> None:
        """按**可用宽度**算列间距。

        用户反馈：滚动条占掉一块宽度后，最小宽度下只能放 2 张卡。这里不用固定间距，
        而是"能放几列就放几列，剩余宽度平均分配成间距"，卡片尺寸本身不变。

        注意：必须**预留滚动条宽度**。只看 `viewport().width()` 会自激——算完 3 列后
        滚动条出现、viewport 变窄，实际只排得下 2 列（正是用户看到的现象）。
        """
        # 用"视口宽 - 滚动条宽"做可用宽度：只看 viewport 会在滚动条首次出现时算错
        # （960 算 3 列，实际只有 948），最后一列被压到滚动条下面，看起来就像"只能放 2 张"。
        bar_w = self.verticalScrollBar().sizeHint().width()
        m = card_metrics(self._size_mode)
        card_w, card_h = m.width, m.height
        avail = self.viewport().width()
        if avail <= 0:
            avail = self.width() - bar_w - self.frameWidth() * 2
        if avail <= 0:
            self.setGridSize(QSize(card_w + self.MIN_GAP, card_h + self.MIN_GAP))
            return
        # 再留 4px 余量：整好整除时 Qt 会把最后一列换行
        avail = max(1, avail - bar_w - 4)
        columns = max(1, avail // (card_w + self.MIN_GAP))
        gap = int((avail - columns * card_w) / columns)
        gap = max(self.MIN_GAP, min(self.MAX_GAP, gap))
        size = QSize(card_w + gap, card_h + gap)
        if size != self.gridSize():          # 避免 rangeChanged → 再算 → 死循环
            self.setGridSize(size)

    def _on_scroll_range_changed(self, _min: int, _max: int) -> None:
        """滚动条出现/消失会改变可视宽度：重新算一次，否则最后一列会被压到滚动条下。"""
        self._update_grid()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_grid()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._update_grid()

    # ---- 对外 ----
    def set_cards(self, cards: list[CardData]) -> None:
        model = self.model()
        if isinstance(model, CardModel):
            keep = self.selected_ids()          # 刷新（配置重载）后尽量保持选中
            model.set_cards(cards)
            self._select_ids(keep)
            self.scrollToTop()

    def selected_ids(self) -> list[str]:
        """按行序返回当前选中卡片 id（批量动作用）。"""
        model = self.model()
        if not isinstance(model, CardModel):
            return []
        selection = self.selectionModel()
        if selection is None:
            return []
        ids = []
        for index in sorted(selection.selectedIndexes(), key=lambda i: i.row()):
            card = model.card_at(index.row())
            if card is not None:
                ids.append(card.id)
        return ids

    def clear_selection(self) -> None:
        selection = self.selectionModel()
        if selection is not None:
            selection.clear()

    def _select_ids(self, ids: list[str]) -> None:
        """按 id 恢复选中（找不到的行自然跳过）。"""
        model = self.model()
        selection = self.selectionModel()
        if not isinstance(model, CardModel) or selection is None or not ids:
            return
        wanted = set(ids)
        flags = QItemSelectionModel.SelectionFlag.Select
        for row, card in enumerate(model.cards()):
            if card.id in wanted:
                selection.select(model.index(row, 0), flags)
        selected = self.selected_ids()
        if selected:
            last = model.index(len(selected) - 1, 0)
            for row, card in enumerate(model.cards()):
                if card.id == selected[-1]:
                    last = model.index(row, 0)
                    break
            selection.setCurrentIndex(last, QItemSelectionModel.SelectionFlag.NoUpdate)

    def update_card(self, card: CardData) -> None:
        model = self.model()
        if isinstance(model, CardModel):
            model.update_card(card)

    def add_card(self, card: CardData) -> None:
        model = self.model()
        if isinstance(model, CardModel):
            model.insert_card(card)

    def remove_card(self, card_id: str) -> bool:
        model = self.model()
        if isinstance(model, CardModel):
            return model.remove_card(card_id)
        return False

    def card(self, row: int) -> CardData | None:
        model = self.model()
        return model.card_at(row) if isinstance(model, CardModel) else None

    # ---- 内部 ----
    def _on_double_clicked(self, index: QModelIndex) -> None:
        card = index.data(DATA_ROLE)
        if isinstance(card, CardData):
            self.card_activated.emit(card.id)

    #: 多选时不允许的"需要单个输入"的动作（用户确认：置灰 + tooltip 原因）
    SINGLE_ONLY_ACTIONS = {
        "rename": "多选时不支持重命名（请单选后操作）",
        "schedule_start": "多选时不支持预约启动（请单选后操作）",
        "open_log": "多选时不支持日志打包（请单选后操作）",
    }

    #: 非"未启动"状态：右键只显示暂停（用户 2026-12-09 反馈 4）
    RUNNING_STATES = {"running", "starting", "stopping"}

    @classmethod
    def _start_pause_mode(cls, cards: list[CardData]) -> str:
        """按选中卡片状态返回 start / pause / mixed。"""
        states = {str(getattr(c, "state", "idle") or "idle") for c in cards}
        running = states & cls.RUNNING_STATES
        if running and len(running) == len(states):
            return "pause"
        if not running:
            return "start"
        return "mixed"

    def _selected_action_targets(self, index: QModelIndex) -> list[str]:
        """右键点在哪张卡上：若它不在选中集合里，先把它变成唯一选中。"""
        model = self.model()
        if not isinstance(model, CardModel):
            return []
        card = index.data(DATA_ROLE) if index.isValid() else None
        selection = self.selectionModel()
        if isinstance(card, CardData) and selection is not None:
            if not selection.isSelected(index):
                selection.setCurrentIndex(
                    index, QItemSelectionModel.SelectionFlag.ClearAndSelect)
        ids = self.selected_ids()
        if not ids and isinstance(card, CardData):
            ids = [card.id]
        return ids

    def _aggregate_gate(self, cards: list[CardData], key: str) -> tuple[bool, str]:
        """批量动作门禁：任一卡不满足就整项置灰（原因取第一张卡的）。"""
        if not callable(self._action_gate):
            return True, ""
        for card in cards:
            try:
                enabled, reason = self._action_gate(card, key)
            except Exception:                   # 门禁实现出错不能连菜单都打不开
                enabled, reason = True, ""
            if not enabled:
                return False, reason
        return True, ""

    def build_menu(self, index: QModelIndex) -> QMenu | None:
        """构造右键菜单（不 exec，便于回归测试直接检查可用状态/tooltip）。"""
        card = index.data(DATA_ROLE) if index.isValid() else None
        if not isinstance(card, CardData):
            return None
        ids = self._selected_action_targets(index)
        model = self.model()
        cards = [c for c in (model.cards() if isinstance(model, CardModel) else [])
                 if c.id in set(ids)]
        if not cards:
            return None
        menu = QMenu(self)
        menu.addSection(f"已选 {len(ids)} 张")
        items = PRESET_ACTIONS if card.kind == "preset" else ACCOUNT_ACTIONS
        invalid_selected = [c for c in cards if getattr(c, "is_invalid", False)]
        for key, text, icon_name in items:
            if key is None:
                menu.addSeparator()
                continue
            # 启动/暂停按当前调度器状态只展示一个（用户 2026-12-09 反馈 4）
            if key in ("start", "pause"):
                mode = self._start_pause_mode(cards)
                if mode == "start" and key == "pause":
                    continue
                if mode == "pause" and key == "start":
                    continue
            emit_key = key
            label = text
            shown_icon = icon_name
            if key == "launch_chain" and callable(self._launch_busy_checker):
                busy = False
                for card_item in cards:
                    try:
                        if self._launch_busy_checker(card_item.id):
                            busy = True
                            break
                    except Exception:       # 检查失败不能挡住停止入口
                        busy = False
                if busy:
                    emit_key = "stop_launch_chain"
                    label = "停止一键启动"
                    shown_icon = "CloseOutlined"
            action = menu.addAction(
                icons.icon(shown_icon or "", COLORS["text_secondary"], px(16)), label)
            action.triggered.connect(
                lambda _=False, k=emit_key: self.card_action.emit(ids, k))
            if invalid_selected and key not in ("delete", "open_log"):
                action.setEnabled(False)
                action.setToolTip("配置损坏（只读）：请先「重置损坏配置」")
                continue
            if key in ("start", "pause") and self._start_pause_mode(cards) == "mixed":
                action.setEnabled(False)
                action.setToolTip("所选配置状态不一致，请单独操作")
            # 多选：需要单个输入的动作置灰（用户确认：悬停提示原因，不额外展示）
            if len(ids) > 1 and key in self.SINGLE_ONLY_ACTIONS:
                action.setEnabled(False)
                action.setToolTip(self.SINGLE_ONLY_ACTIONS[key])
                continue
            # 门禁：一键启动进行中/条件未满足时置灰，并把原因挂在 tooltip 上
            if key == "pause" and any(
                    str(getattr(c, "state", "")) == "stopping" for c in cards):
                action.setEnabled(False)
                action.setToolTip("正在停止调度器，请稍候")
                continue
            enabled, reason = self._aggregate_gate(cards, emit_key)
            if not enabled:
                action.setEnabled(False)
                if reason:
                    action.setToolTip(reason)
        if invalid_selected and len(invalid_selected) == len(cards):
            menu.addSeparator()
            reset = menu.addAction(
                icons.icon("RestartAltOutlined", COLORS["danger"], px(16)),
                "重置损坏配置")
            reset.triggered.connect(
                lambda _=False: self.card_action.emit(ids, "reset_corrupt"))
        return menu

    def _show_menu(self, pos) -> None:
        index = self.indexAt(pos)
        menu = self.build_menu(index)
        if menu is None:
            if not self.indexAt(pos).isValid():
                self.clear_selection()          # 点空白处：取消选择
            return
        menu.exec(self.viewport().mapToGlobal(pos))


def cards_from_configs(configs: list[dict]) -> list[CardData]:
    """``GET /api/configs`` 的返回 → 卡片数据（状态先按"未启动"）。"""
    cards: list[CardData] = []
    for cfg in configs or []:
        cfg_id = str(cfg.get("id") or "")
        if not cfg_id:
            continue
        kind = "preset" if str(cfg.get("config_type") or "") == "临时" else "account"
        count = 0
        try:
            count = max(0, int(cfg.get("preset_queue_count") or 0))
        except (TypeError, ValueError):
            count = 0
        card = CardData(
            cfg_id, str(cfg.get("username") or cfg_id), kind,
            task_count=count if kind == "preset" else 0,
            progress=(f"共 {count} 个任务" if kind == "preset" else ""),
            load_state=str(cfg.get("load_state") or "ok"),
            load_error=str(cfg.get("load_error") or ""),
        )
        if card.is_invalid:
            card.state = "error"
            card.failed_label = "配置损坏（只读）"
        cards.append(card)
    return cards
