# -*- coding: utf-8 -*-
"""卡片墙：``QListView``（IconMode，自动换行）+ 自绘 delegate。

实测收益（docs/ui-qt-full-rewrite-plan.md §10.7）：同样是 6 张卡，
一行一个 QWidget 要 187~195MB 工作集，本实现只要 74.4MB / 私有 36MB；
并且视图只绘制**可视卡片**，配置数量增长（几十上百个）也不会线性吃内存。
"""

from __future__ import annotations

from PySide6.QtCore import QAbstractListModel, QModelIndex, QRect, QSize, Qt, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QListView, QMenu, QStyle, QStyledItemDelegate, QWidget,
)

from ui.resources import icons
from ui.resources.theme import COLORS, px
from ui.widgets.cards import (
    ACCOUNT_ACTIONS, CARD_H, CARD_W, PRESET_ACTIONS, CardData, draw_card,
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
            return f"{card.name}（{card.id}）"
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

    def card_at(self, row: int) -> CardData | None:
        if 0 <= row < len(self._cards):
            return self._cards[row]
        return None

    def cards(self) -> list[CardData]:
        return list(self._cards)

    def ids(self) -> list[str]:
        return [c.id for c in self._cards]


class CardDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(CARD_W, CARD_H)

    def paint(self, painter: QPainter, option, index) -> None:
        card = index.data(DATA_ROLE)
        if not isinstance(card, CardData):
            return
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        rect = QRect(option.rect.left(), option.rect.top(), CARD_W, CARD_H)
        draw_card(painter, rect, card, hovered=hovered, selected=selected)


class CardView(QListView):
    """卡片墙视图：点击进详情，右键出菜单，悬停描边。"""

    card_clicked = Signal(str)
    card_action = Signal(str, str)
    #: 卡片之间的最小/最大间距（按视口宽度自适应，见 `_update_grid`）
    MIN_GAP = px(8)
    MAX_GAP = px(24)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CardWall")
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setFlow(QListView.Flow.LeftToRight)
        self.setWrapping(True)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        # 自己定网格尺寸（含间距），否则 IconMode 会把 spacing 算两次
        self.setSpacing(0)
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QListView.Shape.NoFrame)
        self.setContentsMargins(0, 0, 0, 0)
        self.viewport().setContentsMargins(0, 0, 0, 0)
        self.setMouseTracking(True)          # 悬停描边需要
        self.setItemDelegate(CardDelegate(self))
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)
        self.clicked.connect(self._on_clicked)
        self._action_gate = None        # (card, action) -> (enabled, reason)
        self.verticalScrollBar().rangeChanged.connect(self._on_scroll_range_changed)
        self._update_grid()

    def set_action_gate(self, gate) -> None:
        """由主窗口注入右键菜单门禁（启动前检查模拟器/火影状态）。"""
        self._action_gate = gate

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
        avail = self.viewport().width()
        if avail <= 0:
            avail = self.width() - bar_w - self.frameWidth() * 2
        if avail <= 0:
            self.setGridSize(QSize(CARD_W + self.MIN_GAP, CARD_H + self.MIN_GAP))
            return
        # 再留 4px 余量：整好整除时 Qt 会把最后一列换行
        avail = max(1, avail - bar_w - 4)
        columns = max(1, avail // (CARD_W + self.MIN_GAP))
        gap = int((avail - columns * CARD_W) / columns)
        gap = max(self.MIN_GAP, min(self.MAX_GAP, gap))
        size = QSize(CARD_W + gap, CARD_H + gap)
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
            model.set_cards(cards)
            self.scrollToTop()

    def update_card(self, card: CardData) -> None:
        model = self.model()
        if isinstance(model, CardModel):
            model.update_card(card)

    def card(self, row: int) -> CardData | None:
        model = self.model()
        return model.card_at(row) if isinstance(model, CardModel) else None

    # ---- 内部 ----
    def _on_clicked(self, index: QModelIndex) -> None:
        card = index.data(DATA_ROLE)
        if isinstance(card, CardData):
            self.card_clicked.emit(card.id)

    def _show_menu(self, pos) -> None:
        index = self.indexAt(pos)
        card = index.data(DATA_ROLE) if index.isValid() else None
        if not isinstance(card, CardData):
            return
        menu = QMenu(self)
        items = PRESET_ACTIONS if card.kind == "preset" else ACCOUNT_ACTIONS
        for key, text, icon_name in items:
            if key is None:
                menu.addSeparator()
                continue
            action = menu.addAction(
                icons.icon(icon_name or "", COLORS["text_secondary"], 16), text)
            action.triggered.connect(lambda _=False, k=key: self.card_action.emit(card.id, k))
            # 门禁：一键启动进行中/条件未满足时置灰，并把原因挂在 tooltip 上
            enabled, reason = True, ""
            if callable(self._action_gate):
                try:
                    enabled, reason = self._action_gate(card, key)
                except Exception:               # 门禁实现出错不能连菜单都打不开
                    enabled, reason = True, ""
            if not enabled:
                action.setEnabled(False)
                if reason:
                    action.setToolTip(reason)
        menu.exec(self.viewport().mapToGlobal(pos))


def cards_from_configs(configs: list[dict]) -> list[CardData]:
    """``GET /api/configs`` 的返回 → 卡片数据（状态先按"未启动"）。"""
    cards: list[CardData] = []
    for cfg in configs or []:
        cfg_id = str(cfg.get("id") or "")
        if not cfg_id:
            continue
        kind = "preset" if str(cfg.get("config_type") or "") == "临时" else "account"
        cards.append(CardData(cfg_id, str(cfg.get("username") or cfg_id), kind))
    return cards
