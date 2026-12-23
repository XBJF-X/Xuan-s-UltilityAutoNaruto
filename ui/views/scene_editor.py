# -*- coding: utf-8 -*-
"""场景编辑器（M7 S2.2a 骨架，对齐旧前端 ResourceSceneEditor.vue）。

本切片（S2.2a）已实现：
* 三栏布局：顶部工具栏 + 左 3/4 画布（底图 fit/缩放/平移/拖入 PNG）+ 右 1/4 元素树与属性；
* 元素树（根=场景，叶=元素，带类型角标：★标志/IMG/坐标/OCR）；
* 场景属性：场景名称编辑保存、底图路径/元素数量、识别当前场景；
* 元素属性：名称/类型/标志/匹配方式/阈值/OCR 阈值可编辑；ROI、Ratio、坐标以标签展示
  （点选交互在 S2.2b）；查看图片/选择图片/执行匹配/执行 OCR 识别/删除/保存修改；
* 画布标注：选中元素按旧前端 drawElement 语义绘制（IMG=ROI+附着点、坐标=十字、OCR=ROI）。

S2.2b 待补：ROI 框选、坐标点选、Ratio 点选弹窗、类型切换默认值联动等画布交互
（按钮已占位且禁用，避免"看起来能点但行为缺失"）。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import (
    QDialog, QFormLayout, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QScrollArea, QStackedWidget,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from ui.api.client import HttpClient
from ui.dialogs import confirm as confirm_dialog
from ui.dialogs.element_edit import ELEMENT_TYPES, ElementDialog
from ui.dialogs.image_view import ImageViewDialog
from ui.dialogs.match_heatmap import MatchHeatmapDialog
from ui.resources.theme import px
from ui.widgets.common import compact_button, icon_button, set_prop, toolbar_button
from ui.widgets.controls import (
    NoWheelComboBox, NoWheelDoubleSpinBox, ThresholdSpinBox, dense_form, make_dense,
)
from ui.widgets.switch import LineSwitch
from ui.widgets.scene_canvas import (
    ELEMENT_TYPE_COORDINATE, ELEMENT_TYPE_IMG, ELEMENT_TYPE_OCR, SceneCanvas,
)

ROUTE_SCENES = "/api/resource/scenes"
BADGES = {
    "symbol": ("★标志", "danger"),
    "img": ("IMG", "primary"),
    "coord": ("坐标", "text_secondary"),
    "ocr": ("OCR", "warning"),
}
TYPE_BADGE_KEY = {ELEMENT_TYPE_IMG: "img",
                  ELEMENT_TYPE_COORDINATE: "coord",
                  ELEMENT_TYPE_OCR: "ocr"}


def badge_for(element: dict) -> tuple[str, str]:
    """元素角标文案与颜色（树节点/属性头部共用，语义与旧前端 getBadgeInfo 一致）。"""
    from ui.resources.theme import COLORS
    if element.get("symbol"):
        text, token = BADGES["symbol"]
    else:
        text, token = BADGES[
            TYPE_BADGE_KEY.get(int(element.get("element_type") or 0), "img")]
    return text, COLORS.get(token, COLORS["text_secondary"])


class SceneEditorPage(QWidget):
    """场景编辑器（画布 + 元素树 + 属性面板）。"""

    back = Signal()

    def __init__(self, http: HttpClient | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._http = http
        self._scene_id = ""
        self._scene_name = ""
        self._elements: list[dict] = []
        self._element: dict | None = None
        self._pending_image_element = ""
        self._pending_image_action = ""       # "view" / "ratio"
        self._pending_scene_lookup = False
        self._pending_heatmap_element = ""
        #: H-11：选中/场景代次 + 元素图片请求序号/快照（迟到回执不得作用到新选中元素）
        self._generation = 0
        self._request_seq = 0
        self._elements_seq = 0
        self._base_seq = 0
        self._heatmap_seq = 0
        self._pending_image_requests: dict[int, dict] = {}
        self._image_latest_seq: dict[str, int] = {}
        self._pending_heatmaps: dict[int, dict] = {}
        self._legacy_image_request: dict | None = None
        self._http_tagged = False
        self._scene_failure: dict = {}
        self._heatmap_meta: dict[str, dict] = {}
        self._heatmap_dialogs: list[MatchHeatmapDialog] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(12), px(16), px(12))
        root.setSpacing(px(8))

        # ---- 顶部工具栏 ----
        top = QHBoxLayout()
        top.setSpacing(px(8))
        self.back_btn = icon_button("ArrowBackBold", "返回场景图", size=px(28))
        self.back_btn.clicked.connect(self.back)
        top.addWidget(self.back_btn)
        self.title = QLabel("场景编辑器")
        self.title.setProperty("role", "title")
        top.addWidget(self.title, 0, Qt.AlignmentFlag.AlignVCenter)
        self.base_tag = QLabel("无底图(白色占位)")
        set_prop(self.base_tag, "tag", "warning")
        self.base_tag.setFixedHeight(px(22))
        self.base_tag.setSizePolicy(self.base_tag.sizePolicy().Policy.Fixed,
                                    self.base_tag.sizePolicy().Policy.Fixed)
        top.addWidget(self.base_tag, 0, Qt.AlignmentFlag.AlignVCenter)
        self.mode_hint = QLabel("")
        self.mode_hint.setProperty("role", "tertiary")
        self.mode_hint.setVisible(False)
        top.addWidget(self.mode_hint)
        top.addStretch(1)
        self.set_base_btn = toolbar_button("设置底图", "CameraOutlined")
        self.set_base_btn.clicked.connect(self._on_pick_base_image)
        top.addWidget(self.set_base_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.refresh_base_btn = toolbar_button("刷新底图", "RefreshOutlined")
        self.refresh_base_btn.clicked.connect(self._load_base_image)
        top.addWidget(self.refresh_base_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.refresh_scene_btn = toolbar_button("刷新场景", "RefreshOutlined")
        self.refresh_scene_btn.clicked.connect(self.refresh_scene)
        top.addWidget(self.refresh_scene_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.add_element_btn = toolbar_button("新建元素", "AddOutlined", accent=True)
        self.add_element_btn.clicked.connect(self._on_add_element)
        top.addWidget(self.add_element_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(top)

        # ---- 主体：画布 + 右侧树/属性 ----
        body = QHBoxLayout()
        body.setSpacing(px(10))
        self.canvas = SceneCanvas()
        self.canvas.base_image_dropped.connect(self._on_upload_base_file)
        body.addWidget(self.canvas, 3)

        right = QFrame()
        right.setObjectName("Panel")
        right.setFixedWidth(px(360))
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(px(8), px(8), px(8), px(8))
        right_layout.setSpacing(px(4))
        tree_head = QHBoxLayout()
        tree_title = QLabel("元素列表")
        tree_title.setProperty("role", "panel_title")
        tree_head.addWidget(tree_title)
        self.tree_count = QLabel("0")
        set_prop(self.tree_count, "tag", "info")
        self.tree_count.setFixedHeight(px(22))
        self.tree_count.setSizePolicy(self.tree_count.sizePolicy().Policy.Fixed,
                                      self.tree_count.sizePolicy().Policy.Fixed)
        tree_head.addWidget(self.tree_count, 0, Qt.AlignmentFlag.AlignVCenter)
        tree_head.addStretch(1)
        right_layout.addLayout(tree_head)
        self.tree = QTreeWidget()
        self.tree.setColumnCount(2)
        self.tree.setHeaderLabels(["元素", "类型"])
        tree_header = self.tree.header()
        tree_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        tree_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.setRootIsDecorated(True)
        self.tree.setMinimumHeight(px(160))
        self.tree.currentItemChanged.connect(self._on_tree_selection)
        right_layout.addWidget(self.tree, 2)

        props_title = QLabel("属性")
        props_title.setProperty("role", "panel_title")
        right_layout.addWidget(props_title)
        self.props_stack = QStackedWidget()
        self.props_empty = QLabel("点击左侧树节点查看/编辑属性")
        self.props_empty.setProperty("role", "tertiary")
        self.props_empty.setWordWrap(True)
        self.props_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.props_scene = self._build_scene_form()
        self.props_element = self._build_element_form()
        self.props_stack.addWidget(self.props_empty)
        self.props_stack.addWidget(self.props_scene)
        self.props_stack.addWidget(self.props_element)
        props_scroll = QScrollArea()
        props_scroll.setWidgetResizable(True)
        props_scroll.setFrameShape(QFrame.Shape.NoFrame)
        props_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        props_scroll.setWidget(self.props_stack)
        right_layout.addWidget(props_scroll, 3)
        body.addWidget(right, 1)
        root.addLayout(body, 1)

        self.hint = QLabel("")
        self.hint.setProperty("role", "tertiary")
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)

        self.canvas.roi_selected.connect(self._on_roi_selected)
        self.canvas.coordinate_picked.connect(self._on_coordinate_picked)
        self.canvas.mode_changed.connect(self._on_canvas_mode_changed)
        if self._http is not None:
            self._wire_http_signals(self._http)
        self._show_props("empty")
        dense_form(self)

    def showEvent(self, event) -> None:  # noqa: N802
        """显示后统一 dense：QSS 首次 polish 会按 min-height 重置控件高度。"""
        super().showEvent(event)
        dense_form(self)

    # ---------------------------------------------------------------- 构建
    def _build_scene_form(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(px(6))
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        # WrapLongRows：360px 面板放不下时字段换行，而不是把内容撑出可视区被裁掉
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setHorizontalSpacing(px(8))
        form.setVerticalSpacing(px(5))
        self.scene_name_edit = QLineEdit()
        self.scene_name_edit.setMaximumWidth(px(190))
        make_dense(self.scene_name_edit)
        form.addRow("场景名称：", self.scene_name_edit)
        self.base_path_label = QLabel("—")
        self.base_path_label.setProperty("role", "tertiary")
        self.base_path_label.setWordWrap(True)
        form.addRow("底图文件：", self.base_path_label)
        self.scene_count_label = QLabel("0")
        form.addRow("元素数量：", self.scene_count_label)
        self.scene_match_hint = QLabel("识别当前底图属于哪个场景（recognizer.scene）")
        self.scene_match_hint.setProperty("role", "tertiary")
        self.scene_match_hint.setWordWrap(True)
        form.addRow("执行匹配：", self.scene_match_hint)
        layout.addLayout(form)
        buttons = QHBoxLayout()
        buttons.setSpacing(px(6))
        self.scene_match_btn = compact_button("识别当前场景")
        self.scene_match_btn.clicked.connect(self._on_scene_match)
        buttons.addWidget(self.scene_match_btn)
        self.save_scene_btn = compact_button("保存场景名", "CheckCircleOutlined", accent=True)
        self.save_scene_btn.clicked.connect(self._on_save_scene_name)
        buttons.addWidget(self.save_scene_btn)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        self.scene_match_state = QLabel("")
        self.scene_match_state.setVisible(False)
        self.scene_match_state.setFixedHeight(px(22))
        layout.addWidget(self.scene_match_state)
        self.scene_match_result = QLabel("")
        self.scene_match_result.setWordWrap(True)
        self.scene_match_result.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.scene_match_result)
        # 失败时每个可生成热力图的标志元素一个按钮（动态重建）
        self.scene_heatmap_box = QWidget()
        self.scene_heatmap_layout = QVBoxLayout(self.scene_heatmap_box)
        self.scene_heatmap_layout.setContentsMargins(0, 0, 0, 0)
        self.scene_heatmap_layout.setSpacing(px(4))
        self.scene_heatmap_box.setVisible(False)
        layout.addWidget(self.scene_heatmap_box)
        layout.addStretch(1)
        return page

    def _build_element_form(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(px(6))
        self.element_badge = QLabel("")
        layout.addWidget(self.element_badge)
        common = QFormLayout()
        common.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        common.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        common.setHorizontalSpacing(px(8))
        common.setVerticalSpacing(px(4))
        self.el_name_edit = QLineEdit()
        self.el_name_edit.setMaximumWidth(px(190))
        make_dense(self.el_name_edit)
        common.addRow("名称：", self.el_name_edit)
        self.el_type_box = NoWheelComboBox()
        self.el_type_box.setMaximumWidth(px(170))
        for label, value in ELEMENT_TYPES:
            self.el_type_box.addItem(label, value)
        make_dense(self.el_type_box)
        self.el_type_box.currentIndexChanged.connect(self._on_element_type_changed)
        common.addRow("类型：", self.el_type_box)
        layout.addLayout(common)

        self.type_stack = QStackedWidget()
        # IMG 专属
        img_page = QWidget()
        img_form = QFormLayout(img_page)
        img_form.setContentsMargins(0, 0, 0, 0)
        img_form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        img_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        img_form.setHorizontalSpacing(px(8))
        img_form.setVerticalSpacing(px(4))
        self.img_symbol_check = self._symbol_row(img_form, "标志元素")
        self.el_match_box = self._match_combo()
        img_form.addRow("匹配方式：", self.el_match_box)
        self.el_threshold_spin = self._double_spin(0.0, 1.0, 0.01, wheel=True)
        img_form.addRow("阈值：", self.el_threshold_spin)
        self.roi_label = QLabel("—")
        self.roi_pick_btn = compact_button("框选ROI")
        self.roi_pick_btn.setToolTip("在底图上拖拽框选 ROI 区域")
        self.roi_pick_btn.clicked.connect(self._on_enter_roi_mode)
        img_form.addRow("ROI：", self._label_with_button(self.roi_label, self.roi_pick_btn))
        self.ratio_label = QLabel("—")
        self.ratio_pick_btn = compact_button("设置Ratio")
        self.ratio_pick_btn.setToolTip("在元素图片上点选附着点（Ratio 可越界）")
        self.ratio_pick_btn.clicked.connect(self._on_ratio_pick)
        img_form.addRow("Ratio：", self._label_with_button(self.ratio_label, self.ratio_pick_btn))
        img_actions = QHBoxLayout()
        img_actions.setSpacing(px(6))
        self.view_image_btn = compact_button("查看图片", "VisibilityOutlined")
        self.view_image_btn.clicked.connect(self._on_view_image)
        img_actions.addWidget(self.view_image_btn)
        self.pick_image_btn = compact_button("选择图片", "CameraOutlined")
        self.pick_image_btn.clicked.connect(self._on_pick_image)
        img_actions.addWidget(self.pick_image_btn)
        self.match_btn = compact_button("执行匹配")
        self.match_btn.clicked.connect(self._on_element_match)
        img_actions.addWidget(self.match_btn)
        img_actions.addStretch(1)
        img_form.addRow(self._row_widget(img_actions))   # 跨整行：避免按钮超出 360 宽被裁
        self.type_stack.addWidget(img_page)
        # 坐标专属
        coord_page = QWidget()
        coord_form = QFormLayout(coord_page)
        coord_form.setContentsMargins(0, 0, 0, 0)
        coord_form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        coord_form.setHorizontalSpacing(px(8))
        self.coord_label = QLabel("—")
        self.coord_pick_btn = compact_button("设置坐标")
        self.coord_pick_btn.setToolTip("点击底图拾取坐标")
        self.coord_pick_btn.clicked.connect(self._on_enter_coord_mode)
        coord_form.addRow("坐标：", self._label_with_button(self.coord_label, self.coord_pick_btn))
        self.type_stack.addWidget(coord_page)
        # OCR 专属
        ocr_page = QWidget()
        ocr_form = QFormLayout(ocr_page)
        ocr_form.setContentsMargins(0, 0, 0, 0)
        ocr_form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        ocr_form.setHorizontalSpacing(px(8))
        ocr_form.setVerticalSpacing(px(4))
        self.ocr_symbol_check = self._symbol_row(ocr_form, "标志元素")
        self.ocr_roi_label = QLabel("—")
        self.ocr_roi_pick_btn = compact_button("框选ROI")
        self.ocr_roi_pick_btn.setToolTip("在底图上拖拽框选 OCR 识别区域")
        self.ocr_roi_pick_btn.clicked.connect(self._on_enter_roi_mode)
        ocr_form.addRow("ROI：", self._label_with_button(self.ocr_roi_label,
                                                        self.ocr_roi_pick_btn))
        self.ocr_score_spin = self._double_spin(0.0, 1.0, 0.05, wheel=True)
        ocr_form.addRow("OCR阈值：", self.ocr_score_spin)
        self.ocr_btn = compact_button("执行 OCR 识别")
        self.ocr_btn.clicked.connect(self._on_element_ocr)
        ocr_form.addRow("执行识别：", self._left_row(self.ocr_btn))
        self.type_stack.addWidget(ocr_page)
        layout.addWidget(self.type_stack)
        self.element_match_result = QLabel("")
        self.element_match_result.setProperty("role", "tertiary")
        self.element_match_result.setWordWrap(True)
        self.element_match_result.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.element_match_result)

        footer = QHBoxLayout()
        footer.setSpacing(px(6))
        self.delete_element_btn = compact_button("删除")
        self.delete_element_btn.clicked.connect(self._on_delete_element)
        footer.addWidget(self.delete_element_btn)
        self.save_element_btn = compact_button("保存修改", "CheckCircleOutlined", accent=True)
        # clicked(bool) 会传选中态；显式丢弃，避免被当成元素快照（保存无反应）。
        self.save_element_btn.clicked.connect(lambda _checked=False: self._on_save_element())
        footer.addWidget(self.save_element_btn)
        footer.addStretch(1)
        layout.addLayout(footer)
        layout.addStretch(1)
        return page

    def _symbol_row(self, form: QFormLayout, label: str) -> LineSwitch:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(px(6))
        switch = LineSwitch()
        switch.setToolTip("作为该场景的标志元素（优先级最高）")
        switch.toggled.connect(self._on_symbol_toggled)
        layout.addWidget(switch)
        layout.addStretch(1)
        form.addRow(f"{label}：", row)
        return switch

    @staticmethod
    def _match_combo() -> NoWheelComboBox:
        from ui.dialogs.element_edit import MATCH_TYPES

        box = NoWheelComboBox()
        box.setMaximumWidth(px(170))
        for label, value in MATCH_TYPES:
            box.addItem(label, value)
        make_dense(box)
        return box

    @staticmethod
    def _double_spin(minimum: float, maximum: float, step: float,
                     *, wheel: bool = False):
        spin = ThresholdSpinBox() if wheel else NoWheelDoubleSpinBox()
        spin.setRange(minimum, maximum)
        spin.setSingleStep(step)
        spin.setDecimals(2)
        spin.setMaximumWidth(px(110))
        make_dense(spin)
        return spin

    @staticmethod
    def _left_row(widget: QWidget) -> QWidget:
        """左对齐的一行（QFormLayout 的字段列不允许把按钮拉满）。"""
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(widget)
        layout.addStretch(1)
        return row

    @staticmethod
    def _row_widget(layout) -> QWidget:
        row = QWidget()
        row.setLayout(layout)
        return row

    @staticmethod
    def _label_with_button(label: QLabel, button) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(px(6))
        layout.addWidget(label)
        layout.addWidget(button)
        layout.addStretch(1)
        return row

    # ---------------------------------------------------------------- 打开
    def attach_http(self, http: HttpClient | None) -> None:
        """注入 HTTP 客户端（窗口先建页面、后建客户端时用）。"""
        if http is self._http:
            return
        self._http = http
        if http is not None:
            self._wire_http_signals(http)

    def _wire_http_signals(self, http) -> None:
        """真实 HttpClient 用 tagged 通道；旧测试桩仅实现旧信号时兼容回落。"""
        self._http_tagged = (hasattr(http, "json_tagged")
                             and hasattr(http, "bytes_tagged"))
        if self._http_tagged:
            http.json_tagged.connect(self._on_json_tagged)
            http.bytes_tagged.connect(self._on_bytes_tagged)
            if hasattr(http, "failed_tagged"):
                http.failed_tagged.connect(self._on_failed_tagged)
            elif hasattr(http, "failed"):
                http.failed.connect(
                    lambda path, msg: self._on_failed_tagged(path, "", msg))
        else:
            if hasattr(http, "json_ready"):
                http.json_ready.connect(self._on_json)
            if hasattr(http, "bytes_ready"):
                http.bytes_ready.connect(self._on_bytes)
            if hasattr(http, "failed"):
                http.failed.connect(self._on_failed)

    def _call_http(self, method: str, path: str, *args, tag=None, **kwargs) -> None:
        if self._http is None:
            return
        fn = getattr(self._http, method)
        if self._http_tagged:
            fn(path, *args, tag=tag, **kwargs)
        else:
            fn(path, *args, **kwargs)

    def _bump_generation(self) -> None:
        """切换树节点/场景或删除元素：所有旧图片/热力图回执立即失效。"""
        self._generation += 1
        self._pending_image_requests.clear()
        self._image_latest_seq.clear()
        self._pending_heatmaps.clear()
        self._legacy_image_request = None
        self._pending_image_element = ""
        self._pending_image_action = ""

    def open_scene(self, scene_id: str = "", name: str = "") -> None:
        """打开一个场景（演示模式 http=None 时加载内置示例）。"""
        if self._http is None:
            self._open_demo()
            return
        self._scene_id = scene_id
        self._scene_name = name
        self._bump_generation()
        self._pending_scene_lookup = not bool(name)
        self._update_title()
        if not scene_id:
            self.hint.setText("未指定场景：请从场景资源图双击节点进入")
            self._apply_elements([])
            return
        self._load_elements()
        self._load_base_image()
        if self._pending_scene_lookup:
            self._request_seq += 1
            self._call_http("get", ROUTE_SCENES, timeout=15.0,
                            tag=("scene.lookup", scene_id, self._request_seq))

    def _open_demo(self) -> None:
        from ui.views.demo_data import demo_resource_payload

        scenes = demo_resource_payload()["scenes"]
        scene = scenes[0]
        self._scene_id = str(scene.get("id"))
        self._scene_name = str(scene.get("name"))
        self._update_title()
        self._apply_elements(scene.get("elements") or [])
        self.canvas.set_base_image(None)
        self.base_tag.setText("无底图(白色占位)")
        set_prop(self.base_tag, "tag", "warning")
        self.base_path_label.setText(f"test_scene/{self._scene_name}.png")
        self.scene_name_edit.setText(self._scene_name)
        self._show_props("scene")
        self.hint.setText("演示模式：以上为示例数据（未连接后端）")

    def refresh_scene(self) -> None:
        self._cancel_canvas_mode()
        if self._http is None:
            self._open_demo()
            return
        if not self._scene_id:
            self.hint.setText("未指定场景")
            return
        self._load_elements()
        self._load_base_image()

    def _load_elements(self) -> None:
        self.hint.setText("正在加载元素…")
        self._elements_seq += 1
        self._call_http(
            "get", f"{ROUTE_SCENES}/{self._scene_id}/elements", timeout=20.0,
            tag=("scene.elements", self._scene_id, self._elements_seq))

    def _load_base_image(self) -> None:
        if self._http is None or not self._scene_id:
            return
        self._base_seq += 1
        self._call_http(
            "get_bytes", f"{ROUTE_SCENES}/{self._scene_id}/base_image",
            timeout=30.0,
            tag=("scene.base_image.load", self._scene_id, self._base_seq))

    def _update_title(self) -> None:
        self.title.setText(f"场景编辑器：{self._scene_name or '未选择场景'}")

    # ---------------------------------------------------------------- 渲染
    def _apply_elements(self, elements) -> None:
        self._elements = list(elements or [])
        self.tree_count.setText(str(len(self._elements)))
        self.tree.blockSignals(True)
        self.tree.clear()
        root = QTreeWidgetItem([self._scene_name or "场景", ""])
        self.tree.addTopLevelItem(root)
        for element in self._elements:
            name, color = badge_for(element)
            item = QTreeWidgetItem(
                [str(element.get("name", "")), name])
            item.setData(0, Qt.ItemDataRole.UserRole, element)
            item.setForeground(1, QColor(color))
            root.addChild(item)
        root.setExpanded(True)
        self.tree.blockSignals(False)
        # 保持选中
        old_selected_id = str((self._element or {}).get("id") or "")
        if self._element:
            target_id = self._element.get("id")
            self._element = next((element for element in self._elements
                                  if element.get("id") == target_id), None)
        if self._element is None:
            if old_selected_id:
                self._bump_generation()
            self._element = None
            self._show_props("scene")
        else:
            self._load_element_form(self._element)
        self.canvas.set_selected_element(self._element)
        self.scene_count_label.setText(str(len(self._elements)))
        self.hint.setText(f"已加载 {len(self._elements)} 个元素")

    def _find_element(self, element_id: str) -> dict | None:
        return next((element for element in self._elements
                     if element.get("id") == element_id), None)

    def _show_props(self, mode: str) -> None:
        if mode == "scene":
            self._scene_name_form_fill()
            self.props_stack.setCurrentWidget(self.props_scene)
        elif mode == "element":
            self.props_stack.setCurrentWidget(self.props_element)
        else:
            self.props_stack.setCurrentWidget(self.props_empty)

    def refresh_theme(self) -> None:
        """H-09：主题切换后刷新元素树角标/属性色（保留当前表单与选中）。"""
        root = self.tree.topLevelItem(0)
        if root is not None:
            for index in range(root.childCount()):
                item = root.child(index)
                element = item.data(0, Qt.ItemDataRole.UserRole)
                if isinstance(element, dict):
                    item.setForeground(1, QColor(badge_for(element)[1]))
        if self._element:
            _name, color = badge_for(self._element)
            self.element_badge.setStyleSheet(f"color: {color};")

    def _scene_name_form_fill(self) -> None:
        self.scene_name_edit.setText(self._scene_name)
        if self._scene_id:
            self.base_path_label.setText(f"test_scene/{self._scene_name}.png")
        else:
            self.base_path_label.setText("—")
        self.scene_count_label.setText(str(len(self._elements)))

    def _on_tree_selection(self, current: QTreeWidgetItem | None, _previous=None) -> None:
        if current is None:
            return
        self._cancel_canvas_mode()
        if current.parent() is None:
            # 根节点 = 场景属性
            self._bump_generation()
            self._element = None
            self.canvas.set_selected_element(None)
            self._show_props("scene")
            return
        element = current.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(element, dict):
            return
        self._bump_generation()
        self._element = element
        self.canvas.set_selected_element(element)
        self._load_element_form(element)
        self._show_props("element")

    def _load_element_form(self, element: dict) -> None:
        element_type = int(element.get("element_type") or 0)
        index = self.el_type_box.findData(element_type)
        self.el_type_box.blockSignals(True)
        if index >= 0:
            self.el_type_box.setCurrentIndex(index)
        self.el_type_box.blockSignals(False)
        self.el_name_edit.setText(str(element.get("name", "")))
        symbol = bool(element.get("symbol"))
        self.img_symbol_check.setChecked(symbol and element_type == ELEMENT_TYPE_IMG)
        self.ocr_symbol_check.setChecked(symbol and element_type == ELEMENT_TYPE_OCR)
        match_index = self.el_match_box.findData(int(element.get("match_type") or 0))
        if match_index >= 0:
            self.el_match_box.setCurrentIndex(match_index)
        self.el_threshold_spin.setValue(float(element.get("threshold") or 0.0))
        self.ocr_score_spin.setValue(float(element.get("ocr_min_score") or 0.0))
        self.roi_label.setText(self._roi_text(element))
        self.ocr_roi_label.setText(self._roi_text(element))
        self.ratio_label.setText(
            f"({float(element.get('ratio_x') or 0.0):.2f}, "
            f"{float(element.get('ratio_y') or 0.0):.2f})")
        self.coord_label.setText(
            f"({int(element.get('coordinate_x') or 0)}, "
            f"{int(element.get('coordinate_y') or 0)})")
        name, color = badge_for(element)
        self.element_badge.setText(name)
        self.element_badge.setStyleSheet(f"color: {color};")
        self._sync_type_page(element_type)

    def _sync_type_page(self, element_type: int) -> None:
        page_index = {ELEMENT_TYPE_IMG: 0, ELEMENT_TYPE_COORDINATE: 1,
                      ELEMENT_TYPE_OCR: 2}.get(element_type, 0)
        self.type_stack.setCurrentIndex(page_index)

    def _on_element_type_changed(self, _index: int) -> None:
        if self._element is None:
            return
        self._sync_type_page(int(self.el_type_box.currentData()))
        # 切换类型后角标要跟着变
        preview = dict(self._element)
        preview["element_type"] = int(self.el_type_box.currentData())
        name, color = badge_for(preview)
        self.element_badge.setText(name)
        self.element_badge.setStyleSheet(f"color: {color};")

    @staticmethod
    def _roi_text(element: dict) -> str:
        roi_w = int(element.get("roi_width") or 0)
        roi_h = int(element.get("roi_height") or 0)
        if roi_w <= 0 or roi_h <= 0:
            return "未设置"
        return "{} {} {} {}".format(
            int(element.get("roi_x") or 0), int(element.get("roi_y") or 0),
            roi_w, roi_h)

    # ---------------------------------------------------------------- 表单
    def _symbol_checked(self) -> bool:
        element_type = int(self.el_type_box.currentData())
        if element_type == ELEMENT_TYPE_OCR:
            return self.ocr_symbol_check.isChecked()
        return self.img_symbol_check.isChecked()

    def _on_symbol_toggled(self, checked: bool) -> None:
        # 旧前端：勾选标志后名字自动改为「标志」
        if checked:
            self.el_name_edit.setText("标志")

    def element_payload(self, base_element: dict | None = None) -> dict:
        """当前元素属性表单 → 更新/新建请求体。"""
        source = base_element if base_element is not None else self._element
        base = dict(source) if source else {}
        element_type = int(self.el_type_box.currentData())
        return {
            "name": self.el_name_edit.text().strip(),
            "symbol": self._symbol_checked(),
            "element_type": element_type,
            "match_type": int(self.el_match_box.currentData()),
            "threshold": float(self.el_threshold_spin.value()),
            "ratio_x": float(base.get("ratio_x") or 0.5),
            "ratio_y": float(base.get("ratio_y") or 0.5),
            "roi_x": int(base.get("roi_x") or 0),
            "roi_y": int(base.get("roi_y") or 0),
            "roi_width": int(base.get("roi_width") or 0),
            "roi_height": int(base.get("roi_height") or 0),
            "ocr_min_score": float(self.ocr_score_spin.value()),
            "coordinate_x": int(base.get("coordinate_x") or 0),
            "coordinate_y": int(base.get("coordinate_y") or 0),
        }

    # ---------------------------------------------------------------- 画布点选
    def _cancel_canvas_mode(self) -> None:
        if self.canvas.mode() is not None:
            self.canvas.set_mode(None)

    def _on_canvas_mode_changed(self, mode) -> None:
        if mode == "roi":
            self.mode_hint.setText("框选 ROI 模式：拖拽鼠标绘制区域")
            self.mode_hint.setVisible(True)
            self.hint.setText("框选 ROI 模式：在底图上拖拽绘制区域（Esc 或再点按钮取消）")
        elif mode == "coordinate":
            self.mode_hint.setText("坐标点选模式：点击底图设置坐标")
            self.mode_hint.setVisible(True)
            self.hint.setText("坐标点选模式：点击底图拾取坐标（Esc 或再点按钮取消）")
        else:
            self.mode_hint.setVisible(False)

    def _on_enter_roi_mode(self) -> None:
        if not self._element:
            self.hint.setText("请先选择元素")
            return
        if self.canvas.mode() == "roi":
            self._cancel_canvas_mode()
            return
        element_type = int(self._element.get("element_type") or 0)
        if element_type not in (ELEMENT_TYPE_IMG, ELEMENT_TYPE_OCR):
            self.hint.setText("仅 IMG / OCR 元素支持 ROI 框选")
            return
        self.canvas.set_mode("roi")

    def _on_enter_coord_mode(self) -> None:
        if not self._element:
            self.hint.setText("请先选择元素")
            return
        if self.canvas.mode() == "coordinate":
            self._cancel_canvas_mode()
            return
        if int(self._element.get("element_type") or 0) != ELEMENT_TYPE_COORDINATE:
            self.hint.setText("仅 COORDINATE 元素支持坐标点选")
            return
        self.canvas.set_mode("coordinate")

    def _on_roi_selected(self, roi_x: int, roi_y: int,
                         roi_w: int, roi_h: int) -> None:
        if not self._element:
            return
        self._element = dict(self._element)
        self._element.update({"roi_x": roi_x, "roi_y": roi_y,
                              "roi_width": roi_w, "roi_height": roi_h})
        # 更新元素树里的同一份数据，避免保存后刷新又回滚
        self._replace_element_in_list(self._element)
        self.roi_label.setText(self._roi_text(self._element))
        self.ocr_roi_label.setText(self._roi_text(self._element))
        self.canvas.set_selected_element(self._element)
        self.hint.setText("已框选 ROI（点「保存修改」写入数据库）")

    def _on_coordinate_picked(self, coord_x: int, coord_y: int) -> None:
        if not self._element:
            return
        self._element = dict(self._element)
        self._element.update({"coordinate_x": coord_x, "coordinate_y": coord_y})
        self._replace_element_in_list(self._element)
        self.coord_label.setText(f"({coord_x}, {coord_y})")
        self.canvas.set_selected_element(self._element)
        self.hint.setText("已拾取坐标（点「保存修改」写入数据库）")

    def _replace_element_in_list(self, element: dict) -> None:
        for index, current in enumerate(self._elements):
            if current.get("id") == element.get("id"):
                self._elements[index] = element
                break

    # ---- Ratio 点选（点元素图片，确定后立即保存——旧前端 onRatioConfirm 行为）
    def _on_ratio_pick(self) -> None:
        if not self._require_http():
            return
        if not self._element:
            self.hint.setText("请先选择元素")
            return
        if int(self._element.get("element_type") or 0) != ELEMENT_TYPE_IMG:
            self.hint.setText("仅 IMG 元素可设置 Ratio")
            return
        self._pending_image_element = str(self._element.get("id", ""))
        self._pending_image_action = "ratio"
        self.hint.setText("正在加载元素图片…")
        self._request_element_image("ratio")

    def _request_element_image(self, action: str) -> bool:
        if self._http is None or not self._element:
            return False
        eid = str(self._element.get("id", ""))
        if not eid:
            return False
        self._request_seq += 1
        seq = self._request_seq
        snapshot = dict(self._element)
        req = {
            "seq": seq, "element_id": eid, "snapshot": snapshot,
            "action": str(action), "generation": self._generation,
            "scene_id": self._scene_id,
        }
        self._pending_image_element = eid
        self._pending_image_action = str(action)
        self._pending_image_requests[seq] = req
        self._image_latest_seq[eid] = seq
        self._legacy_image_request = req
        tag = ("scene.element.image", eid, seq, str(action),
               self._generation)
        self._call_http(
            "get_bytes", f"/api/resource/elements/{eid}/image", timeout=15.0,
            tag=tag)
        return True

    def _open_ratio_dialog(self, pixmap, request: dict | None = None) -> None:
        from ui.dialogs.ratio_dialog import RatioDialog

        snapshot = dict(request["snapshot"]) if request else dict(self._element or {})
        eid = str(snapshot.get("id") or "")
        current = (float(snapshot.get("ratio_x") or 0.5),
                   float(snapshot.get("ratio_y") or 0.5))
        dialog = RatioDialog(pixmap, current, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        if request is not None:
            if self._generation != request.get("generation"):
                return                       # 对话框期间选中/场景已变：不写错元素
            current_element = self._element or {}
            if str(current_element.get("id") or "") != eid:
                return
        if not eid:
            return
        ratio_x, ratio_y = dialog.ratio()
        updated = dict(snapshot)
        updated.update({"ratio_x": ratio_x, "ratio_y": ratio_y})
        self._replace_element_in_list(updated)
        if self._element is not None and str(self._element.get("id")) == eid:
            self._element = dict(updated)
        self.ratio_label.setText(f"({ratio_x:.2f}, {ratio_y:.2f})")
        self.canvas.set_selected_element(self._element)
        self.hint.setText(f"Ratio 已更新为 ({ratio_x:.2f}, {ratio_y:.2f})，正在保存…")
        self._on_save_element(updated)

    # ---------------------------------------------------------------- 场景操作
    def _require_http(self) -> bool:
        if self._http is None:
            self.hint.setText("演示模式：写操作需要连接后端")
            return False
        return True

    def _on_save_scene_name(self) -> None:
        if not self._require_http():
            return
        name = self.scene_name_edit.text().strip()
        if not name:
            self.hint.setText("场景名称不能为空")
            return
        if not self._scene_id:
            self.hint.setText("未指定场景")
            return
        self.hint.setText("正在保存场景名…")
        self._request_seq += 1
        self._call_http("put", f"{ROUTE_SCENES}/{self._scene_id}", {"name": name},
                        tag=("scene.save", self._scene_id, self._request_seq))

    def _on_scene_match(self) -> None:
        if not self._require_http():
            return
        if not self._scene_id:
            self.hint.setText("未指定场景")
            return
        self.scene_match_btn.setEnabled(False)
        self.scene_match_result.setText("正在识别当前场景…")
        self.hint.setText("正在识别当前场景…")
        self._request_seq += 1
        self._call_http("post", f"{ROUTE_SCENES}/{self._scene_id}/match",
                        tag=("scene.match", self._scene_id, self._request_seq))

    def _on_pick_base_image(self) -> None:
        if not self._require_http():
            return
        from PySide6.QtWidgets import QFileDialog

        path, _f = QFileDialog.getOpenFileName(
            self, "选择场景底图", "", "PNG 图片 (*.png)")
        if path:
            self._on_upload_base_file(path)

    def _on_upload_base_file(self, path: str) -> None:
        if not self._require_http():
            return
        if not self._scene_id:
            self.hint.setText("未指定场景")
            return
        self.hint.setText("正在上传场景底图…")
        self._base_seq += 1
        self._call_http("post_file",
                        f"{ROUTE_SCENES}/{self._scene_id}/base_image", path,
                        tag=("scene.base_image.upload", self._scene_id,
                             self._base_seq))

    # ---------------------------------------------------------------- 元素操作
    def _on_add_element(self) -> None:
        if not self._require_http():
            return
        if not self._scene_id:
            self.hint.setText("未指定场景")
            return
        dialog = ElementDialog(scene_id=self._scene_id, parent=self,
                               type_defaults=True,
                               base_size=self.canvas.base_size())
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        payload = dialog.payload()
        payload["scene_id"] = self._scene_id
        self.hint.setText(f"正在新建元素「{payload['name']}」…")
        self._request_seq += 1
        self._call_http("post", "/api/resource/elements", payload,
                        tag=("scene.element.add", "", self._scene_id,
                             self._generation, self._request_seq))

    def _on_save_element(self, element_snapshot: dict | None = None) -> None:
        if not self._require_http():
            return
        if isinstance(element_snapshot, bool):
            element_snapshot = None
        snapshot = dict(element_snapshot) if element_snapshot is not None else (
            dict(self._element) if self._element else None)
        if not snapshot:
            self.hint.setText("请先选择元素")
            return
        eid = str(snapshot.get("id") or "")
        if not eid:
            self.hint.setText("元素缺少 id，无法保存")
            return
        payload = self.element_payload(snapshot)
        if not payload["name"]:
            self.hint.setText("元素名称不能为空")
            return
        self.hint.setText("正在保存元素修改…")
        self._request_seq += 1
        tag = ("scene.element.save", eid, self._scene_id, self._generation,
               self._request_seq)
        if element_snapshot is not None:
            tag = ("scene.element.ratio_save", eid, self._scene_id,
                   self._generation, self._request_seq)
        self._call_http("put", f"/api/resource/elements/{eid}", payload, tag=tag)

    def _on_delete_element(self) -> None:
        if not self._require_http():
            return
        if not self._element:
            self.hint.setText("请先选择元素")
            return
        if not confirm_dialog.confirm(
                self, "删除元素",
                f"确定删除元素「{self._element.get('name', '')}」？",
                confirm_text="删除", destructive=True):
            return
        eid = str(self._element.get("id") or "")
        self._bump_generation()
        self.hint.setText("正在删除元素…")
        self._request_seq += 1
        self._call_http("delete", f"/api/resource/elements/{eid}",
                        tag=("scene.element.delete", eid, self._scene_id,
                             self._generation, self._request_seq))

    def _on_view_image(self) -> None:
        if not self._require_http():
            return
        if not self._element:
            self.hint.setText("请先选择元素")
            return
        self.hint.setText("正在加载元素图片…")
        self._request_element_image("view")

    def _on_pick_image(self) -> None:
        if not self._require_http():
            return
        if not self._element:
            self.hint.setText("请先选择元素")
            return
        if int(self._element.get("element_type") or 0) != ELEMENT_TYPE_IMG:
            self.hint.setText("仅 IMG 元素可设置图片")
            return
        from PySide6.QtWidgets import QFileDialog

        path, _f = QFileDialog.getOpenFileName(
            self, "选择元素图片", "", "图片 (*.png *.jpg *.jpeg *.bmp);;所有文件 (*.*)")
        if not path:
            return
        self.hint.setText("正在上传元素图片…")
        self._request_seq += 1
        self._call_http("post_file",
                        f"/api/resource/elements/{self._element.get('id')}/image",
                        path,
                        tag=("scene.element.upload", str(self._element.get("id")),
                             self._scene_id, self._generation, self._request_seq))

    def _on_element_match(self) -> None:
        if not self._require_http():
            return
        if not self._element:
            self.hint.setText("请先选择元素")
            return
        self.match_btn.setEnabled(False)
        self.element_match_result.setText("正在执行匹配…")
        self.hint.setText("正在执行匹配…")
        eid = str(self._element.get("id"))
        self._request_seq += 1
        self._call_http("post", f"/api/resource/elements/{eid}/match",
                        tag=("scene.element.match", eid, self._scene_id,
                             self._generation, self._request_seq))

    def _on_element_ocr(self) -> None:
        if not self._require_http():
            return
        if not self._element:
            self.hint.setText("请先选择元素")
            return
        self.ocr_btn.setEnabled(False)
        self.element_match_result.setText("正在执行 OCR 识别…")
        self.hint.setText("正在执行 OCR 识别…")
        eid = str(self._element.get("id"))
        self._request_seq += 1
        self._call_http("post", f"/api/resource/elements/{eid}/ocr",
                        tag=("scene.element.ocr", eid, self._scene_id,
                             self._generation, self._request_seq))

    # ---------------------------------------------------------------- 响应
    def _validate_image_request(self, tag) -> dict | None:
        if not (isinstance(tag, tuple) and len(tag) >= 5
                and tag[0] == "scene.element.image"):
            return None
        _kind, eid, seq, action, gen = tag[:5]
        req = self._pending_image_requests.pop(seq, None)
        if req is not None and self._legacy_image_request is req:
            self._legacy_image_request = None
        if req is None:
            return None
        if self._image_latest_seq.get(str(eid)) != seq:
            return None
        if (req.get("element_id") != eid or req.get("action") != action
                or req.get("generation") != gen
                or self._generation != gen or self._scene_id != req.get("scene_id")):
            return None
        current = self._element or {}
        if str(current.get("id") or "") != str(eid):
            return None
        if not any(str(el.get("id") or "") == str(eid) for el in self._elements):
            return None
        return req

    def _deliver_element_image(self, req: dict, pixmap: QPixmap) -> None:
        snapshot = dict(req.get("snapshot") or {})
        action = str(req.get("action") or "view")
        eid = str(req.get("element_id") or snapshot.get("id") or "")
        if action == "ratio":
            if pixmap.isNull():
                self.hint.setText("元素图片不存在，无法设置 Ratio")
                return
            self._open_ratio_dialog(pixmap, request=req)
            return
        name = str(snapshot.get("name") or "")
        dialog = ImageViewDialog(f"元素图片 · {name}", pixmap, self)
        dialog.exec()
        if eid and str((self._element or {}).get("id") or "") == eid:
            self.hint.setText(f"已查看元素图片：{name}")

    def _apply_base_image_bytes(self, pixmap: QPixmap) -> None:
        if pixmap.isNull():
            self.canvas.set_base_image(None)
            self.base_tag.setText("无底图(白色占位)")
            set_prop(self.base_tag, "tag", "warning")
            self.hint.setText("该场景没有可用底图")
        else:
            self.canvas.set_base_image(pixmap)
            width, height = pixmap.width(), pixmap.height()
            self.base_tag.setText(f"底图 {width}×{height}")
            set_prop(self.base_tag, "tag", "success")

    def _on_bytes_tagged(self, path: str, tag, data: bytes) -> None:
        kind = tag[0] if isinstance(tag, tuple) and tag else ""
        if kind == "scene.element.image":
            req = self._validate_image_request(tag)
            if req is None:
                return                       # 迟到/非当前选中/已切换场景：静默丢弃
            pixmap = QPixmap()
            if data:
                pixmap.loadFromData(bytes(data))
            self._pending_image_element = ""
            self._pending_image_action = ""
            self._deliver_element_image(req, pixmap)
            return
        if kind == "scene.base_image.load":
            scene_id = str(tag[1]) if len(tag) > 1 else ""
            seq = tag[2] if len(tag) > 2 else 0
            if scene_id != self._scene_id or seq != self._base_seq:
                return
            pixmap = QPixmap()
            if data:
                pixmap.loadFromData(bytes(data))
            self._apply_base_image_bytes(pixmap)
            return
        if kind == "scene.heatmap":
            scene_id = str(tag[1]) if len(tag) > 1 else ""
            eid = str(tag[2]) if len(tag) > 2 else ""
            seq = tag[3] if len(tag) > 3 else 0
            gen = tag[4] if len(tag) > 4 else -1
            req = self._pending_heatmaps.pop(seq, None)
            if (req is None or scene_id != self._scene_id
                    or scene_id != req.get("scene_id") or eid != req.get("element_id")
                    or gen != self._generation or gen != req.get("generation")):
                return
            pixmap = QPixmap()
            if data:
                pixmap.loadFromData(bytes(data))
            self._open_heatmap_dialog(eid, pixmap)
            return
        self._on_bytes(path, data)

    def _on_json_tagged(self, path: str, tag, data) -> None:
        kind = tag[0] if isinstance(tag, tuple) and tag else ""
        result = data if isinstance(data, dict) else {}
        if kind == "scene.elements":
            if (len(tag) < 3 or tag[1] != self._scene_id
                    or tag[2] != self._elements_seq):
                return                       # 旧场景/旧列表回执
            self._apply_elements(result.get("elements"))
            return
        if kind == "scene.base_image.upload":
            if len(tag) < 3 or tag[1] != self._scene_id or tag[2] != self._base_seq:
                return
            if result.get("ok"):
                self.hint.setText("底图已更新，正在重新加载…")
                self._load_base_image()
            else:
                self.hint.setText(f"底图上传失败：{result.get('detail') or result}")
            return
        if kind == "scene.lookup":
            if len(tag) < 2 or tag[1] != self._scene_id:
                return
            if isinstance(result.get("scenes"), list):
                for scene in result.get("scenes") or []:
                    if str(scene.get("id")) == self._scene_id:
                        self._scene_name = str(scene.get("name", ""))
                        break
                self._update_title()
                self._apply_elements(self._elements)
            return
        if kind == "scene.save":
            if len(tag) < 2 or tag[1] != self._scene_id:
                return
            if result.get("ok"):
                self._scene_name = self.scene_name_edit.text().strip()
                self._update_title()
                self._apply_elements(self._elements)
                self.hint.setText("场景已保存")
            else:
                self.hint.setText(f"场景操作失败：{result.get('detail') or result}")
            return
        if kind == "scene.match":
            if len(tag) < 3 or tag[1] != self._scene_id or tag[2] != self._request_seq:
                self.scene_match_btn.setEnabled(True)
                return
            self._show_scene_result(result)
            return
        if kind in ("scene.element.match", "scene.element.ocr"):
            eid = str(tag[1]) if len(tag) > 1 else ""
            scene_id = str(tag[2]) if len(tag) > 2 else ""
            gen = tag[3] if len(tag) > 3 else -1
            if (scene_id != self._scene_id or gen != self._generation
                    or eid != str((self._element or {}).get("id") or "")):
                self.match_btn.setEnabled(True)
                self.ocr_btn.setEnabled(True)
                return
            title = "元素 OCR 识别" if kind.endswith("ocr") else "元素匹配"
            self._show_result(title, result)
            return
        if kind in ("scene.element.add", "scene.element.delete",
                    "scene.element.save", "scene.element.ratio_save",
                    "scene.element.upload"):
            if len(tag) < 3 or tag[2] != self._scene_id:
                return
            if result.get("ok") or "element" in result:
                if kind == "scene.element.upload":
                    self.hint.setText("元素图片已更新，正在刷新…")
                elif kind == "scene.element.delete":
                    self.hint.setText("元素已删除，正在刷新…")
                else:
                    self.hint.setText("元素已保存，正在刷新…")
                self._load_elements()
            else:
                self.hint.setText(f"元素操作失败：{result.get('detail') or result}")
            return
        self._on_json(path, result)

    def _on_failed_tagged(self, path: str, tag, message: str) -> None:
        kind = tag[0] if isinstance(tag, tuple) and tag else ""
        if kind == "scene.element.image":
            req = self._validate_image_request(tag)
            if req is None:
                return
            self._pending_image_element = ""
            self._pending_image_action = ""
            self.hint.setText(f"元素图片加载失败：{message}")
            return
        if kind == "scene.base_image.load":
            if len(tag) > 2 and (tag[1] != self._scene_id or tag[2] != self._base_seq):
                return
            self.canvas.set_base_image(None)
            self.base_tag.setText("无底图(白色占位)")
            set_prop(self.base_tag, "tag", "warning")
            self.hint.setText(f"场景编辑器请求失败：{message}")
            return
        if kind == "scene.base_image.upload":
            if len(tag) > 2 and (tag[1] != self._scene_id or tag[2] != self._base_seq):
                return
            self.hint.setText(f"底图上传失败：{message}")
            return
        if kind == "scene.heatmap":
            seq = tag[3] if len(tag) > 3 else 0
            gen = tag[4] if len(tag) > 4 else -1
            req = self._pending_heatmaps.pop(seq, None)
            if (req is None or (len(tag) > 1 and tag[1] != self._scene_id)
                    or gen != self._generation):
                return
            self.hint.setText(f"热力图加载失败：{message}")
            return
        if kind in ("scene.match",):
            self.scene_match_btn.setEnabled(True)
            if len(tag) < 2 or tag[1] != self._scene_id:
                return
            self.scene_match_state.setText("识别失败")
            set_prop(self.scene_match_state, "tag", "error")
            self.scene_match_state.setVisible(True)
            self.hint.setText(f"场景编辑器请求失败：{message}")
            return
        if kind in ("scene.element.match", "scene.element.ocr"):
            self.match_btn.setEnabled(True)
            self.ocr_btn.setEnabled(True)
            eid = str(tag[1]) if len(tag) > 1 else ""
            gen = tag[3] if len(tag) > 3 else -1
            if gen != self._generation or eid != str((self._element or {}).get("id") or ""):
                return
            label = self.element_match_result
            label.setText(f"执行失败：{message}")
            self.hint.setText(f"场景编辑器请求失败：{message}")
            return
        self._on_failed(path, message)

    def _on_json(self, path: str, data) -> None:
        route = path.split("?")[0]
        result = data if isinstance(data, dict) else {}
        if route.endswith("/base_image") and "ok" in result:
            if "/scenes/" in route and route.split("/scenes/")[-1].split("/base_image")[0] != self._scene_id:
                return                       # 别的场景的迟到响应，丢弃
            if result.get("ok"):
                self.hint.setText("底图已更新，正在重新加载…")
                self._load_base_image()
            else:
                self.hint.setText(f"底图上传失败：{result.get('detail') or result}")
            return
        if route.endswith("/elements") and "elements" in result:
            if "/scenes/" in route and route.split("/scenes/")[-1].split("/elements")[0] != self._scene_id:
                return                       # 切换场景后旧场景的元素列表，丢弃
            self._apply_elements(result.get("elements"))
            return
        if route.endswith("/resource/scenes") and "scenes" in result:
            for scene in result.get("scenes") or []:
                if str(scene.get("id")) == self._scene_id:
                    self._scene_name = str(scene.get("name", ""))
                    break
            self._update_title()
            self._apply_elements(self._elements)
            return
        if route.endswith("/match") or route.endswith("/ocr"):
            # 场景识别响应带场景 id；切换场景后旧场景的响应必须丢弃
            if "/scenes/" in route:
                route_scene = route.split("/scenes/")[-1].split("/")[0]
                if route_scene != self._scene_id:
                    self.scene_match_btn.setEnabled(True)
                    return
                self._show_scene_result(result)
                return
            title = "元素 OCR 识别" if route.endswith("/ocr") else "元素匹配"
            self._show_result(title, result)
            return
        if "/resource/scenes" in route:
            if result.get("ok"):
                self._scene_name = self.scene_name_edit.text().strip()
                self._update_title()
                self._apply_elements(self._elements)
                self.hint.setText("场景已保存")
            else:
                self.hint.setText(f"场景操作失败：{result.get('detail') or result}")
            return
        if "/resource/elements" in route:
            if result.get("ok") or "element" in result:
                self.hint.setText("元素已保存，正在刷新…")
            else:
                self.hint.setText(f"元素操作失败：{result.get('detail') or result}")
                return
            self._load_elements()

    def _on_bytes(self, path: str, data: bytes) -> None:
        route = path.split("?")[0]
        if "/match-heatmap/" in route:
            scene_part = route.split("/scenes/")[-1].split("/match-heatmap/")[0]
            if scene_part != self._scene_id:
                return                       # 别的场景的迟到热力图
            pixmap = QPixmap()
            if data:
                pixmap.loadFromData(bytes(data))
            element_id = route.split("/match-heatmap/")[-1].split("?")[0]
            self._open_heatmap_dialog(element_id, pixmap)
            return
        if route.endswith("/base_image") and "/scenes/" in route:
            route_scene = route.split("/scenes/")[-1].split("/base_image")[0]
            if route_scene != self._scene_id:
                return                       # 不是当前场景的底图：不解码、不画（防闪屏）
        pixmap = QPixmap()
        if data:
            pixmap.loadFromData(bytes(data))
        if route.endswith("/base_image"):
            if pixmap.isNull():
                self.canvas.set_base_image(None)
                self.base_tag.setText("无底图(白色占位)")
                set_prop(self.base_tag, "tag", "warning")
                self.hint.setText("该场景没有可用底图")
            else:
                self.canvas.set_base_image(pixmap)
                width, height = pixmap.width(), pixmap.height()
                self.base_tag.setText(f"底图 {width}×{height}")
                set_prop(self.base_tag, "tag", "success")
            return
        if "/elements/" in route and route.endswith("/image"):
            eid = route.split("/elements/", 1)[-1].split("/image", 1)[0]
            req = self._legacy_image_request
            self._legacy_image_request = None
            if req is None:
                return                       # 未匹配到请求快照（或已在切换时失效）
            if req.get("element_id") != eid or req.get("generation") != self._generation:
                return
            current = self._element or {}
            if str(current.get("id") or "") != eid:
                return
            if not any(str(el.get("id") or "") == eid for el in self._elements):
                return
            self._pending_image_element = ""
            self._pending_image_action = ""
            self._deliver_element_image(req, pixmap)
            return

    def _on_failed(self, path: str, message: str) -> None:
        route = path.split("?")[0]
        if "/match-heatmap/" in route:
            scene_part = route.split("/scenes/")[-1].split("/match-heatmap/")[0]
            if scene_part == self._scene_id:
                self.hint.setText(f"热力图加载失败：{message}")
            return
        if route.endswith("/base_image") and "/scenes/" in route:
            route_scene = route.split("/scenes/")[-1].split("/base_image")[0]
            if route_scene != self._scene_id:
                return                       # 别的场景的迟到失败，不影响当前编辑器
            self.canvas.set_base_image(None)
            self.base_tag.setText("无底图(白色占位)")
            set_prop(self.base_tag, "tag", "warning")
        if route.endswith("/match") or route.endswith("/ocr"):
            self.scene_match_btn.setEnabled(True)
            self.match_btn.setEnabled(True)
            self.ocr_btn.setEnabled(True)
            label = self.scene_match_result if "/scenes/" in route else self.element_match_result
            label.setText(f"执行失败：{message}")
            if "/scenes/" in route:
                self.scene_match_state.setText("识别失败")
                set_prop(self.scene_match_state, "tag", "error")
                self.scene_match_state.setVisible(True)
        self.hint.setText(f"场景编辑器请求失败：{message}")

    # ---------------------------------------------------------------- 结果展示
    def _clear_heatmap_buttons(self) -> None:
        while self.scene_heatmap_layout.count():
            item = self.scene_heatmap_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.scene_heatmap_box.setVisible(False)
        self._heatmap_meta = {}

    def _show_scene_result(self, result: dict) -> None:
        """场景识别结果：成功/失败一句话 + 失败标志元素指标 + 热力图入口。

        2026-12-08 起不再弹 modal，也不直接打印 JSON（用户要求人类可读）。
        """
        self.scene_match_btn.setEnabled(True)
        self._clear_heatmap_buttons()
        failure = result.get("failure") if isinstance(result.get("failure"), dict) else {}
        self._scene_failure = failure
        self.scene_match_state.setVisible(True)

        if not result.get("ok", True) or result.get("error"):
            self.scene_match_state.setText("识别失败")
            set_prop(self.scene_match_state, "tag", "error")
            self.scene_match_result.setText(
                f"识别失败：{result.get('error') or '请求失败'}")
            self.hint.setText("场景识别失败")
            return

        recognized = str(result.get("recognized") or "")
        scene_name = str(result.get("scene_name") or self._scene_name or "")
        if result.get("matched"):
            self.scene_match_state.setText("识别成功")
            set_prop(self.scene_match_state, "tag", "success")
            self.scene_match_result.setText(
                f"识别成功：当前底图 = 「{scene_name}」（识别结果：{recognized}）")
            self.hint.setText("场景识别成功")
            return

        self.scene_match_state.setText("识别失败")
        set_prop(self.scene_match_state, "tag", "error")
        lines: list[str] = []
        if recognized:
            lines.append(f"识别结果：{recognized}（与当前场景「{scene_name}」不一致）")
        symbols = failure.get("symbols") or []
        reason = str(failure.get("reason") or "")
        if reason == "no_symbol" or not symbols:
            lines.append("该场景没有标志元素，无法匹配；请勾选至少一个元素的「标志元素」。")
        else:
            lines.append(f"当前场景标志元素（{len(symbols)} 个）：")
            for item in symbols:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "")
                max_score = item.get("max_score")
                threshold = item.get("threshold")
                if max_score is not None and threshold is not None:
                    line = (f"标志元素「{name}」：最高相似度 {float(max_score):.3f}"
                            f" {'≥' if item.get('hit') else '<'} 阈值 {float(threshold):.3f}")
                    roi = item.get("roi")
                    if isinstance(roi, (list, tuple)) and len(roi) == 4:
                        line += (f"；ROI (x={int(roi[0])}, y={int(roi[1])}, "
                                 f"w={int(roi[2])}, h={int(roi[3])})")
                    if not item.get("hit"):
                        line += f"；建议阈值 ≤ {float(max_score):.3f}"
                else:
                    line = f"标志元素「{name}」：未命中"
                    if item.get("reason"):
                        line += f"（{item.get('reason')}）"
                lines.append(line)
            if failure.get("error"):
                lines.append(f"诊断提示：{failure.get('error')}")

            for item in symbols:
                if not isinstance(item, dict) or not item.get("heatmap_available"):
                    continue
                element_id = str(item.get("element_id") or "")
                if not element_id:
                    continue
                self._heatmap_meta[element_id] = item
                button = compact_button(f"查看「{item.get('name') or ''}」热力图")
                button.clicked.connect(
                    lambda _checked=False, eid=element_id: self._request_heatmap(eid))
                self.scene_heatmap_layout.addWidget(button)
            if self._heatmap_meta:
                self.scene_heatmap_box.setVisible(True)

        self.scene_match_result.setText("\n".join(lines))
        self.hint.setText("场景识别失败")

    def _request_heatmap(self, element_id: str) -> None:
        if not self._require_http():
            return
        if not self._scene_id:
            self.hint.setText("未指定场景")
            return
        self._pending_heatmap_element = element_id
        self.hint.setText("正在加载模板匹配热力图…")
        self._heatmap_seq += 1
        seq = self._heatmap_seq
        self._pending_heatmaps[seq] = {
            "element_id": element_id, "scene_id": self._scene_id,
            "generation": self._generation, "seq": seq,
        }
        self._call_http(
            "get_bytes",
            f"{ROUTE_SCENES}/{self._scene_id}/match-heatmap/{element_id}",
            timeout=20.0,
            tag=("scene.heatmap", self._scene_id, element_id, seq,
                 self._generation))

    def _open_heatmap_dialog(self, element_id: str, pixmap: QPixmap) -> None:
        info = dict(self._heatmap_meta.get(element_id) or {})
        dialog = MatchHeatmapDialog(pixmap, info, self)

        def _cleanup(_result: int = 0, target=dialog) -> None:
            if target in self._heatmap_dialogs:
                self._heatmap_dialogs.remove(target)

        dialog.finished.connect(_cleanup)
        self._heatmap_dialogs.append(dialog)
        dialog.show()
        self.hint.setText("模板匹配热力图已打开")

    def _show_result(self, title: str, result: dict) -> None:
        """元素匹配/OCR 结果内联展示（人类可读，不再打印 JSON/放 modal）。"""
        text = ""
        if title == "元素 OCR 识别":
            results = result.get("results")
            if not result.get("ok", True) or result.get("error"):
                text = f"识别失败：{result.get('error') or '请求失败'}"
            elif isinstance(results, list):
                if results:
                    text = f"识别成功：识别到 {len(results)} 条文本\n"
                    rows = []
                    for item in results[:10]:
                        if isinstance(item, dict):
                            box = item.get("box") or []
                            pos = ""
                            if len(box) == 4:
                                pos = (f"（x={int(box[0])}, y={int(box[1])}, "
                                       f"w={int(box[2] - box[0])}, "
                                       f"h={int(box[3] - box[1])}）")
                            rows.append(f"· {item.get('text', '')}{pos}")
                    text += "\n".join(rows)
                    if len(results) > 10:
                        text += "\n…（完整结果见日志）"
                else:
                    text = "识别成功：未识别到文本"
            else:
                text = "识别成功：无文本结果"
        else:
            positions = result.get("positions") or []
            if not result.get("ok", True) or result.get("error"):
                text = f"匹配失败：{result.get('error') or '请求失败'}"
            elif result.get("matched"):
                count = int(result.get("count") or len(positions) or 0)
                text = f"匹配成功：找到 {count} 处"
                lines = []
                for pos in positions[:10]:
                    if isinstance(pos, (list, tuple)) and len(pos) == 4:
                        lines.append(
                            f"· (x={int(pos[0])}, y={int(pos[1])}, "
                            f"w={int(pos[2] - pos[0])}, h={int(pos[3] - pos[1])})")
                if lines:
                    text += "\n" + "\n".join(lines)
            else:
                text = "匹配失败：未找到模板匹配结果"

        target = self.element_match_result
        target.setText(text or "（无结果）")
        # 无论成功失败都恢复按钮，避免"识别一次后按钮永远置灰"
        self.scene_match_btn.setEnabled(True)
        self.match_btn.setEnabled(True)
        self.ocr_btn.setEnabled(True)
        self.hint.setText(f"{title}完成")


__all__ = ["SceneEditorPage", "badge_for", "BADGES", "TYPE_BADGE_KEY"]
