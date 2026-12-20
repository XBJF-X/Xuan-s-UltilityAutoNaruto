# -*- coding: utf-8 -*-
"""首页卡片档位选择器：大 / 中 / 小（放在首页顶部行右侧）。"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QButtonGroup, QHBoxLayout, QPushButton, QWidget

from ui.resources.theme import px
from ui.widgets.cards import (
    CARD_MODE_LABELS, CARD_MODES, CARD_MODE_LARGE, normalize_card_mode,
)

_TOOLTIPS = {
    "large": "大：当前档（封面 + 用户名/任务名）",
    "medium": "中：带封面，线性缩小 0.75 倍",
    "small": "小：无预览，紧凑两行（角标 + 用户名 + 任务/进度）",
}


class CardSizeSelector(QWidget):
    """三段式 chip 选择器；自身不读后端，由 MainWindow 负责持久化。"""

    changed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._mode = CARD_MODE_LARGE
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(px(4))
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: dict[str, QPushButton] = {}
        for mode in CARD_MODES:
            btn = QPushButton(CARD_MODE_LABELS[mode])
            btn.setProperty("variant", "chip")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(_TOOLTIPS[mode])
            btn.setAccessibleName(f"卡片大小：{CARD_MODE_LABELS[mode]}")
            btn.clicked.connect(lambda _checked=False, m=mode: self._on_clicked(m))
            self._group.addButton(btn)
            layout.addWidget(btn)
            self._buttons[mode] = btn
        self.set_mode(CARD_MODE_LARGE)

    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        """程序化设置当前档（不发出 changed 信号）。"""
        normalized = normalize_card_mode(mode)
        self._mode = normalized
        btn = self._buttons.get(normalized)
        if btn is not None:
            btn.setChecked(True)

    def _on_clicked(self, mode: str) -> None:
        normalized = normalize_card_mode(mode)
        if normalized == self._mode:
            btn = self._buttons.get(normalized)
            if btn is not None:
                btn.setChecked(True)
            return
        self._mode = normalized
        self.changed.emit(normalized)


__all__ = ["CardSizeSelector"]
