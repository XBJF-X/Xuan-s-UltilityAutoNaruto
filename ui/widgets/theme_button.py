# -*- coding: utf-8 -*-
"""顶栏日/夜主题切换按钮（左键切换、右键选择跟随系统/浅色/深色）。"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QActionGroup, QContextMenuEvent
from PySide6.QtWidgets import QMenu, QPushButton, QWidget

from ui.resources import icons, theme_manager
from ui.resources.theme import COLORS, px


class ThemeButton(QPushButton):
    """图标按钮：显示当前实际主题；点击进入手动模式并切换。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("variant", "text")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(px(34), px(34))
        self.clicked.connect(self._on_clicked)
        theme_manager.subscribe(self._on_theme_changed)
        self._refresh()

    # ---------------------------------------------------------------- 交互
    def _on_clicked(self) -> None:
        theme_manager.toggle()

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:  # noqa: N802
        menu = QMenu(self)
        group = QActionGroup(menu)
        group.setExclusive(True)
        for label, mode in (("跟随系统", theme_manager.MODE_AUTO),
                            ("浅色", theme_manager.MODE_LIGHT),
                            ("深色", theme_manager.MODE_DARK)):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(theme_manager.current_mode() == mode)
            action.triggered.connect(
                lambda _checked=False, value=mode: theme_manager.set_mode(value))
            group.addAction(action)
        menu.exec(event.globalPos())
        menu.deleteLater()

    # ---------------------------------------------------------------- 刷新
    def _on_theme_changed(self, _mode: str, _resolved: str) -> None:
        self._refresh()

    def _refresh(self) -> None:
        resolved = theme_manager.resolved_theme()
        name = "LightModeOutlined" if resolved == theme_manager.MODE_LIGHT else "DarkModeOutlined"
        self.setIcon(icons.icon(name, COLORS["text_secondary"], px(20)))
        mode_text = {
            theme_manager.MODE_AUTO: "跟随系统",
            theme_manager.MODE_LIGHT: "固定浅色",
            theme_manager.MODE_DARK: "固定深色",
        }.get(theme_manager.current_mode(), "跟随系统")
        theme_text = "浅色" if resolved == theme_manager.MODE_LIGHT else "深色"
        self.setToolTip(
            f"当前：{theme_text}（{mode_text}）\n"
            "左键切换浅色/深色（手动），右键选择跟随系统/浅色/深色")


__all__ = ["ThemeButton"]
