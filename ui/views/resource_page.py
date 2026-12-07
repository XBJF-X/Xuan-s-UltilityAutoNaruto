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
    QAbstractItemView, QCheckBox, QDialog, QDoubleSpinBox, QFileDialog,
    QFormLayout, QFrame, QHBoxLayout, QHeaderView, QInputDialog, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QSpinBox,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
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
        #: 写操作成功后要恢复的选中项（刷新后重新定位）
        self._restore_scene = ""
        self._restore_element = ""
        #: 新建元素待上传的图片（两步：先建元素拿 id，再上传图片）
        self._pending_element_image = ""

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
        scene_buttons = QHBoxLayout()
        scene_buttons.setSpacing(px(4))
        self.add_scene_btn = text_button("新增")
        self.add_scene_btn.setToolTip("新增场景（名称需与 test_scene/<名称>.png 对应）")
        self.add_scene_btn.clicked.connect(self._on_add_scene)
        scene_buttons.addWidget(self.add_scene_btn)
        self.rename_scene_btn = text_button("改名")
        self.rename_scene_btn.setToolTip("重命名当前选中的场景")
        self.rename_scene_btn.clicked.connect(self._on_rename_scene)
        scene_buttons.addWidget(self.rename_scene_btn)
        self.delete_scene_btn = text_button("删除")
        self.delete_scene_btn.setToolTip("删除当前场景（连同其元素）")
        self.delete_scene_btn.clicked.connect(self._on_delete_scene)
        scene_buttons.addWidget(self.delete_scene_btn)
        scene_buttons.addStretch(1)
        left_layout.addLayout(scene_buttons)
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
        elements_head = QHBoxLayout()
        elements_head.setSpacing(px(6))
        elements_head.addWidget(self.elements_title)
        elements_head.addStretch(1)
        self.replace_base_btn = text_button("更换底图…")
        self.replace_base_btn.setToolTip(
            "上传新底图（保存为 test_scene/<场景名>.png，S2.2 场景编辑器会用到）")
        self.replace_base_btn.clicked.connect(self._on_replace_base_image)
        elements_head.addWidget(self.replace_base_btn)
        self.add_element_btn = text_button("新增元素", "AddOutlined")
        self.add_element_btn.setToolTip("在当前场景新增元素（可同时上传图片）")
        self.add_element_btn.clicked.connect(self._on_add_element)
        elements_head.addWidget(self.add_element_btn)
        middle.addLayout(elements_head)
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

        # 右：元素图片 + 可编辑属性 + 写操作（M7 S2.1b）
        right = QFrame()
        right.setObjectName("Panel")
        right.setFixedWidth(px(292))
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(px(10), px(10), px(10), px(10))
        right_layout.setSpacing(px(6))
        right_title = QLabel("元素详情 / 编辑")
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
        self.props.setVerticalSpacing(px(3))
        # 只读（类型/匹配改动会破坏运行期匹配语义，本切片不允许改）
        self._prop_values: dict[str, QLabel] = {}
        for key in ("类型", "匹配"):
            value = QLabel("—")
            self._prop_values[key] = value
            self.props.addRow(f"{key}：", value)
        # 可编辑
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("元素名称")
        self.props.addRow("名称：", self.name_edit)
        self.symbol_check = QCheckBox("符号元素")
        self.props.addRow("符号：", self.symbol_check)
        self.threshold_spin = self._double_spin(0.0, 1.0, 0.01, 2)
        self.props.addRow("阈值：", self.threshold_spin)
        self.ocr_spin = self._double_spin(0.0, 1.0, 0.01, 2)
        self.props.addRow("OCR最低分：", self.ocr_spin)
        self.ratio_x_spin = self._double_spin(0.0, 1.0, 0.001, 3)
        self.ratio_y_spin = self._double_spin(0.0, 1.0, 0.001, 3)
        ratio_row = QWidget()
        ratio_layout = QHBoxLayout(ratio_row)
        ratio_layout.setContentsMargins(0, 0, 0, 0)
        ratio_layout.setSpacing(px(4))
        ratio_layout.addWidget(self.ratio_x_spin)
        ratio_layout.addWidget(self.ratio_y_spin)
        self.props.addRow("比例 x/y：", ratio_row)
        self.roi_x_spin = self._int_spin(0, 9999)
        self.roi_y_spin = self._int_spin(0, 9999)
        self.roi_w_spin = self._int_spin(0, 9999)
        self.roi_h_spin = self._int_spin(0, 9999)
        # ROI 拆两行（x/y、w/h）：四个数字框并排会把右面板挤爆（实测截图裁切）
        self.props.addRow("ROI x/y：", self._spin_pair(self.roi_x_spin, self.roi_y_spin))
        self.props.addRow("ROI w/h：", self._spin_pair(self.roi_w_spin, self.roi_h_spin))
        self.coord_x_spin = self._int_spin(-9999, 9999)
        self.coord_y_spin = self._int_spin(-9999, 9999)
        coord_row = QWidget()
        coord_layout = QHBoxLayout(coord_row)
        coord_layout.setContentsMargins(0, 0, 0, 0)
        coord_layout.setSpacing(px(4))
        coord_layout.addWidget(self.coord_x_spin)
        coord_layout.addWidget(self.coord_y_spin)
        self.props.addRow("绝对坐标：", coord_row)
        right_layout.addLayout(self.props)

        element_buttons = QHBoxLayout()
        element_buttons.setSpacing(px(4))
        self.save_element_btn = text_button("保存修改", "CheckCircleOutlined", "primary")
        self.save_element_btn.clicked.connect(self._on_save_element)
        element_buttons.addWidget(self.save_element_btn)
        self.replace_image_btn = text_button("换图…")
        self.replace_image_btn.setToolTip("上传新图片替换该元素图像（PNG/JPG）")
        self.replace_image_btn.clicked.connect(self._on_replace_image)
        element_buttons.addWidget(self.replace_image_btn)
        right_layout.addLayout(element_buttons)
        self.delete_element_btn = text_button("删除该元素")
        self.delete_element_btn.clicked.connect(self._on_delete_element)
        right_layout.addWidget(self.delete_element_btn)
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

    # ---------------------------------------------------------------- 小控件
    @staticmethod
    def _double_spin(minimum: float, maximum: float, step: float,
                     decimals: int) -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        spin.setRange(minimum, maximum)
        spin.setSingleStep(step)
        spin.setDecimals(decimals)
        spin.setMaximumWidth(px(120))
        return spin

    @staticmethod
    def _int_spin(minimum: int, maximum: int) -> QSpinBox:
        spin = QSpinBox()
        spin.setRange(minimum, maximum)
        spin.setMaximumWidth(px(64))
        return spin

    @staticmethod
    def _spin_pair(first: QWidget, second: QWidget) -> QWidget:
        """两个小控件并排（右面板宽度有限，四并排会裁切）。"""
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(px(4))
        layout.addWidget(first)
        layout.addWidget(second)
        layout.addStretch(1)
        return row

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

    def refresh(self, *, keep_selection: bool = False) -> None:
        if keep_selection:
            self._restore_scene = self._scene_id
            self._restore_element = self._element_id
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
        if not self._scenes:
            self._clear_scene_view()
            self.hint.setText("资源库为空（数据库里还没有场景）")
            return
        # 写操作后刷新：尽量回到原来选中的场景/元素
        target_row = 0
        if self._restore_scene:
            for row in range(self.scene_list.count()):
                item = self.scene_list.item(row)
                if item.data(SCENE_ID_ROLE) == self._restore_scene:
                    target_row = row
                    break
        self._scene_id = ""            # 强制 _on_scene_changed 重新加载
        self.scene_list.setCurrentRow(target_row)
        self.hint.setText("资源库已加载（S2.1b：可改名/改参数/换图/删除；新增元素与场景编辑器待做）")
        self._restore_scene = ""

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
        self._clear_editor()
        # 写操作后刷新：尽量回到原来选中的元素
        if self._restore_element:
            for row, element in enumerate(self._elements):
                if element.get("id") == self._restore_element:
                    self.element_table.selectRow(row)
                    break
            self._restore_element = ""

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
        """把元素字段填进编辑控件（类型/匹配只读；其余可改后保存）。"""
        self._prop_values["类型"].setText(
            ELEMENT_TYPES.get(int(element.get("element_type") or 0), "未知"))
        self._prop_values["匹配"].setText(
            MATCH_TYPES.get(int(element.get("match_type") or 0), "未知"))
        self.name_edit.setText(str(element.get("name", "")))
        self.symbol_check.setChecked(bool(element.get("symbol")))
        self.threshold_spin.setValue(float(element.get("threshold") or 0.0))
        self.ocr_spin.setValue(float(element.get("ocr_min_score") or 0.0))
        self.ratio_x_spin.setValue(float(element.get("ratio_x") or 0.0))
        self.ratio_y_spin.setValue(float(element.get("ratio_y") or 0.0))
        self.roi_x_spin.setValue(int(element.get("roi_x") or 0))
        self.roi_y_spin.setValue(int(element.get("roi_y") or 0))
        self.roi_w_spin.setValue(int(element.get("roi_width") or 0))
        self.roi_h_spin.setValue(int(element.get("roi_height") or 0))
        self.coord_x_spin.setValue(int(element.get("coordinate_x") or 0))
        self.coord_y_spin.setValue(int(element.get("coordinate_y") or 0))

    def _clear_editor(self) -> None:
        for label in self._prop_values.values():
            label.setText("—")
        self.name_edit.clear()
        self.symbol_check.setChecked(False)
        for spin in (self.threshold_spin, self.ocr_spin,
                     self.ratio_x_spin, self.ratio_y_spin):
            spin.setValue(0.0)
        for spin in (self.roi_x_spin, self.roi_y_spin, self.roi_w_spin,
                     self.roi_h_spin, self.coord_x_spin, self.coord_y_spin):
            spin.setValue(0)

    def element_payload(self) -> dict:
        """当前编辑控件的值 → `PUT /elements/{id}` 请求体。"""
        return {
            "name": self.name_edit.text().strip(),
            "symbol": bool(self.symbol_check.isChecked()),
            "threshold": float(self.threshold_spin.value()),
            "ocr_min_score": float(self.ocr_spin.value()),
            "ratio_x": float(self.ratio_x_spin.value()),
            "ratio_y": float(self.ratio_y_spin.value()),
            "roi_x": int(self.roi_x_spin.value()),
            "roi_y": int(self.roi_y_spin.value()),
            "roi_width": int(self.roi_w_spin.value()),
            "roi_height": int(self.roi_h_spin.value()),
            "coordinate_x": int(self.coord_x_spin.value()),
            "coordinate_y": int(self.coord_y_spin.value()),
        }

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
        self._clear_editor()

    # ---------------------------------------------------------------- 写操作
    def _require_http(self) -> bool:
        if self._http is None:
            self.hint.setText("演示模式：写操作需要连接后端")
            return False
        return True

    def _on_add_scene(self) -> None:
        if not self._require_http():
            return
        name, ok = QInputDialog.getText(
            self, "新增场景", "场景名称（对应 test_scene/<名称>.png）：")
        name = (name or "").strip()
        if not ok or not name:
            return
        self.hint.setText(f"正在新增场景「{name}」…")
        self._http.post("/api/resource/scenes", {"name": name})

    def _on_rename_scene(self) -> None:
        if not self._require_http():
            return
        scene = self._scene_by_id(self._scene_id)
        if not scene:
            self.hint.setText("先选中一个场景再改名")
            return
        name, ok = QInputDialog.getText(
            self, "重命名场景", "新名称：", text=str(scene.get("name", "")))
        name = (name or "").strip()
        if not ok or not name or name == scene.get("name"):
            return
        self.hint.setText("正在重命名场景…")
        self._http.put(f"/api/resource/scenes/{self._scene_id}", {"name": name})

    def _on_delete_scene(self) -> None:
        if not self._require_http():
            return
        scene = self._scene_by_id(self._scene_id)
        if not scene:
            self.hint.setText("先选中一个场景再删除")
            return
        answer = QMessageBox.question(
            self, "删除场景",
            f"确定删除场景「{scene.get('name', '')}」及其 {len(scene.get('elements') or [])} 个元素吗？\n"
            "此操作不可撤销。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.hint.setText("正在删除场景…")
        self._http.delete(f"/api/resource/scenes/{self._scene_id}")

    def _on_save_element(self) -> None:
        if not self._require_http():
            return
        if not self._element_id:
            self.hint.setText("先选中一个元素再保存")
            return
        payload = self.element_payload()
        if not payload["name"]:
            self.hint.setText("元素名称不能为空")
            return
        self.hint.setText("正在保存元素修改…")
        self._http.put(f"/api/resource/elements/{self._element_id}", payload)

    def _on_replace_image(self) -> None:
        if not self._require_http():
            return
        if not self._element_id:
            self.hint.setText("先选中一个元素再换图")
            return
        file_path, _filter = QFileDialog.getOpenFileName(
            self, "选择元素图片", "", "图片 (*.png *.jpg *.jpeg *.bmp);;所有文件 (*.*)")
        if not file_path:
            return
        self.hint.setText("正在上传元素图片…")
        self._http.post_file(f"/api/resource/elements/{self._element_id}/image",
                             file_path)

    def _on_delete_element(self) -> None:
        if not self._require_http():
            return
        element = self._element_by_id(self._element_id)
        if not element:
            self.hint.setText("先选中一个元素再删除")
            return
        answer = QMessageBox.question(
            self, "删除元素",
            f"确定删除元素「{element.get('name', '')}」吗？此操作不可撤销。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.hint.setText("正在删除元素…")
        self._http.delete(f"/api/resource/elements/{self._element_id}")

    def _on_replace_base_image(self) -> None:
        """更换场景底图：POST /scenes/{id}/base_image（multipart，后端统一转 PNG）。"""
        if not self._require_http():
            return
        scene = self._scene_by_id(self._scene_id)
        if not scene:
            self.hint.setText("先选中一个场景再换底图")
            return
        file_path, _f = QFileDialog.getOpenFileName(
            self, "选择场景底图", "", "图片 (*.png *.jpg *.jpeg *.bmp);;所有文件 (*.*)")
        if not file_path:
            return
        self.hint.setText("正在上传场景底图…")
        self._http.post_file(f"/api/resource/scenes/{self._scene_id}/base_image",
                             file_path)

    def _on_add_element(self) -> None:
        """新增元素：对话框收集字段 → POST /elements；选了图片则两步上传。"""
        if not self._require_http():
            return
        scene = self._scene_by_id(self._scene_id)
        if not scene:
            self.hint.setText("先选中一个场景再新增元素")
            return
        from ui.dialogs.element_create import ElementCreateDialog

        dialog = ElementCreateDialog(str(scene.get("name", "")), self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        payload = dialog.payload()
        image_path = dialog.image_path()
        payload["scene_id"] = self._scene_id
        self._pending_element_image = image_path
        self.hint.setText(f"正在新增元素「{payload['name']}」…")
        self._http.post("/api/resource/elements", payload)

    # ---------------------------------------------------------------- 响应
    def _on_json(self, path: str, data) -> None:
        route = path.split("?")[0]
        result = data if isinstance(data, dict) else {}
        # ---- 场景底图上传回执（S2.1c）：成功后重新拉底图 ----
        if route.endswith("/base_image") and "ok" in result:
            if result.get("ok"):
                self.hint.setText("场景底图已更新，正在重新加载…")
                self._http.get_bytes(f"/api/resource/scenes/{self._scene_id}/base_image",
                                     timeout=30.0)
            else:
                self.hint.setText(f"底图上传失败：{result.get('detail') or result}")
            return
        if route.endswith("/resource/full"):
            if isinstance(data, dict):
                self._apply_full(data)
            else:
                self.hint.setText("资源库返回格式不正确")
            return
        # ---- 元素创建回执（S2.1c）：有图片则继续第二步上传 ----
        if "/resource/elements" in route and "element" in result \
                and not route.endswith("/image"):
            element = result.get("element") or {}
            new_id = str(element.get("id") or "")
            image_path = self._pending_element_image
            self._pending_element_image = ""
            if image_path and new_id:
                self.hint.setText("元素已创建，正在上传图片…")
                self._http.post_file(f"/api/resource/elements/{new_id}/image",
                                     image_path)
                return
            self.hint.setText(f"已新增元素：{element.get('name', '')}")
            self._restore_scene = self._scene_id
            self._restore_element = new_id
            message = self.hint.text()
            self.refresh()
            self.hint.setText(message + "（正在刷新列表…）")
            return
        # ---- 写操作回执（S2.1b）----
        if "/resource/scenes" in route and "/base_image" not in route:
            if "scene" in result:
                scene = result.get("scene") or {}
                message = f"场景已保存：{scene.get('name', '')}"
            elif result.get("ok"):
                message = "场景已更新"
            else:
                self.hint.setText(f"场景操作失败：{result.get('detail') or result}")
                return
            self.refresh(keep_selection=True)
            self.hint.setText(message + "（正在刷新列表…）")
            return
        if "/resource/elements" in route:
            if result.get("ok") or "element" in result:
                message = "元素图片已更新" if route.endswith("/image") else "元素已保存"
            else:
                self.hint.setText(f"元素操作失败：{result.get('detail') or result}")
                return
            self.refresh(keep_selection=True)
            self.hint.setText(message + "（正在刷新列表…）")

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
