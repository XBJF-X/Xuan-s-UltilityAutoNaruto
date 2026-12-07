# -*- coding: utf-8 -*-
"""键位配置弹窗：截图背景 + 10 个可拖拽点（还原前端的 KeyMapConfiguration）。

规则（用户明确要求）：

* **没有设备 / 拿不到截图时不允许编辑** —— 直接提示"请启动模拟器并进入训练场的
  键位编辑页"，不提供"盲摆"模式；
* 打开前先 ``POST /api/scheduler/precheck/{id}``（原前端同款预检，避免参数错时进去卡住）；
* 坐标存的是 **1600×900 参考系**（与配置里的 ``键位`` 一致），屏幕上按截图实际尺寸等比换算。
"""

from __future__ import annotations

import base64

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QPainter, QPixmap
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from ui.resources.theme import COLORS, px
from ui.widgets.common import text_button

REF_W, REF_H = 1600, 900
KEY_COUNT = 10
KEY_SIZE = px(44)


class _KeyButton(QPushButton):
    """一个可拖拽的键位圆钮（1~10）。"""

    def __init__(self, index: int, parent: QWidget) -> None:
        super().__init__(str(index + 1), parent)
        self.index = index
        self.setFixedSize(KEY_SIZE, KEY_SIZE)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setStyleSheet(
            f"QPushButton {{ border-radius: {KEY_SIZE // 2}px;"
            f" background: rgba(22,119,255,0.85); color: #ffffff;"
            f" border: 2px solid #ffffff; font-weight: 700; }}")
        self._drag_offset = QPoint()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.position().toPoint()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            return
        parent = self.parentWidget()
        pos = self.mapToParent(event.position().toPoint()) - self._drag_offset
        x = max(0, min(parent.width() - self.width(), pos.x()))
        y = max(0, min(parent.height() - self.height(), pos.y()))
        self.move(x, y)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        super().mouseReleaseEvent(event)


class _Board(QWidget):
    """截图画布：背景图 + 10 个键位钮。"""

    def __init__(self, pixmap: QPixmap, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pixmap = pixmap
        self.setFixedSize(pixmap.size())
        self.keys = [_KeyButton(i, self) for i in range(KEY_COUNT)]

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawPixmap(0, 0, self._pixmap)

    def apply_keymap(self, keymap: list) -> None:
        """已有键位（1600×900 坐标）→ 按画布尺寸等比还原。"""
        width, height = self.width(), self.height()
        for index, button in enumerate(self.keys):
            point = keymap[index] if isinstance(keymap, list) and index < len(keymap) else None
            try:
                cx = float(point[0])
                cy = float(point[1])
            except (TypeError, IndexError, ValueError):
                cx, cy = REF_W / 2, REF_H / 2
            x = int(cx * width / REF_W) - button.width() // 2
            y = int(cy * height / REF_H) - button.height() // 2
            button.move(max(0, min(width - button.width(), x)),
                        max(0, min(height - button.height(), y)))

    def keymap(self) -> list:
        """画布坐标 → 1600×900 参考系。"""
        width = max(1, self.width())
        height = max(1, self.height())
        result = []
        for button in self.keys:
            cx = button.x() + button.width() / 2
            cy = button.y() + button.height() / 2
            result.append([round(cx * REF_W / width), round(cy * REF_H / height)])
        return result


class KeymapDialog(QDialog):
    """打开前必须拿到截图；拿不到就拒绝（并给出操作指引）。"""

    saved = Signal(list)

    def __init__(self, config_id: str, keymap: list, http=None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("键位配置")
        self.resize(px(900), px(600))
        self.config_id = config_id
        self._http = http
        self._keymap = keymap if isinstance(keymap, list) else []
        self._board: _Board | None = None
        self._precheck_ok = False

        root = QVBoxLayout(self)
        root.setContentsMargins(px(14), px(12), px(14), px(12))
        root.setSpacing(px(8))

        title = QLabel("键位配置")
        title.setProperty("role", "title")
        root.addWidget(title)
        self.hint = QLabel("正在检查设备…")
        self.hint.setProperty("role", "tertiary")
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)

        self.canvas = QLabel("")
        self.canvas.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.canvas.setMinimumSize(px(320), px(200))
        root.addWidget(self.canvas, 1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        cancel = text_button("关闭")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        self.save_btn = text_button("保存键位", "CheckCircleOutlined", "primary")
        self.save_btn.setEnabled(False)
        self.save_btn.clicked.connect(self._on_save)
        footer.addWidget(self.save_btn)
        root.addLayout(footer)

        if self._http is None:
            self.hint.setText("未连接后端，无法打开键位配置")
            return
        self._http.json_ready.connect(self._on_json)
        self._http.failed.connect(self._on_failed)

    # ---------------------------------------------------------------- 流程
    def start(self) -> None:
        """先预检，再取截图（由调用方 show 之后调用）。"""
        self.hint.setText("正在检查串口/截图参数…")
        self._http.post(f"/api/scheduler/precheck/{self.config_id}", timeout=60.0)

    def _on_json(self, path: str, data) -> None:
        route = path.split("?")[0]
        # 注意是 /precheck/{config_id}，不能用 endswith("/precheck") 判
        if "/precheck" in route:
            errors = [str(x) for x in (data or {}).get("errors") or []]
            if errors:
                self._refuse("；".join(errors))
                return
            self._precheck_ok = True
            self.hint.setText("正在获取设备截图…")
            self._http.get(f"/api/device/{self.config_id}/screenshot", timeout=60.0)
            return
        if route.endswith("/screenshot"):
            # 后端返回的是 JSON：{"image": "<base64 PNG>"}（不是原始图片字节）
            self._on_screenshot(data if isinstance(data, dict) else {})

    def _on_screenshot(self, data: dict) -> None:
        encoded = str(data.get("image") or "")
        if not encoded:
            self._refuse("截图接口未返回图像")
            return
        try:
            payload = base64.b64decode(encoded)
        except (ValueError, TypeError):
            self._refuse("截图解码失败（base64 非法）")
            return
        pixmap = QPixmap()
        if not pixmap.loadFromData(payload):
            self._refuse("截图解码失败")
            return
        if pixmap.isNull() or pixmap.width() < 100:
            self._refuse("截图尺寸异常")
            return
        board = _Board(pixmap, self)
        self._board = board
        board.apply_keymap(self._keymap)
        self.canvas.setParent(None)
        self.layout().replaceWidget(self.canvas, board)
        self.canvas.deleteLater()
        self.canvas = board
        self.hint.setText(
            f"拖动 1~{KEY_COUNT} 号键位到训练场对应按钮上，然后点「保存键位」"
            f"（参考坐标 {REF_W}×{REF_H}）")
        self.save_btn.setEnabled(True)

    def _on_failed(self, path: str, message: str) -> None:
        route = path.split("?")[0]
        if "/precheck" in route or "/screenshot" in route:
            self._refuse(message)

    def _refuse(self, reason: str) -> None:
        self.save_btn.setEnabled(False)
        self.hint.setText(
            f"无法打开键位配置：{reason}\n"
            "请先启动模拟器、进入游戏，并打开到**训练场的键位编辑页**后再试。")

    # ---------------------------------------------------------------- 保存
    def _on_save(self) -> None:
        if self._board is None or self._http is None:
            return
        keymap = self._board.keymap()
        self._http.put(f"/api/configs/{self.config_id}/setting",
                       {"key": "键位", "value": keymap})
        self.saved.emit(keymap)
        self.accept()


__all__ = ["KeymapDialog", "REF_W", "REF_H", "KEY_COUNT", "COLORS"]
