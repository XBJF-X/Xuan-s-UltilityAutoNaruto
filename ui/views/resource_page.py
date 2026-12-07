# -*- coding: utf-8 -*-
"""场景资源浏览页（M7 S2.1 第一切片，统一待办 U3 的启动）。

## 为什么先做只读浏览

M7「资源子系统」原估 37~55 人日（资源管理器 13~19、场景编辑器 15~22、力导向图 8~12、
删 Web 栈 4~6）。一次做完不现实，但**资源库现在在 Qt 界面上根本打不开**——顶栏
「场景资源」按钮的 `graph` 信号一直没接线（旧版靠 WebView2 子窗口）。所以先落
S2.1 的只读切片：

* 左：场景列表 + 搜索（名称 / 元素数）
* 中：场景底图（`GET /resource/scenes/{id}/base_image`）+ 元素表
  （名称 / 类型 / 匹配 / 阈值）
* 右：选中元素的图片（`GET /resource/elements/{id}/image`）与属性
  （符号 / 阈值 / ROI / 坐标 / OCR 最低分）

编辑（改图、加元素、场景编辑器、力导向图）留给 S2.1 后续切片；本页只读不写，
不会误改数据库。

接口约定（见 `backend/api/resource.py`）：
* `GET /api/resource/full` → `{scenes: [{id, name, elements: [...]}]}`（不含图像字节）
* `GET /api/resource/scenes/{id}/base_image` → PNG（没有底图时后端返回占位图）
* `GET /api/resource/elements/{id}/image` → PNG（该元素没有图像时 404）
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QFormLayout, QFrame, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from ui.api.client import HttpClient
from ui.resources.theme import COLORS, px
from ui.widgets.common import icon_button, text_button

ROUTE_FULL = "/api/resource/full"

#: 后端 `core/enums.py` 的枚举值 → 中文（UI 不 import backend，按接口契约映射）
ELEMENT_TYPES = {0: "图像", 1: "坐标", 2: "OCR区域"}
MATCH_TYPES = {0: "模板", 1: "SIFT"}

#: 场景列表项里存场景 id 的角色
SCENE_ID_ROLE = Qt.ItemDataRole.UserRole
#: 元素表第一列存元素 dict 的角色
ELEMENT_ROLE = Qt.ItemDataRole.UserRole + 1

SCENE_IMAGE_MIN = (400, 225)      # 场景底图最小展示尺寸（16:9）
ELEMENT_IMAGE_SIZE = (200, 120)   # 元素图展示区


def _demo_payload() -> dict:
    """离线演示数据（截图评审用；不连后端也能看到完整布局）。"""
    return {
        "scenes": [
            {
                "id": "demo-scene-1",
                "name": "主场景",
                "elements": [
                    {"id": "demo-e1", "name": "返回", "element_type": 0,
                     "match_type": 0, "threshold": 0.85, "symbol": "返回",
                     "ratio_x": 0.05, "ratio_y": 0.06, "ocr_min_score": None,
                     "coordinate_x": 0, "coordinate_y": 0,
                     "roi_x": 0.0, "roi_y": 0.0, "roi_width": 0.0, "roi_height": 0.0},
                    {"id": "demo-e2", "name": "开始游戏", "element_type": 0,
                     "match_type": 0, "threshold": 0.8, "symbol": "开始游戏",
                     "ratio_x": 0.5, "ratio_y": 0.7, "ocr_min_score": None,
                     "coordinate_x": 0, "coordinate_y": 0,
                     "roi_x": 0.0, "roi_y": 0.0, "roi_width": 0.0, "roi_height": 0.0},
                    {"id": "demo-e3", "name": "体力数值", "element_type": 2,
                     "match_type": 0, "threshold": 0.0, "symbol": "体力",
                     "ratio_x": 0.86, "ratio_y": 0.12, "ocr_min_score": 0.6,
                     "coordinate_x": 0, "coordinate_y": 0,
                     "roi_x": 0.82, "roi_y": 0.1, "roi_width": 0.1, "roi_height": 0.04},
                ],
            },
            {
                "id": "demo-scene-2",
                "name": "任务集会所",
                "elements": [
                    {"id": "demo-e4", "name": "领取", "element_type": 0,
                     "match_type": 0, "threshold": 0.82, "symbol": "领取",
                     "ratio_x": 0.7, "ratio_y": 0.6, "ocr_min_score": None,
                     "coordinate_x": 0, "coordinate_y": 0,
                     "roi_x": 0.0, "roi_y": 0.0, "roi_width": 0.0, "roi_height": 0.0},
                ],
            },
        ]
    }


def _placeholder_pixmap(size: tuple[int, int], color: str, label: str = "") -> QPixmap:
    """占位图（离线演示/加载中用）：纯色块 + 可选文字（不依赖字体资源）。"""
    width, height = size
    pixmap = QPixmap(width, height)
    pixmap.fill(QColor(color))
    if label:
        painter = QPainter(pixmap)
        try:
            painter.setPen(QColor(COLORS["text_secondary"]))
            painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, label)
        finally:
            painter.end()
    return pixmap


class ResourcePage(QWidget):
    """场景资源只读浏览（M7 S2.1 切片）。"""

    back = Signal()

    def __init__(self, http: HttpClient | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._http = http
        self._scenes: list[dict] = []
        self._elements: list[dict] = []
        self._scene_id = ""
        self._element_id = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(12), px(16), px(12))
        root.setSpacing(px(10))

        # ---- 头部 ----
        head = QHBoxLayout()
        head.setSpacing(px(8))
        self.back_btn = icon_button("ArrowBackBold", "返回卡片首页")
        self.back_btn.clicked.connect(self.back)
        head.addWidget(self.back_btn)
        self.title = QLabel("场景资源")
        self.title.setProperty("role", "title")
        head.addWidget(self.title)
        self.count = QLabel("")
        self.count.setProperty("role", "tertiary")
        head.addWidget(self.count)
        head.addStretch(1)
        self.refresh_btn = text_button("刷新", "RefreshOutlined")
        self.refresh_btn.clicked.connect(self.refresh)
        head.addWidget(self.refresh_btn)
        root.addLayout(head)

        # ---- 主体：场景列表 | 底图+元素表 | 元素详情 ----
        body = QHBoxLayout()
        body.setSpacing(px(10))

        # 左：场景列表 + 搜索
        left = QFrame()
        left.setObjectName("Panel")
        left.setFixedWidth(px(232))
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(px(10), px(10), px(10), px(10))
        left_layout.setSpacing(px(6))
        left_title = QLabel("场景列表")
        left_title.setProperty("role", "panel_title")
        left_layout.addWidget(left_title)
        self.search = QLineEdit()
        self.search.setPlaceholderText("按名称筛选…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter_scenes)
        left_layout.addWidget(self.search)
        self.scene_list = QListWidget()
        self.scene_list.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self.scene_list.currentItemChanged.connect(self._on_scene_changed)
        left_layout.addWidget(self.scene_list, 1)
        body.addWidget(left)

        # 中：底图 + 元素表
        middle = QVBoxLayout()
        middle.setSpacing(px(8))
        self.scene_image = QLabel("选择左侧场景查看底图")
        self.scene_image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scene_image.setProperty("role", "tertiary")
        self.scene_image.setMinimumSize(*[px(x) for x in SCENE_IMAGE_MIN])
        self.scene_image.setStyleSheet(
            f"background: {COLORS['surface_alt']}; border: 1px solid {COLORS['border']};")
        middle.addWidget(self.scene_image)
        self.elements_title = QLabel("场景元素")
        self.elements_title.setProperty("role", "section")
        middle.addWidget(self.elements_title)
        self.element_table = QTableWidget(0, 4)
        self.element_table.setHorizontalHeaderLabels(["元素", "类型", "匹配", "阈值"])
        self.element_table.verticalHeader().setVisible(False)
        self.element_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.element_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self.element_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.element_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.element_table.itemSelectionChanged.connect(self._on_element_changed)
        middle.addWidget(self.element_table, 1)
        body.addLayout(middle, 1)

        # 右：元素图片 + 属性
        right = QFrame()
        right.setObjectName("Panel")
        right.setFixedWidth(px(260))
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(px(10), px(10), px(10), px(10))
        right_layout.setSpacing(px(8))
        right_title = QLabel("元素详情")
        right_title.setProperty("role", "panel_title")
        right_layout.addWidget(right_title)
        self.element_image = QLabel("选中元素查看图片")
        self.element_image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.element_image.setProperty("role", "tertiary")
        self.element_image.setFixedSize(*[px(x) for x in ELEMENT_IMAGE_SIZE])
        self.element_image.setStyleSheet(
            f"background: {COLORS['surface_alt']}; border: 1px solid {COLORS['border']};")
        right_layout.addWidget(self.element_image, 0, Qt.AlignmentFlag.AlignHCenter)
        self.props = QFormLayout()
        self.props.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.props.setHorizontalSpacing(px(8))
        self._prop_values: dict[str, QLabel] = {}
        for key in ("名称", "类型", "匹配", "阈值", "坐标", "符号", "OCR最低分"):
            value = QLabel("—")
            value.setWordWrap(True)
            self._prop_values[key] = value
            self.props.addRow(f"{key}：", value)
        right_layout.addLayout(self.props)
        right_layout.addStretch(1)
        body.addWidget(right)

        root.addLayout(body, 1)
        self.hint = QLabel("")
        self.hint.setProperty("role", "tertiary")
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)

        if self._http is not None:
            self._http.json_ready.connect(self._on_json)
            self._http.bytes_ready.connect(self._on_bytes)
            self._http.failed.connect(self._on_failed)

    # ---------------------------------------------------------------- 数据
    def attach_http(self, http: HttpClient | None) -> None:
        """注入 HTTP 客户端（窗口先建页面、后建客户端时用）。"""
        if http is self._http:
            return
        self._http = http
        if http is not None:
            http.json_ready.connect(self._on_json)
            http.bytes_ready.connect(self._on_bytes)
            http.failed.connect(self._on_failed)

    def refresh(self) -> None:
        if self._http is None:
            self._apply_full(_demo_payload())
            self.hint.setText("演示模式：以上为示例数据（未连接后端）")
            return
        self.hint.setText("正在读取资源库…")
        self.refresh_btn.setEnabled(False)
        self._http.get(ROUTE_FULL, timeout=30.0)

    def _apply_full(self, data: dict) -> None:
        scenes = data.get("scenes") if isinstance(data, dict) else None
        self._scenes = list(scenes or [])
        self.refresh_btn.setEnabled(True)
        total = sum(len(scene.get("elements") or []) for scene in self._scenes)
        self.count.setText(f"{len(self._scenes)} 个场景 / {total} 个元素")
        self.search.blockSignals(True)
        self.scene_list.blockSignals(True)
        self.scene_list.clear()
        for scene in self._scenes:
            self._add_scene_item(scene)
        self.scene_list.blockSignals(False)
        self.search.blockSignals(False)
        if self._scenes:
            self.scene_list.setCurrentRow(0)
            self.hint.setText("资源库已加载（只读浏览；编辑功能在 M7 后续切片）")
        else:
            self._clear_scene_view()
            self.hint.setText("资源库为空（数据库里还没有场景）")

    def _add_scene_item(self, scene: dict) -> None:
        elements = scene.get("elements") or []
        item = QListWidgetItem(f"{scene.get('name', '')}（{len(elements)}）")
        item.setData(SCENE_ID_ROLE, scene.get("id", ""))
        item.setToolTip(str(scene.get("id", "")))
        self.scene_list.addItem(item)

    def _filter_scenes(self, text: str) -> None:
        keyword = (text or "").strip().lower()
        self.scene_list.setUpdatesEnabled(False)
        for row in range(self.scene_list.count()):
            item = self.scene_list.item(row)
            item.setHidden(bool(keyword) and keyword not in item.text().lower())
        self.scene_list.setUpdatesEnabled(True)

    def _scene_by_id(self, scene_id: str) -> dict:
        return next((scene for scene in self._scenes
                     if scene.get("id") == scene_id), {})

    def _element_by_id(self, element_id: str) -> dict:
        return next((element for element in self._elements
                     if element.get("id") == element_id), {})

    # ---------------------------------------------------------------- 选择
    def _on_scene_changed(self, current: QListWidgetItem | None, _previous=None) -> None:
        if current is None:
            return
        scene_id = str(current.data(SCENE_ID_ROLE) or "")
        if scene_id == self._scene_id:
            return
        self._scene_id = scene_id
        scene = self._scene_by_id(scene_id)
        self.elements_title.setText(
            f"场景元素 · {scene.get('name', '')}（{len(scene.get('elements') or [])}）")
        self._fill_element_table(scene.get("elements") or [])
        self.scene_image.setText("底图加载中…")
        self.scene_image.setPixmap(QPixmap())
        if self._http is None:
            self.scene_image.setPixmap(
                _placeholder_pixmap((640, 360), COLORS["surface_alt"], "场景底图（演示）"))
        else:
            self._http.get_bytes(f"/api/resource/scenes/{scene_id}/base_image",
                                 timeout=30.0)

    def _fill_element_table(self, elements: list[dict]) -> None:
        self._elements = list(elements)
        self.element_table.blockSignals(True)
        self.element_table.setRowCount(len(self._elements))
        for row, element in enumerate(self._elements):
            name_item = QTableWidgetItem(str(element.get("name", "")))
            name_item.setData(ELEMENT_ROLE, element)
            self.element_table.setItem(row, 0, name_item)
            type_text = ELEMENT_TYPES.get(int(element.get("element_type") or 0), "未知")
            self.element_table.setItem(row, 1, QTableWidgetItem(type_text))
            match_text = MATCH_TYPES.get(int(element.get("match_type") or 0), "未知")
            self.element_table.setItem(row, 2, QTableWidgetItem(match_text))
            threshold = element.get("threshold")
            self.element_table.setItem(
                row, 3, QTableWidgetItem("—" if threshold is None else f"{threshold:g}"))
        self.element_table.blockSignals(False)
        self.element_table.clearSelection()
        self._element_id = ""
        self.element_image.setPixmap(QPixmap())
        self.element_image.setText("选中元素查看图片")
        for key in self._prop_values:
            self._prop_values[key].setText("—")

    def _on_element_changed(self) -> None:
        rows = self.element_table.selectionModel().selectedRows()
        if not rows:
            return
        item = self.element_table.item(rows[0].row(), 0)
        element = item.data(ELEMENT_ROLE) if item is not None else None
        if not isinstance(element, dict):
            return
        element_id = str(element.get("id") or "")
        if element_id == self._element_id:
            return
        self._element_id = element_id
        self._fill_element_props(element)
        self.element_image.setText("图片加载中…")
        self.element_image.setPixmap(QPixmap())
        if self._http is None:
            self.element_image.setPixmap(
                _placeholder_pixmap(ELEMENT_IMAGE_SIZE, COLORS["surface_alt"], "元素图（演示）"))
        else:
            self._http.get_bytes(f"/api/resource/elements/{element_id}/image",
                                 timeout=15.0)

    def _fill_element_props(self, element: dict) -> None:
        threshold = element.get("threshold")
        ratio_x, ratio_y = element.get("ratio_x"), element.get("ratio_y")
        ocr_score = element.get("ocr_min_score")
        self._prop_values["名称"].setText(str(element.get("name", "—")))
        self._prop_values["类型"].setText(
            ELEMENT_TYPES.get(int(element.get("element_type") or 0), "未知"))
        self._prop_values["匹配"].setText(
            MATCH_TYPES.get(int(element.get("match_type") or 0), "未知"))
        self._prop_values["阈值"].setText(
            "—" if threshold is None else f"{threshold:g}")
        coordinate = "—"
        if ratio_x is not None and ratio_y is not None:
            coordinate = f"({float(ratio_x):.3f}, {float(ratio_y):.3f})"
        self._prop_values["坐标"].setText(coordinate)
        self._prop_values["符号"].setText(str(element.get("symbol") or "—"))
        self._prop_values["OCR最低分"].setText(
            "—" if ocr_score is None else f"{ocr_score:g}")

    def _clear_scene_view(self) -> None:
        self._scene_id = ""
        self._elements = []
        self._element_id = ""
        self.elements_title.setText("场景元素")
        self.element_table.setRowCount(0)
        self.scene_image.setText("选择左侧场景查看底图")
        self.scene_image.setPixmap(QPixmap())
        self.element_image.setText("选中元素查看图片")
        self.element_image.setPixmap(QPixmap())
        for key in self._prop_values:
            self._prop_values[key].setText("—")

    # ---------------------------------------------------------------- 响应
    def _on_json(self, path: str, data) -> None:
        route = path.split("?")[0]
        if route.endswith("/resource/full"):
            if isinstance(data, dict):
                self._apply_full(data)
            else:
                self.hint.setText("资源库返回格式不正确")

    def _on_bytes(self, path: str, data: bytes) -> None:
        pixmap = QPixmap()
        if data:
            pixmap.loadFromData(bytes(data))
        route = path.split("?")[0]
        if route.endswith("/base_image"):
            if pixmap.isNull():
                self.scene_image.setText("该场景没有可显示的底图")
                self.scene_image.setPixmap(QPixmap())
            else:
                self.scene_image.setPixmap(pixmap.scaled(
                    self.scene_image.size(),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation))
            return
        if route.endswith("/image"):
            if pixmap.isNull():
                self.element_image.setText("该元素没有图像")
                self.element_image.setPixmap(QPixmap())
            else:
                self.element_image.setPixmap(pixmap.scaled(
                    self.element_image.size(),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation))

    def _on_failed(self, path: str, message: str) -> None:
        route = path.split("?")[0]
        missing = "404" in message or "没有" in message
        if route.endswith("/base_image"):
            # 先清 pixmap 再设文案：QLabel.setPixmap 会清掉已有文字
            self.scene_image.setPixmap(QPixmap())
            self.scene_image.setText("该场景没有底图" if missing else "底图读取失败")
            return
        if "/elements/" in route and route.endswith("/image"):
            self.element_image.setPixmap(QPixmap())
            self.element_image.setText("该元素没有图像" if missing else "元素图读取失败")
            return
        if route.endswith("/resource/full"):
            self.refresh_btn.setEnabled(True)
        self.hint.setText(f"资源库请求失败：{message}")


__all__ = ["ResourcePage", "ELEMENT_TYPES", "MATCH_TYPES", "ROUTE_FULL",
           "SCENE_ID_ROLE", "ELEMENT_ROLE", "_demo_payload"]
