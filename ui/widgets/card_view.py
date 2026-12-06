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

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CardWall")
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setFlow(QListView.Flow.LeftToRight)
        self.setWrapping(True)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        # 自己定网格尺寸（含间距），否则 IconMode 会把 spacing 算两次，1300 宽只能放 3 列
        self.setSpacing(0)
        self.setGridSize(QSize(CARD_W + px(14), CARD_H + px(14)))
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QListView.Shape.NoFrame)
        self.setMouseTracking(True)          # 悬停描边需要
        self.setItemDelegate(CardDelegate(self))
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)
        self.clicked.connect(self._on_clicked)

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
