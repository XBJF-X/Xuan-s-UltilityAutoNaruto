# -*- coding: utf-8 -*-
"""键位配置弹窗：截图背景 + 10 个可拖拽点（还原前端的 KeyMapConfiguration）。

规则（用户明确要求）：

* **没有设备 / 拿不到截图时不允许编辑** —— 直接提示"请启动模拟器并进入训练场的
  键位编辑页"，不提供"盲摆"模式；
* 打开前先 ``POST /api/scheduler/precheck/{id}``（原前端同款预检，避免参数错时进去卡住）；
* 坐标存的是 **1600×900 参考系**（与配置里的 ``键位`` 一致），屏幕上按截图实际尺寸等比换算。
"""

from __future__ import annotations

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QPainter, QPixmap
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout,
    QWidget,
)

from ui.api.image import to_pixmap as decode_image
from ui.resources.theme import COLORS, px
from ui.widgets.common import text_button
from ui.widgets.controls import DenseDialog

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
        self.refresh_theme()
        self._drag_offset = QPoint()

    def refresh_theme(self) -> None:
        from PySide6.QtGui import QColor
        primary = QColor(COLORS["primary"])
        self.setStyleSheet(
            f"QPushButton {{ border-radius: {KEY_SIZE // 2}px;"
            f" background: rgba({primary.red()},{primary.green()},{primary.blue()},217);"
            f" color: {COLORS['on_primary']};"
            f" border: {px(2)}px solid {COLORS['on_primary']}; font-weight: 700; }}")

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
    """截图画布：背景图 + 10 个键位钮。

    画布按**视口等比缩放**（不是 1:1 贴 1600×900），这样截图完整可见；
    键位坐标换算一直是用"画布尺寸 ↔ 1600×900"的比例算的，缩放后依然正确。
    """

    MAX_W = px(1100)

    def __init__(self, pixmap: QPixmap, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        width = min(self.MAX_W, max(px(400), pixmap.width()))
        scaled = pixmap.scaled(width, int(width * 9 / 16),
                               Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
        self._pixmap = scaled
        self.setFixedSize(scaled.size())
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


class KeymapDialog(DenseDialog):
    """打开前必须拿到截图；拿不到就拒绝（并给出操作指引）。"""

    saved = Signal(list)

    def __init__(self, config_id: str, keymap: list, http=None,
                 parent: QWidget | None = None,
                 prefetched: dict | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("键位配置")
        self.resize(px(900), px(600))
        self.config_id = config_id
        self._http = http
        self._keymap = keymap if isinstance(keymap, list) else []
        self._board: _Board | None = None
        self._precheck_ok = False
        #: 专用键位保存接口（通用 /setting 拒绝键位）
        self._keymap_url = f"/api/configs/{self.config_id}/keymap"
        #: 正在等待保存回执：期间禁用保存按钮，防止重复提交
        self._saving = False
        self._saved_keymap: list | None = None
        #: 调用方已经截好的图（配置页用截图做门禁，拿到图才打开本对话框）
        self._prefetched = prefetched if isinstance(prefetched, dict) else None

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

        # 画布放在无边框滚动区里：1600×900 的截图不会被对话框尺寸裁掉
        self.scroll = QScrollArea()
        self.scroll.setObjectName("KeymapScroll")
        self.scroll.setWidgetResizable(False)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setMinimumSize(px(320), px(200))
        self.refresh_theme()
        root.addWidget(self.scroll, 1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        # 截图失败（模拟器没开/没进训练场）时给一次重试，不用关窗口重进
        self.retry_btn = text_button("重新获取画面", "RefreshOutlined")
        self.retry_btn.setVisible(False)
        self.retry_btn.clicked.connect(self.start)
        footer.addWidget(self.retry_btn)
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

    def refresh_theme(self) -> None:
        if not hasattr(self, "scroll"):
            return
        self.scroll.setStyleSheet(
            f"QScrollArea {{ background: {COLORS['surface_alt']}; }}")
        for button in self.findChildren(_KeyButton):
            button.refresh_theme()

    # ---------------------------------------------------------------- 流程
    def start(self) -> None:
        """有预取图就直接用；否则预检 → 取截图（由调用方 show 之后调用）。"""
        if self._prefetched is not None:
            # 配置页已经用截图做过门禁：这里不再重复截图（省 3~10 秒，也避免
            # 两次截图之间模拟器状态变化导致"门禁过了但对话框又失败"）
            data, self._prefetched = self._prefetched, None
            self._precheck_ok = True
            self._on_screenshot(data)
            return
        if self._http is None:
            return
        self.retry_btn.setVisible(False)
        self.hint.setText("正在检查串口/截图参数…")
        self._http.post(f"/api/scheduler/precheck/{self.config_id}", timeout=60.0)

    def _on_json(self, path: str, data) -> None:
        route = path.split("?")[0]
        if route == self._keymap_url:
            self._on_save_response(data if isinstance(data, dict) else {})
            return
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
        # 后端给的是 data URL（`data:image/png;base64,...`），不能整串 b64decode
        pixmap = decode_image(encoded)
        if pixmap is None:
            self._refuse("截图解码失败")
            return
        if pixmap.isNull() or pixmap.width() < 100:
            self._refuse("截图尺寸异常")
            return
        board = _Board(pixmap, self)
        board.apply_keymap(self._keymap)
        self._board = board
        # 关键：必须 setWidget 进滚动区，由它负责 show()。
        # 旧实现是 `canvas.setParent(None)` + `layout().replaceWidget(...)`：
        # 前者会顺手把 canvas 从布局里摘掉，后者因此落空，board 永远不显示
        # → 用户看到的是"解码没报错，但画面一整片空白"。
        self.scroll.setWidget(board)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.retry_btn.setVisible(False)
        self.hint.setText(
            f"拖动 1~{KEY_COUNT} 号键位到训练场对应按钮上，然后点「保存键位」"
            f"（参考坐标 {REF_W}×{REF_H}）")
        self.save_btn.setEnabled(True)

    def _on_failed(self, path: str, message: str) -> None:
        route = path.split("?")[0]
        if route == self._keymap_url:
            if self._saving:
                self._fail_save(message)
            return
        if "/precheck" in route or "/screenshot" in route:
            self._refuse(message)

    def _refuse(self, reason: str) -> None:
        self.save_btn.setEnabled(False)
        self.retry_btn.setVisible(True)
        self.hint.setText(
            f"无法打开键位配置：{reason}\n"
            "请先启动模拟器、进入游戏，并打开到**训练场的键位编辑页**后再试。")

    # ---------------------------------------------------------------- 保存
    def _on_save(self) -> None:
        if self._board is None or self._http is None or self._saving:
            return
        keymap = self._board.keymap()
        self._saving = True
        self._saved_keymap = None
        self.save_btn.setEnabled(False)
        self.save_btn.setText("保存中…")
        self.retry_btn.setVisible(False)
        self.hint.setText("正在保存键位…")
        self._http.put(self._keymap_url, {"keymap": keymap})

    def _on_save_response(self, data: dict) -> None:
        """专用键位接口回执：成功才 emit + 关闭；失败/异常格式保留窗口。"""
        if not self._saving:
            return
        saved = data.get("keymap") if isinstance(data, dict) else None
        valid = (
            isinstance(data, dict) and data.get("ok") is True
            and isinstance(saved, list) and len(saved) == KEY_COUNT
            and all(isinstance(point, (list, tuple)) and len(point) == 2
                    for point in saved)
        )
        if not valid:
            detail = ""
            if isinstance(data, dict):
                detail = str(data.get("detail") or "")
            self._fail_save(detail or "后端未返回有效的键位保存结果")
            return
        try:
            saved_keymap = [[int(point[0]), int(point[1])] for point in saved]
        except (TypeError, ValueError):
            self._fail_save("后端返回的键位格式异常")
            return
        self._saving = False
        self._saved_keymap = saved_keymap
        self._keymap = saved_keymap
        self.save_btn.setText("保存键位")
        self.saved.emit(saved_keymap)
        self.accept()

    def _fail_save(self, message: str) -> None:
        self._saving = False
        self.save_btn.setText("保存键位")
        if self._board is not None:
            self.save_btn.setEnabled(True)
        self.hint.setText(
            f"保存键位失败：{message or '未知错误'}\n"
            "当前拖动结果仍保留，可重试保存或关闭。")

    def done(self, result: int) -> None:  # noqa: D102 - 关闭/取消后在途回执直接忽略
        self._saving = False
        super().done(result)


__all__ = ["KeymapDialog", "REF_W", "REF_H", "KEY_COUNT", "COLORS"]
