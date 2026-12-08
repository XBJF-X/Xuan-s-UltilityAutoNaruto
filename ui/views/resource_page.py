# -*- coding: utf-8 -*-
"""场景资源管理器（M7 S2.1d，对齐旧前端 ResourceManager.vue）。

旧前端这个页面的完整功能（见 ``docs/m7-resource-parity.md`` §5）：
* 顶部：标题 + 加载状态标签 + 批量刷新 + 新增场景；
* 左侧 260：场景搜索 + 场景列表（名称 + 元素数）；
* 右侧：未选场景空态 / 选中场景（标题 + 元素数 + 重命名 + 删除）+
  「元素列表」卡片（新增元素 + 分页 10 条/页的元素表：
  名称/类型/匹配/阈值/比例/ROI/点击坐标/操作[编辑、删除]）；
* 底部折叠区「场景跳转边管理」：源场景→目标场景 + 添加跳转 + 边表格（删除）；
* 场景弹窗（新增/重命名）：场景名称；
* 元素弹窗（``ui/dialogs/element_edit.py``）：全字段，编辑时禁用所属场景。

> 图片相关操作不在此页（旧前端放在场景编辑器：查看图片/选择图片/执行匹配），
> 本页保持"管理器 = 表单式增删改查 + 跳转边"的原样职责。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFrame, QHBoxLayout, QHeaderView,
    QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ui.api.client import HttpClient
from ui.dialogs.element_edit import ELEMENT_TYPES, MATCH_TYPES, ElementDialog
from ui.resources.theme import px
from ui.widgets.common import icon_button, set_prop, text_button

ROUTE_FULL = "/api/resource/full"
ROUTE_EDGES = "/api/resource/edges"

#: 场景列表项里存场景 id 的角色
SCENE_ID_ROLE = Qt.ItemDataRole.UserRole
#: 元素表第一列存元素 dict 的角色
ELEMENT_ROLE = Qt.ItemDataRole.UserRole + 1
#: 跳转边表第一列存边 dict 的角色
EDGE_ROLE = Qt.ItemDataRole.UserRole + 2

PAGE_SIZE = 10
ELEMENT_COLUMNS = ("名称", "类型", "匹配", "阈值", "比例", "ROI", "点击坐标", "操作")
EDGE_COLUMNS = ("源场景", "目标场景", "操作")
#: 表格里的短标签（完整名称放在 tooltip；与旧前端的数据一致，只是更紧凑）
SHORT_ELEMENT_TYPES = {0: "图像", 1: "坐标", 2: "OCR"}
SHORT_MATCH_TYPES = {0: "模板", 1: "SIFT"}


def _demo_payload() -> dict:
    """离线演示数据（截图/评审用；含分页与跳转边）。"""
    def element(index: int, name: str, element_type: int = 0,
                match_type: int = 0, threshold: float = 0.8,
                ratio: tuple[float, float] = (0.5, 0.5),
                roi: tuple[int, int, int, int] = (0, 0, 1600, 900),
                coord: tuple[int, int] = (0, 0), symbol: bool = False) -> dict:
        return {
            "id": f"demo-e{index}", "name": name, "scene_id": "demo-scene-1",
            "symbol": symbol, "element_type": element_type,
            "match_type": match_type, "threshold": threshold,
            "ratio_x": ratio[0], "ratio_y": ratio[1],
            "roi_x": roi[0], "roi_y": roi[1],
            "roi_width": roi[2], "roi_height": roi[3],
            "ocr_min_score": 0.6,
            "coordinate_x": coord[0], "coordinate_y": coord[1],
        }

    scene1_elements = [
        element(1, "返回", threshold=0.85, ratio=(0.05, 0.06),
                roi=(60, 30, 120, 60)),
        element(2, "开始游戏", threshold=0.8, ratio=(0.5, 0.7),
                roi=(650, 520, 300, 90)),
        element(3, "体力数值", element_type=2, ratio=(0.86, 0.12),
                roi=(1300, 90, 160, 40)),
        element(4, "领取", threshold=0.82),
        element(5, "关闭", threshold=0.75),
        element(6, "确定", threshold=0.8),
        element(7, "取消", threshold=0.8),
        element(8, "任务列表", threshold=0.85),
        element(9, "自动", threshold=0.8),
        element(10, "跳过", threshold=0.7),
        element(11, "点击空白", element_type=1,
                coord=(800, 450), symbol=True),
        element(12, "好友", threshold=0.8),
    ]
    return {
        "scenes": [
            {"id": "demo-scene-1", "name": "主场景", "elements": scene1_elements},
            {"id": "demo-scene-2", "name": "任务集会所",
             "elements": [element(21, "领取", threshold=0.82),
                          element(22, "刷新", threshold=0.8)]},
            {"id": "demo-scene-3", "name": "忍界指引", "elements": []},
        ]
    }


def _demo_edges() -> list[dict]:
    return [
        {"id": "demo-edge-1", "source_scene_id": "demo-scene-1",
         "target_scene_id": "demo-scene-2"},
        {"id": "demo-edge-2", "source_scene_id": "demo-scene-2",
         "target_scene_id": "demo-scene-3"},
    ]


class ResourcePage(QWidget):
    """场景资源管理器（表单式增删改查 + 跳转边管理）。"""

    back = Signal()

    def __init__(self, http: HttpClient | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._http = http
        self._scenes: list[dict] = []
        self._edges: list[dict] = []
        self._scene_id = ""
        self._page = 0
        #: 写操作后要恢复的选中场景
        self._restore_scene = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(12), px(16), px(12))
        root.setSpacing(px(10))

        # ---- 顶部工具栏 ----
        top = QHBoxLayout()
        top.setSpacing(px(8))
        self.back_btn = icon_button("ArrowBackBold", "返回卡片首页")
        self.back_btn.clicked.connect(self.back)
        top.addWidget(self.back_btn)
        self.title = QLabel("场景资源管理")
        self.title.setProperty("role", "title")
        top.addWidget(self.title)
        self.status_label = QLabel("加载中…")
        set_prop(self.status_label, "tag", "warning")
        top.addWidget(self.status_label)
        top.addStretch(1)
        self.batch_refresh_btn = text_button("批量刷新", "RefreshOutlined")
        self.batch_refresh_btn.clicked.connect(self.refresh)
        top.addWidget(self.batch_refresh_btn)
        self.add_scene_btn = text_button("新增场景", "AddOutlined", "primary")
        self.add_scene_btn.clicked.connect(self._on_add_scene)
        top.addWidget(self.add_scene_btn)
        root.addLayout(top)

        # ---- 主体：左场景列表 + 右元素管理 ----
        body = QHBoxLayout()
        body.setSpacing(px(10))

        left = QFrame()
        left.setObjectName("Panel")
        left.setFixedWidth(px(260))
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(px(10), px(10), px(10), px(10))
        left_layout.setSpacing(px(6))
        left_title = QLabel("场景列表")
        left_title.setProperty("role", "panel_title")
        left_layout.addWidget(left_title)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索场景")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter_scenes)
        left_layout.addWidget(self.search)
        self.scene_list = QListWidget()
        self.scene_list.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self.scene_list.currentItemChanged.connect(self._on_scene_changed)
        left_layout.addWidget(self.scene_list, 1)
        body.addWidget(left)

        right = QVBoxLayout()
        right.setSpacing(px(8))
        self.empty_label = QLabel("请选择左侧场景，或新建场景")
        self.empty_label.setProperty("role", "tertiary")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        right.addWidget(self.empty_label, 1)

        self.content = QWidget()
        content_layout = QVBoxLayout(self.content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(px(8))

        # 场景标题行
        scene_head = QHBoxLayout()
        scene_head.setSpacing(px(8))
        self.scene_title = QLabel("")
        self.scene_title.setProperty("role", "title")
        scene_head.addWidget(self.scene_title)
        self.scene_count = QLabel("")
        set_prop(self.scene_count, "tag", "info")
        scene_head.addWidget(self.scene_count)
        scene_head.addStretch(1)
        self.rename_scene_btn = text_button("重命名场景")
        self.rename_scene_btn.clicked.connect(self._on_rename_scene)
        scene_head.addWidget(self.rename_scene_btn)
        self.delete_scene_btn = text_button("删除场景")
        self.delete_scene_btn.clicked.connect(self._on_delete_scene)
        scene_head.addWidget(self.delete_scene_btn)
        content_layout.addLayout(scene_head)

        # 元素列表卡片
        elements_panel = QFrame()
        elements_panel.setObjectName("Panel")
        panel_layout = QVBoxLayout(elements_panel)
        panel_layout.setContentsMargins(px(10), px(10), px(10), px(8))
        panel_layout.setSpacing(px(6))
        list_head = QHBoxLayout()
        list_title = QLabel("元素列表")
        list_title.setProperty("role", "section")
        list_head.addWidget(list_title)
        list_head.addStretch(1)
        self.add_element_btn = text_button("新增元素", "AddOutlined", "primary")
        self.add_element_btn.clicked.connect(self._on_add_element)
        list_head.addWidget(self.add_element_btn)
        panel_layout.addLayout(list_head)
        self.element_table = QTableWidget(0, len(ELEMENT_COLUMNS))
        self.element_table.setHorizontalHeaderLabels(list(ELEMENT_COLUMNS))
        self.element_table.verticalHeader().setVisible(False)
        self.element_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.element_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.element_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        # 固定列宽：中文+按钮在窄窗口也放得下，不出现横向滚动把「操作」列挤出去
        # 这里的 width 是设计 token 值，px() 会按全局缩放换算；取值偏小是为了
        # 在 1120 默认窗口下 8 列全放得下（实测按 106/128 会触发横向滚动）
        for column, width in ((1, 50), (2, 52), (3, 52), (4, 84),
                              (5, 100), (6, 70), (7, 100)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            self.element_table.setColumnWidth(column, px(width))
        self.element_table.verticalHeader().setDefaultSectionSize(px(30))
        panel_layout.addWidget(self.element_table, 1)
        # 分页
        page_row = QHBoxLayout()
        page_row.setSpacing(px(6))
        page_row.addStretch(1)
        self.prev_page_btn = text_button("上一页")
        self.prev_page_btn.clicked.connect(self._on_prev_page)
        page_row.addWidget(self.prev_page_btn)
        self.page_label = QLabel("第 1/1 页")
        self.page_label.setProperty("role", "tertiary")
        page_row.addWidget(self.page_label)
        self.next_page_btn = text_button("下一页")
        self.next_page_btn.clicked.connect(self._on_next_page)
        page_row.addWidget(self.next_page_btn)
        page_row.addStretch(1)
        panel_layout.addLayout(page_row)
        content_layout.addWidget(elements_panel, 1)

        # 场景跳转边管理（折叠区）
        self.edges_box = QFrame()
        self.edges_box.setObjectName("Panel")
        edges_layout = QVBoxLayout(self.edges_box)
        edges_layout.setContentsMargins(px(10), px(8), px(10), px(8))
        edges_layout.setSpacing(px(6))
        edges_head = QHBoxLayout()
        edges_head.setSpacing(px(6))
        self.edges_toggle_btn = text_button("场景跳转边管理", "ExpandMoreOutlined")
        self.edges_toggle_btn.clicked.connect(self._toggle_edges)
        edges_head.addWidget(self.edges_toggle_btn)
        edges_head.addStretch(1)
        edges_layout.addLayout(edges_head)
        self.edges_body = QWidget()
        edges_body_layout = QVBoxLayout(self.edges_body)
        edges_body_layout.setContentsMargins(0, 0, 0, 0)
        edges_body_layout.setSpacing(px(6))
        edge_form = QHBoxLayout()
        edge_form.setSpacing(px(6))
        self.edge_source = QComboBox()
        self.edge_source.setMinimumWidth(px(180))
        edge_form.addWidget(self.edge_source)
        edge_form.addWidget(QLabel("→"))
        self.edge_target = QComboBox()
        self.edge_target.setMinimumWidth(px(180))
        edge_form.addWidget(self.edge_target)
        self.add_edge_btn = text_button("添加跳转", None, "primary")
        self.add_edge_btn.clicked.connect(self._on_add_edge)
        edge_form.addWidget(self.add_edge_btn)
        edge_form.addStretch(1)
        edges_body_layout.addLayout(edge_form)
        self.edge_table = QTableWidget(0, len(EDGE_COLUMNS))
        self.edge_table.setHorizontalHeaderLabels(list(EDGE_COLUMNS))
        self.edge_table.verticalHeader().setVisible(False)
        self.edge_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.edge_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        edge_header = self.edge_table.horizontalHeader()
        edge_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        edge_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        edge_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.edge_table.setColumnWidth(2, px(100))
        self.edge_table.verticalHeader().setDefaultSectionSize(px(30))
        self.edge_table.setMaximumHeight(px(140))
        edges_body_layout.addWidget(self.edge_table)
        edges_layout.addWidget(self.edges_body)
        content_layout.addWidget(self.edges_box, 0)

        right.addWidget(self.content, 1)
        body.addLayout(right, 1)
        root.addLayout(body, 1)

        self.hint = QLabel("")
        self.hint.setProperty("role", "tertiary")
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)

        self._set_edges_visible(False)
        self._render_scene_panel()

        if self._http is not None:
            self._http.json_ready.connect(self._on_json)
            self._http.failed.connect(self._on_failed)

    # ---------------------------------------------------------------- HTTP
    def attach_http(self, http: HttpClient | None) -> None:
        """注入 HTTP 客户端（窗口先建页面、后建客户端时用）。"""
        if http is self._http:
            return
        self._http = http
        if http is not None:
            http.json_ready.connect(self._on_json)
            http.failed.connect(self._on_failed)

    def refresh(self) -> None:
        """批量刷新：全量场景/元素 + 跳转边各拉一次。"""
        if self._http is None:
            self._apply_full(_demo_payload())
            self._apply_edges(_demo_edges())
            self.hint.setText("演示模式：以上为示例数据（未连接后端）")
            return
        self._restore_scene = self._scene_id
        self.status_label.setText("加载中…")
        set_prop(self.status_label, "tag", "warning")
        self.batch_refresh_btn.setEnabled(False)
        self._http.get(ROUTE_FULL, timeout=30.0)
        self._http.get(ROUTE_EDGES, timeout=15.0)

    # ---------------------------------------------------------------- 数据
    def _apply_full(self, data: dict) -> None:
        scenes = data.get("scenes") if isinstance(data, dict) else None
        self._scenes = list(scenes or [])
        self.batch_refresh_btn.setEnabled(True)
        total = sum(len(scene.get("elements") or []) for scene in self._scenes)
        self.status_label.setText(f"已加载 {len(self._scenes)} 个场景 / {total} 个元素")
        set_prop(self.status_label, "tag", "success")
        target = self._restore_scene or self._scene_id
        self._restore_scene = ""
        self.scene_list.blockSignals(True)
        self.scene_list.clear()
        for row, scene in enumerate(self._scenes):
            self._add_scene_item(scene, row)
        self.scene_list.blockSignals(False)
        self._filter_scenes(self.search.text())
        selected = False
        if target:
            for row, scene in enumerate(self._scenes):
                if scene.get("id") == target:
                    self.scene_list.setCurrentRow(row)
                    selected = True
                    break
        if not selected and self._scene_id:
            self._scene_id = ""
        self._render_scene_panel()
        if not self._scenes:
            self.hint.setText("暂无场景：点右上角「新增场景」创建")

    def _apply_edges(self, data) -> None:
        edges = data.get("edges") if isinstance(data, dict) else data
        self._edges = list(edges or [])
        self._render_edges()

    def _add_scene_item(self, scene: dict, row: int) -> None:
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

    def scene_by_id(self, scene_id: str) -> dict:
        return next((scene for scene in self._scenes
                     if scene.get("id") == scene_id), {})

    def selected_scene(self) -> dict:
        return self.scene_by_id(self._scene_id)

    def edition_elements(self) -> list[dict]:
        """当前场景的全部元素（按旧前端「元素列表」顺序）。"""
        return list(self.selected_scene().get("elements") or [])

    def page_elements(self) -> list[dict]:
        start = self._page * PAGE_SIZE
        return self.edition_elements()[start:start + PAGE_SIZE]

    # ---------------------------------------------------------------- 渲染
    def _render_scene_panel(self) -> None:
        has_scene = bool(self.selected_scene())
        self.empty_label.setVisible(not has_scene)
        self.content.setVisible(has_scene)
        if not has_scene:
            self.scene_title.setText("")
            self.scene_count.setText("")
            self._fill_element_table([])
            return
        scene = self.selected_scene()
        self.scene_title.setText(str(scene.get("name", "")))
        count = len(scene.get("elements") or [])
        self.scene_count.setText(f"{count} 个元素")
        self._fill_element_table(self.page_elements())
        self._render_pager()

    def _render_pager(self) -> None:
        _scene = self.selected_scene()
        total = len(self.edition_elements())
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        if self._page >= pages:
            self._page = pages - 1
        self.page_label.setText(f"第 {self._page + 1}/{pages} 页 · 共 {total} 个元素")
        self.prev_page_btn.setEnabled(self._page > 0)
        self.next_page_btn.setEnabled(self._page < pages - 1)

    def _fill_element_table(self, elements: list[dict]) -> None:
        self.element_table.setRowCount(len(elements))
        for row, element in enumerate(elements):
            type_index = int(element.get("element_type") or 0)
            match_index = int(element.get("match_type") or 0)
            texts = [
                str(element.get("name", "")),
                SHORT_ELEMENT_TYPES.get(type_index, "未知"),
                SHORT_MATCH_TYPES.get(match_index, "未知"),
                _format_number(element.get("threshold")),
                f"{_format_number(element.get('ratio_x'))}, "
                f"{_format_number(element.get('ratio_y'))}",
                "{} {} {} {}".format(
                    int(element.get("roi_x") or 0), int(element.get("roi_y") or 0),
                    int(element.get("roi_width") or 0),
                    int(element.get("roi_height") or 0)),
                "{} {}".format(int(element.get("coordinate_x") or 0),
                               int(element.get("coordinate_y") or 0)),
                "",
            ]
            for column, text in enumerate(texts):
                item = QTableWidgetItem(text)
                if column == 0:
                    item.setData(ELEMENT_ROLE, element)
                elif column == 1:
                    item.setToolTip(ELEMENT_TYPES[type_index][0]
                                    if type_index < len(ELEMENT_TYPES) else "未知")
                elif column == 2:
                    item.setToolTip(MATCH_TYPES[match_index][0]
                                    if match_index < len(MATCH_TYPES) else "未知")
                self.element_table.setItem(row, column, item)
            self._set_actions(row, element)

    def _set_actions(self, row: int, element: dict) -> None:
        box = QWidget()
        layout = QHBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(px(4))
        edit = text_button("编辑")
        edit.clicked.connect(lambda _=False, e=element: self._on_edit_element(e))
        layout.addWidget(edit)
        delete = text_button("删除")
        delete.clicked.connect(lambda _=False, e=element: self._on_delete_element(e))
        layout.addWidget(delete)
        self.element_table.setCellWidget(row, len(ELEMENT_COLUMNS) - 1, box)

    def _render_edges(self) -> None:
        # 场景下拉（源/目标）
        self.edge_source.blockSignals(True)
        self.edge_target.blockSignals(True)
        source_id = self.edge_source.currentData()
        target_id = self.edge_target.currentData()
        self.edge_source.clear()
        self.edge_target.clear()
        for scene in self._scenes:
            label = str(scene.get("name", scene.get("id", "")))
            self.edge_source.addItem(label, str(scene.get("id", "")))
            self.edge_target.addItem(label, str(scene.get("id", "")))
        for box, previous in ((self.edge_source, source_id),
                              (self.edge_target, target_id)):
            index = box.findData(previous) if previous else -1
            if index >= 0:
                box.setCurrentIndex(index)
        self.edge_source.blockSignals(False)
        self.edge_target.blockSignals(False)
        # 边表格
        self.edge_table.setRowCount(len(self._edges))
        for row, edge in enumerate(self._edges):
            source = self.scene_by_id(str(edge.get("source_scene_id", "")))
            target = self.scene_by_id(str(edge.get("target_scene_id", "")))
            values = (
                str(source.get("name", edge.get("source_scene_id", ""))),
                str(target.get("name", edge.get("target_scene_id", ""))),
            )
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                if column == 0:
                    item.setData(EDGE_ROLE, edge)
                self.edge_table.setItem(row, column, item)
            box = _action_box(lambda _=False, e=edge: self._on_delete_edge(e),
                              "删除")
            self.edge_table.setCellWidget(row, 2, box)

    # ---------------------------------------------------------------- 场景操作
    def _require_http(self) -> bool:
        if self._http is None:
            self.hint.setText("演示模式：写操作需要连接后端")
            return False
        return True

    def _on_add_scene(self) -> None:
        if not self._require_http():
            return
        name, ok = QInputDialog.getText(self, "新增场景", "场景名称：")
        name = (name or "").strip()
        if not ok or not name:
            return
        self.hint.setText(f"正在新增场景「{name}」…")
        self._http.post("/api/resource/scenes", {"name": name})

    def _on_rename_scene(self) -> None:
        if not self._require_http():
            return
        scene = self.selected_scene()
        if not scene:
            self.hint.setText("请先选择左侧场景")
            return
        name, ok = QInputDialog.getText(
            self, "重命名场景", "场景名称：", text=str(scene.get("name", "")))
        name = (name or "").strip()
        if not ok or not name or name == scene.get("name"):
            return
        self.hint.setText("正在重命名场景…")
        self._http.put(f"/api/resource/scenes/{scene.get('id')}", {"name": name})

    def _on_delete_scene(self) -> None:
        if not self._require_http():
            return
        scene = self.selected_scene()
        if not scene:
            self.hint.setText("请先选择左侧场景")
            return
        answer = QMessageBox.question(
            self, "删除场景",
            "删除场景将同时删除其全部元素与跳转边，确定？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.hint.setText("正在删除场景…")
        self._http.delete(f"/api/resource/scenes/{scene.get('id')}")

    # ---------------------------------------------------------------- 元素操作
    def _on_add_element(self) -> None:
        if not self._require_http():
            return
        scene = self.selected_scene()
        if not scene:
            self.hint.setText("请先选择左侧场景")
            return
        dialog = ElementDialog(scenes=self._scenes, scene_id=self._scene_id,
                               parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        payload = dialog.payload()
        payload["scene_id"] = dialog.scene_id()
        self.hint.setText(f"正在新增元素「{payload['name']}」…")
        self._http.post("/api/resource/elements", payload)

    def _on_edit_element(self, element: dict) -> None:
        if not self._require_http():
            return
        dialog = ElementDialog(element=element, scenes=self._scenes,
                               parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.hint.setText(f"正在保存元素「{dialog.payload()['name']}」…")
        self._http.put(f"/api/resource/elements/{element.get('id')}",
                       dialog.payload())

    def _on_delete_element(self, element: dict) -> None:
        if not self._require_http():
            return
        answer = QMessageBox.question(
            self, "删除元素",
            f"确定删除元素「{element.get('name', '')}」？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.hint.setText("正在删除元素…")
        self._http.delete(f"/api/resource/elements/{element.get('id')}")

    # ---------------------------------------------------------------- 跳转边
    def _toggle_edges(self) -> None:
        # 用 isHidden() 而不是 isVisible()：页面未显示时 isVisible 恒 False，会永远展开
        self._set_edges_visible(self.edges_body.isHidden())

    def _set_edges_visible(self, visible: bool) -> None:
        self.edges_body.setVisible(visible)
        self.edges_toggle_btn.setText(
            ("收起跳转边管理" if visible else "场景跳转边管理")
            + ("" if visible else "（展开）"))

    def _on_add_edge(self) -> None:
        if not self._require_http():
            return
        source = str(self.edge_source.currentData() or "")
        target = str(self.edge_target.currentData() or "")
        if not source or not target:
            self.hint.setText("请选择源场景与目标场景")
            return
        if source == target:
            self.hint.setText("源场景与目标场景不能相同")
            return
        if any(edge.get("source_scene_id") == source
               and edge.get("target_scene_id") == target for edge in self._edges):
            self.hint.setText("该跳转边已存在")
            return
        self.hint.setText("正在添加跳转…")
        self._http.post("/api/resource/edges",
                        {"source_scene_id": source, "target_scene_id": target})

    def _on_delete_edge(self, edge: dict) -> None:
        if not self._require_http():
            return
        answer = QMessageBox.question(
            self, "删除跳转边", "确定删除该跳转边？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.hint.setText("正在删除跳转边…")
        self._http.delete_body(ROUTE_EDGES, {
            "source_scene_id": edge.get("source_scene_id"),
            "target_scene_id": edge.get("target_scene_id"),
        })

    # ---------------------------------------------------------------- 选择/分页
    def _on_scene_changed(self, current: QListWidgetItem | None,
                          _previous=None) -> None:
        if current is None:
            return
        scene_id = str(current.data(SCENE_ID_ROLE) or "")
        if scene_id == self._scene_id:
            return
        self._scene_id = scene_id
        self._page = 0
        self._render_scene_panel()

    def _on_prev_page(self) -> None:
        if self._page > 0:
            self._page -= 1
            self._render_scene_panel_keep_selection()

    def _on_next_page(self) -> None:
        self._page += 1
        self._render_scene_panel_keep_selection()

    def _render_scene_panel_keep_selection(self) -> None:
        self._render_scene_panel()

    # ---------------------------------------------------------------- 响应
    def _on_json(self, path: str, data) -> None:
        route = path.split("?")[0]
        result = data if isinstance(data, dict) else {}
        # 读回执
        if route.endswith("/resource/full"):
            if isinstance(data, dict):
                self._apply_full(data)
            else:
                self.hint.setText("资源库返回格式不正确")
            return
        if route.endswith("/resource/edges") and "edges" in result:
            self._apply_edges(result)
            return
        # 写回执：统一刷新并提示
        if "/resource/scenes" in route:
            if result.get("ok") or "scene" in result:
                self.hint.setText("场景已保存，正在刷新…")
            else:
                self.hint.setText(f"场景操作失败：{result.get('detail') or result}")
                return
            self.refresh()
            return
        if route.endswith("/resource/edges"):
            if result.get("ok") or "edge" in result:
                self.hint.setText("跳转边已更新，正在刷新…")
            else:
                self.hint.setText(f"跳转边操作失败：{result.get('detail') or result}")
                return
            self.refresh()
            return
        if "/resource/elements" in route:
            if result.get("ok") or "element" in result:
                self.hint.setText("元素已保存，正在刷新…")
            else:
                self.hint.setText(f"元素操作失败：{result.get('detail') or result}")
                return
            self.refresh()

    def _on_failed(self, path: str, message: str) -> None:
        route = path.split("?")[0]
        if route.endswith("/resource/full") or route.endswith("/resource/edges"):
            self.status_label.setText("加载失败")
            set_prop(self.status_label, "tag", "error")
            self.batch_refresh_btn.setEnabled(True)
        self.hint.setText(f"资源库请求失败：{message}")


def _format_number(value) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return str(value)


def _action_box(slot, text: str) -> QWidget:
    box = QWidget()
    layout = QHBoxLayout(box)
    layout.setContentsMargins(0, 0, 0, 0)
    button = text_button(text)
    button.clicked.connect(slot)
    layout.addWidget(button)
    return box


#: 供测试/页面复用的常量（旧前端列名）
__all__ = ["ResourcePage", "ROUTE_FULL", "ROUTE_EDGES", "SCENE_ID_ROLE",
           "ELEMENT_ROLE", "EDGE_ROLE", "PAGE_SIZE", "ELEMENT_COLUMNS",
           "EDGE_COLUMNS", "_demo_payload", "_demo_edges"]
