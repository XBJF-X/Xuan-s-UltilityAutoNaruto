# -*- coding: utf-8 -*-
"""通用表格模型（任务列表 / 日志 / 更新提交列表共用）。

Qt 的 Model/View 天生虚拟化：**只渲染视口内的行**，所以任务列表 40 行、
日志 800 行都不会像用 DOM 堆出来那样线性吃内存。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QColor, QFont


class SimpleTableModel(QAbstractTableModel):
    """二维表模型：`rows` 为 list[list[Any]]，可整体替换或增量追加。"""

    def __init__(self, headers: Sequence[str], rows: Iterable[Sequence[Any]] | None = None,
                 parent=None) -> None:
        super().__init__(parent)
        self._headers = list(headers)
        self._rows: list[list[Any]] = [list(r) for r in (rows or [])]
        #: 列 -> 颜色函数（按行数据返回 QColor/None），用于日志级别染色
        self.colorizers: dict[int, Any] = {}
        #: 列 -> 对齐方式
        self.alignments: dict[int, Qt.AlignmentFlag] = {}

    # ---- 只读接口 ----
    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            if 0 <= section < len(self._headers):
                return self._headers[section]
        return None

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        col = index.column()
        value = row[col] if col < len(row) else ""
        if role == Qt.ItemDataRole.DisplayRole:
            return "" if value is None else str(value)
        if role == Qt.ItemDataRole.ForegroundRole:
            fn = self.colorizers.get(col)
            if fn is not None:
                return fn(value, row)
        if role == Qt.ItemDataRole.TextAlignmentRole and col in self.alignments:
            return int(self.alignments[col])
        if role == Qt.ItemDataRole.FontRole and col == 0:
            font = QFont()
            font.setBold(True)
            return font
        return None

    # ---- 写入接口 ----
    def set_rows(self, rows: Iterable[Sequence[Any]]) -> None:
        self.beginResetModel()
        self._rows = [list(r) for r in rows]
        self.endResetModel()

    def append_row(self, row: Sequence[Any], max_rows: int = 0) -> None:
        """追加一行；`max_rows > 0` 时保留尾部（日志面板的环形上限）。"""
        n = len(self._rows)
        self.beginInsertRows(QModelIndex(), n, n)
        self._rows.append(list(row))
        self.endInsertRows()
        if max_rows and len(self._rows) > max_rows:
            drop = len(self._rows) - max_rows
            self.beginRemoveRows(QModelIndex(), 0, drop - 1)
            del self._rows[:drop]
            self.endRemoveRows()

    def row(self, index: int) -> list[Any]:
        return list(self._rows[index])

    def rows(self) -> list[list[Any]]:
        return [list(r) for r in self._rows]

    def set_colorizer(self, column: int, fn) -> None:
        self.colorizers[column] = fn


def level_color(level: str) -> QColor:
    """日志级别配色（与 LogPanel.vue 的语义一致）。"""
    from ui.resources.theme import COLORS

    level = (level or "").upper()
    if level.startswith("ERR") or level.startswith("CRIT"):
        return QColor(COLORS["danger"])
    if level.startswith("WARN"):
        return QColor(COLORS["warning"])
    if level.startswith("DEBUG"):
        return QColor(COLORS["text_tertiary"])
    return QColor(COLORS["success"])
