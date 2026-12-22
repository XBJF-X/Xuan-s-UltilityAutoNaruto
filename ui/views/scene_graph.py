# -*- coding: utf-8 -*-
"""场景资源图（M7 S2.2b，对齐旧前端 ResourceGraph.vue）。

2026-12-08 重构（性能/视觉/交互）：
* 数据：单请求 ``GET /api/resource/graph``（场景/边/已实现跳转/是否有底图一次取回），
  不再下载 199 张底图（608MB）只为判断 hasBaseImage，也不再并行拉 full+edges+transitions；
* 布局：力导向向量化 + 按节点数调间距 + 页面级布局缓存（刷新/删除/连线不再重排整图）；
* 增删改：新建场景/删除场景/连接/断开**本地增量更新**，不做全量 reload；
* 交互：单击选中、双击进编辑器、右键菜单（复制/连接/断开/删除）、拖拽/平移/缩放；
* 视觉：抗锯齿由 SceneGraphCanvas 负责；节点/边数据与旧前端语义一致
  （未实现跳转标红、无底图黄字、出边高亮）。
"""
from __future__ import annotations

import logging
import time

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMenu, QVBoxLayout, QWidget,
)

from ui.api.client import HttpClient
from ui.dialogs import confirm as confirm_dialog
from ui.resources.theme import COLORS, px
from ui.widgets.common import compact_button, icon_button, set_prop, toolbar_button
from ui.widgets.controls import NoWheelComboBox, make_dense
from ui.widgets.force_layout import node_height, node_width, run_force_layout
from ui.widgets.scene_graph_canvas import SceneGraphCanvas
from ui.widgets.scene_graph_views import (
    CLUSTER_GROUP_PREFIX, FOCUS_GROUP_PREFIX, build_cluster_view,
    build_focus_view, find_scene_id, neighbor_stats, scene_category, shortest_path,
)
from ui.views.demo_data import demo_resource_edges, demo_resource_payload

LOG = logging.getLogger("SceneGraph")

ROUTE_GRAPH = "/api/resource/graph"
ROUTE_PENDING_APPLY = "/api/resource/scene-edges/pending/apply"
#: 旧接口常量保留（其它工具/历史脚本可能 import）；本页不再使用
ROUTE_FULL = "/api/resource/full"
ROUTE_EDGES = "/api/resource/edges"
ROUTE_TRANSITIONS = "/api/resource/transitions"

HINT_TEXT = ("焦点导航：单击邻居重定中心 · 点击分组节点展开/汇总 · 双击进编辑器 · 右键菜单 · "
             "可切换「分组总览 / 全局总览」；搜索框定位、最短路高亮")

VIEW_MODES = (("焦点导航", "focus"), ("分组总览", "clusters"), ("全局总览", "global"))


def _demo_data() -> tuple[dict, list[dict]]:
    """离线演示：3 个场景 + 2 条跳转边（复用抽离后的 demo 数据）。"""
    scenes = demo_resource_payload()["scenes"]
    nodes: dict[str, dict] = {}
    for scene in scenes:
        name = str(scene.get("name", ""))
        nodes[str(scene.get("id"))] = {
            "id": str(scene.get("id")),
            "name": name,
            "x": 0.0, "y": 0.0,
            "width": node_width(name),
            "height": node_height(),
            "hasSymbol": any(element.get("symbol")
                             for element in scene.get("elements") or []),
            "hasBaseImage": True,
            "edges": [],
        }
    edges: list[dict] = []
    for edge in demo_resource_edges():
        source = str(edge.get("source_scene_id", ""))
        target = str(edge.get("target_scene_id", ""))
        if source in nodes and target in nodes:
            item = {"id": edge.get("id", ""), "source_scene_id": source,
                    "target_scene_id": target, "kind": "nav",
                    "implemented": True}
            edges.append(item)
            nodes[source]["edges"].append(item)
            nodes[target]["edges"].append(item)
    # 演示里保留一个"无底图"节点，便于看黄字效果
    if nodes:
        list(nodes.values())[-1]["hasBaseImage"] = False
    return nodes, edges


class SceneGraphPage(QWidget):
    """场景资源图（力导向）。"""

    back = Signal()
    open_editor = Signal(str, str)          # scene_id, scene_name

    def __init__(self, http: HttpClient | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._http = http
        self._scenes: list[dict] = []
        self._edges: list[dict] = []
        self._learned_edges: list[dict] = []
        self._nodes: dict[str, dict] = {}
        self._transitions: set[str] = set()
        self._selected_id = ""
        #: 正在删除的场景 id（删除回执时定位用；选中态可能已被清空）
        self._deleting_scene = ""
        self._deleting_tag: tuple | None = None
        self._generation = 0
        self._graph_seq = 0
        self._create_seq = 0
        self._edge_seq = 0
        self._http_tagged = False
        #: 正在进行的边写操作 (action, source, target)；回执后本地增删
        self._pending_edge: tuple[str, str, str] = ("", "", "")
        self._loading = False
        #: (layout_key, {scene_id: (x, y)})；节点/边集合不变时直接复用，不重排
        self._layout_cache: tuple[tuple, dict[str, tuple[float, float]]] | None = None
        #: 节点筛选：combo 数据值 + 名称搜索（空=不过滤）
        self._filter_mode = "all"
        self._filter_text = ""
        #: 视图：focus=主场景焦点导航（默认），clusters=业务分类聚合，global=原力导向全图
        self._view_mode = "focus"
        self._focus_id = ""
        self._focus_history: list[str] = []
        #: None=默认展开策略（出向/双向展开，入向折叠）；集合=显式展开的 sector:category
        self._focus_expanded: set[str] | None = None
        self._cluster_expanded: set[str] = set()
        self._detail_scene_id = ""
        self._path_node_ids: list[str] = []
        self._path_edge_keys: set[tuple[str, str]] = set()
        self._focus_view: dict | None = None
        self._cluster_view: dict | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(10), px(16), px(8))
        root.setSpacing(px(8))

        # ---- 顶部工具栏（紧凑：按钮 28px / 标签 22px）----
        top = QHBoxLayout()
        top.setSpacing(px(8))
        self.back_btn = icon_button("ArrowBackBold", "返回卡片首页", size=px(28))
        self.back_btn.clicked.connect(self.back)
        top.addWidget(self.back_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.title = QLabel("场景资源图")
        self.title.setProperty("role", "title")
        top.addWidget(self.title, 0, Qt.AlignmentFlag.AlignVCenter)
        self.status_label = QLabel("加载中…")
        set_prop(self.status_label, "tag", "warning")
        self.status_label.setFixedHeight(px(22))
        self.status_label.setSizePolicy(self.status_label.sizePolicy().Policy.Fixed,
                                        self.status_label.sizePolicy().Policy.Fixed)
        top.addWidget(self.status_label, 0, Qt.AlignmentFlag.AlignVCenter)
        top.addStretch(1)
        # 顶部右侧筛选：按底图/标志元素/孤立节点分类 + 场景名搜索
        self.filter_box = NoWheelComboBox()
        for label, value in (
            ("全部场景", "all"),
            ("有底图", "has_base"),
            ("无底图", "no_base"),
            ("有标志元素", "has_symbol"),
            ("无标志元素", "no_symbol"),
            ("孤立节点", "isolated"),
        ):
            self.filter_box.addItem(label, value)
        self.filter_box.setFixedWidth(px(112))
        self.filter_box.setToolTip("按场景属性筛选节点")
        make_dense(self.filter_box)
        self.filter_box.currentIndexChanged.connect(self._on_filter_changed)
        top.addWidget(self.filter_box, 0, Qt.AlignmentFlag.AlignVCenter)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("筛选场景名…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setFixedWidth(px(150))
        make_dense(self.search_edit)
        self.search_edit.textChanged.connect(self._on_filter_changed)
        top.addWidget(self.search_edit, 0, Qt.AlignmentFlag.AlignVCenter)
        self.learned_btn = toolbar_button("应用学习边", "LinkOutlined")
        self.learned_btn.setEnabled(False)
        self.learned_btn.setToolTip("把本次运行识别兜底观察到的候选跳转写入资源库")
        self.learned_btn.clicked.connect(self._on_apply_learned_edges)
        top.addWidget(self.learned_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.create_btn = toolbar_button("新建场景节点", "AddOutlined", accent=True)
        self.create_btn.clicked.connect(self._on_create_scene)
        top.addWidget(self.create_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.refresh_btn = toolbar_button("刷新场景", "RefreshOutlined")
        self.refresh_btn.clicked.connect(self.refresh)
        top.addWidget(self.refresh_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(top)

        # ---- 视图切换 + 焦点导航行 ----
        nav = QHBoxLayout()
        nav.setSpacing(px(6))
        self.view_box = NoWheelComboBox()
        for label, value in VIEW_MODES:
            self.view_box.addItem(label, value)
        self.view_box.setFixedWidth(px(104))
        self.view_box.setToolTip("切换视图：焦点导航（默认）/ 分组总览 / 全局总览")
        make_dense(self.view_box)
        self.view_box.currentIndexChanged.connect(self._on_view_changed)
        nav.addWidget(self.view_box, 0, Qt.AlignmentFlag.AlignVCenter)
        self.home_btn = compact_button("回到主场景")
        self.home_btn.setToolTip("回到「主场景」焦点导航（清空面包屑路径）")
        self.home_btn.clicked.connect(self._go_home)
        nav.addWidget(self.home_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.fold_btn = compact_button("折叠分组")
        self.fold_btn.setToolTip("折叠焦点视图的全部邻居分组（点击分组节点可再次展开）")
        self.fold_btn.clicked.connect(self._fold_focus_groups)
        nav.addWidget(self.fold_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.breadcrumb_label = QLabel("主场景")
        self.breadcrumb_label.setProperty("role", "secondary")
        self.breadcrumb_label.setMinimumWidth(0)
        self.breadcrumb_label.setSizePolicy(
            self.breadcrumb_label.sizePolicy().Policy.Ignored,
            self.breadcrumb_label.sizePolicy().Policy.Preferred)
        nav.addWidget(self.breadcrumb_label, 1)
        self.locate_edit = QLineEdit()
        self.locate_edit.setPlaceholderText("定位场景名…")
        self.locate_edit.setClearButtonEnabled(True)
        self.locate_edit.setFixedWidth(px(124))
        self.locate_edit.setFixedHeight(px(26))
        make_dense(self.locate_edit)
        self.locate_edit.returnPressed.connect(self._on_locate_requested)
        nav.addWidget(self.locate_edit, 0, Qt.AlignmentFlag.AlignVCenter)
        self.locate_btn = compact_button("定位")
        self.locate_btn.setToolTip("按名称定位场景（忽略大小写；焦点视图会以它为中心）")
        self.locate_btn.clicked.connect(self._on_locate_requested)
        nav.addWidget(self.locate_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.path_btn = compact_button("最短路")
        self.path_btn.setToolTip("从当前焦点（全局视图为选中节点，否则主场景）到定位框场景的最短有向路径")
        self.path_btn.clicked.connect(self._on_path_requested)
        nav.addWidget(self.path_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.clear_path_btn = compact_button("清除高亮")
        self.clear_path_btn.setToolTip("清除最短路径橙色高亮")
        self.clear_path_btn.clicked.connect(self._on_clear_path)
        nav.addWidget(self.clear_path_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(nav)

        # ---- 画布 + 右侧连接明细面板 ----
        body = QHBoxLayout()
        body.setSpacing(px(8))
        self.canvas = SceneGraphCanvas()
        self.canvas.node_selected.connect(self._on_node_selected)
        self.canvas.node_clicked.connect(self._on_node_clicked)
        self.canvas.open_editor_requested.connect(self._on_open_editor)
        self.canvas.context_menu_requested.connect(self._on_context_menu)
        body.addWidget(self.canvas, 1)
        self.detail_panel = self._build_detail_panel()
        body.addWidget(self.detail_panel, 0)
        root.addLayout(body, 1)

        # ---- 底部提示 ----
        footer = QHBoxLayout()
        self.hint_label = QLabel(HINT_TEXT)
        self.hint_label.setProperty("role", "tertiary")
        self.hint_label.setWordWrap(True)
        footer.addWidget(self.hint_label, 1)
        root.addLayout(footer)

        self.hint = QLabel("")
        self.hint.setProperty("role", "tertiary")
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)

        if self._http is not None:
            self._wire_http_signals(self._http)
        self._sync_nav_controls()
        self._update_detail_panel()

    # ---------------------------------------------------------------- HTTP
    def attach_http(self, http: HttpClient | None) -> None:
        if http is self._http:
            return
        self._http = http
        if http is not None:
            self._wire_http_signals(http)

    def _wire_http_signals(self, http) -> None:
        """真实 HttpClient 走带票据通道；旧测试桩只有旧信号时兼容回落。"""
        self._http_tagged = hasattr(http, "json_tagged")
        if self._http_tagged:
            http.json_tagged.connect(self._on_json_tagged)
            if hasattr(http, "failed_tagged"):
                http.failed_tagged.connect(self._on_failed_tagged)
            elif hasattr(http, "failed"):
                http.failed.connect(
                    lambda path, msg: self._on_failed_tagged(path, "", msg))
        else:
            if hasattr(http, "json_ready"):
                http.json_ready.connect(self._on_json)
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

    def refresh(self) -> None:
        """刷新场景图：一个轻量请求拿到场景/边/跳转/底图标记（布局走缓存）。"""
        if self._loading:
            return
        if self._http is None:
            nodes, edges = _demo_data()
            self._nodes = nodes
            self._edges = edges
            self._learned_edges = []
            self.learned_btn.setEnabled(False)
            self._transitions = set()       # 演示：边全部视为已实现
            self._layout_cache = None
            self._reset_view_state_for_new_data()
            self._render(force_layout=True)
            self.status_label.setText(f"{len(self._nodes)} 个场景 / {len(self._edges)} 条边")
            set_prop(self.status_label, "tag", "success")
            self.hint.setText("演示模式：以上为示例数据（未连接后端）")
            return
        self._loading = True
        self.refresh_btn.setEnabled(False)
        self.hint.setText("正在加载场景数据…")
        self.status_label.setText("加载中…")
        set_prop(self.status_label, "tag", "warning")
        self._graph_seq += 1
        self._call_http("get", ROUTE_GRAPH, timeout=15.0,
                        tag=("scene.graph.refresh", self._graph_seq))

    # ---------------------------------------------------------------- 数据
    def _apply_graph(self, data: dict) -> None:
        scenes = data.get("scenes") if isinstance(data, dict) else None
        edges = data.get("edges") if isinstance(data, dict) else None
        transitions = data.get("transitions") if isinstance(data, dict) else None
        learned_edges = data.get("learned_edges") if isinstance(data, dict) else None
        if not isinstance(scenes, list):
            self._loading = False
            self.refresh_btn.setEnabled(True)
            self.status_label.setText("加载失败")
            set_prop(self.status_label, "tag", "error")
            self.hint.setText("场景数据格式不正确")
            return
        nodes: dict[str, dict] = {}
        for scene in scenes:
            scene_id = str(scene.get("id", ""))
            if not scene_id:
                continue
            name = str(scene.get("name") or scene_id)
            nodes[scene_id] = {
                "id": scene_id, "name": name,
                "x": 0.0, "y": 0.0,
                "width": node_width(name), "height": node_height(),
                "hasSymbol": bool(scene.get("hasSymbol")),
                "hasBaseImage": bool(scene.get("hasBaseImage")),
                "edges": [],
            }
        self._scenes = list(scenes)
        self._nodes = nodes
        self._edges = []
        self._transitions = {
            f"{item.get('source')}->{item.get('target')}"
            for item in transitions or [] if isinstance(item, dict)
        }
        for edge in edges or []:
            source = str(edge.get("source_scene_id", ""))
            target = str(edge.get("target_scene_id", ""))
            if source not in nodes or target not in nodes:
                continue
            pair = (f"{self._scene_name(source)}->{self._scene_name(target)}")
            kind = str(edge.get("kind") or "")
            if kind not in ("nav", "jump", "learned"):
                kind = "nav" if pair in self._transitions else "jump"
            self._edges.append({
                "id": edge.get("id", ""),
                "source_scene_id": source,
                "target_scene_id": target,
                "kind": kind,
                "implemented": kind == "nav",
            })
        # 学习边：内存候选（未入库），用蓝虚线展示；已入库的边不重复画。
        name_to_id = {str(node.get("name")): sid for sid, node in nodes.items()}
        existing_pairs = {
            (str(edge["source_scene_id"]), str(edge["target_scene_id"]))
            for edge in self._edges
        }
        for item in learned_edges or []:
            if not isinstance(item, dict):
                continue
            source_name = str(item.get("source") or "")
            target_name = str(item.get("target") or "")
            source = name_to_id.get(source_name, "")
            target = name_to_id.get(target_name, "")
            if not source or not target:
                continue
            if (source, target) in existing_pairs:
                continue
            self._edges.append({
                "id": "",
                "source_scene_id": source,
                "target_scene_id": target,
                "kind": "learned",
                "learned": True,
                "source_name": source_name,
                "target_name": target_name,
                "implemented": False,
            })
            existing_pairs.add((source, target))
        # 注意：不清 layout_cache——刷新同一份数据时 _ensure_layout 会按 key 命中复用
        self._learned_edges = list(learned_edges or [])
        self.learned_btn.setEnabled(bool(self._learned_edges))
        self._loading = False
        self.refresh_btn.setEnabled(True)
        self._reset_view_state_for_new_data()
        self._render(force_layout=False)
        self.hint.setText("场景图已加载（拖拽/缩放/右键菜单可用）")

    # ---- 布局缓存 ----
    def _layout_key(self) -> tuple:
        node_part = tuple(sorted(
            (scene_id, str(node.get("name", "")))
            for scene_id, node in self._nodes.items()))
        edge_part = tuple(sorted(
            (str(edge.get("source_scene_id", "")),
             str(edge.get("target_scene_id", "")))
            for edge in self._edges))
        return node_part, edge_part

    def _current_positions(self) -> dict[str, tuple[float, float]]:
        return {scene_id: (float(node.get("x") or 0.0),
                           float(node.get("y") or 0.0))
                for scene_id, node in self._nodes.items()}

    def _ensure_layout(self, force: bool = False) -> None:
        key = self._layout_key()
        if not force and self._layout_cache and self._layout_cache[0] == key:
            for scene_id, (x, y) in self._layout_cache[1].items():
                node = self._nodes.get(scene_id)
                if node is not None:
                    node["x"], node["y"] = x, y
            return
        started = time.perf_counter()
        run_force_layout(self._nodes, self._edges)
        elapsed = (time.perf_counter() - started) * 1000.0
        self._layout_cache = (key, self._current_positions())
        LOG.debug("force layout %d nodes/%d edges: %.0f ms",
                  len(self._nodes), len(self._edges), elapsed)

    def _rebuild_node_edges(self) -> None:
        for node in self._nodes.values():
            node["edges"] = []
        for edge in self._edges:
            source = self._nodes.get(str(edge.get("source_scene_id", "")))
            target = self._nodes.get(str(edge.get("target_scene_id", "")))
            if source is not None:
                source["edges"].append(edge)
            if target is not None:
                target["edges"].append(edge)

    def _edge_counts_text(self) -> str:
        """边分类计数：导航（绿）/跳转（灰）/学习（蓝虚线）。"""
        counts = {"nav": 0, "jump": 0, "learned": 0}
        for edge in self._edges:
            kind = str(edge.get("kind") or "")
            if kind not in counts:
                kind = "nav" if edge.get("implemented") else "jump"
            counts[kind] += 1
        return (f"导航 {counts['nav']} / 跳转 {counts['jump']} / "
                f"学习 {counts['learned']}")

    # ---------------------------------------------------------------- 右侧连接明细
    def _build_detail_panel(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("Panel")
        panel.setFixedWidth(px(276))
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(px(12), px(10), px(12), px(10))
        layout.setSpacing(px(6))
        title = QLabel("连接明细")
        title.setProperty("role", "panel_title")
        layout.addWidget(title)
        self.detail_name = QLabel("未选中节点")
        self.detail_name.setProperty("role", "section")
        self.detail_name.setWordWrap(True)
        layout.addWidget(self.detail_name)
        self.detail_stats = QLabel("点击场景节点查看直连、双向与两跳统计")
        self.detail_stats.setProperty("role", "tertiary")
        self.detail_stats.setWordWrap(True)
        self.detail_stats.setToolTip(
            "直连=直接相连的唯一场景（去+回）；双向=两边互相可达；"
            "两跳可达=沿出边恰好两步到达（不含直达邻居与自身）")
        layout.addWidget(self.detail_stats)
        self.detail_out_title = QLabel("可从这里前往（0）")
        self.detail_out_title.setProperty("role", "section")
        layout.addWidget(self.detail_out_title)
        self.detail_out_list = self._make_detail_list()
        layout.addWidget(self.detail_out_list, 1)
        self.detail_in_title = QLabel("可直接来到这里（0）")
        self.detail_in_title.setProperty("role", "section")
        layout.addWidget(self.detail_in_title)
        self.detail_in_list = self._make_detail_list()
        layout.addWidget(self.detail_in_list, 1)
        return panel

    def _make_detail_list(self) -> QListWidget:
        widget = QListWidget()
        widget.setFrameShape(QFrame.Shape.NoFrame)
        widget.setStyleSheet(self._detail_list_qss())
        widget.setMinimumHeight(px(68))
        widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        widget.setWordWrap(True)
        widget.setToolTip("点击邻居：焦点视图重定中心；全局/分组视图选中并定位")
        widget.itemClicked.connect(self._on_detail_item_clicked)
        return widget

    @staticmethod
    def _detail_list_qss() -> str:
        return (
            "QListWidget { background: transparent; border: none; outline: 0; }"
            f"QListWidget::item {{ padding: {px(2)}px {px(4)}px; }}"
            f"QListWidget::item:selected {{ background: {COLORS['primary_bg']}; "
            f"color: {COLORS['text']}; }}"
            f"QListWidget::item:hover {{ background: {COLORS['surface_alt']}; }}")

    def refresh_theme(self) -> None:
        """H-09：主题切换后重刷详情列表 QSS 并重绘自绘节点/边。"""
        style = self._detail_list_qss()
        for widget in (getattr(self, "detail_out_list", None),
                       getattr(self, "detail_in_list", None)):
            if widget is not None:
                widget.setStyleSheet(style)
        self.canvas.update()
        self.update()

    @staticmethod
    def _add_empty_detail_item(widget: QListWidget) -> None:
        item = QListWidgetItem("（无）")
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        widget.addItem(item)

    def _fill_detail_list(self, widget: QListWidget, ids: list[str],
                          mutual: set[str]) -> None:
        widget.clear()
        for scene_id in ids:
            name = self._scene_name(scene_id)
            label = f"↔ {name}" if scene_id in mutual else name
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, scene_id)
            item.setToolTip(f"点击定位场景「{name}」")
            widget.addItem(item)
        if not ids:
            self._add_empty_detail_item(widget)

    def _update_detail_panel(self, scene_id: str | None = None) -> None:
        """刷新右侧连接明细：入/出邻居列表 + 直连/双向/两跳统计。"""
        candidate = self._detail_scene_id if scene_id is None else str(scene_id or "")
        if candidate not in self._nodes:
            candidate = self._focus_id if (
                self._view_mode == "focus" and self._focus_id in self._nodes) else ""
        self._detail_scene_id = candidate
        if not candidate:
            self.detail_name.setText("未选中节点")
            self.detail_stats.setText("点击场景节点查看直连、双向与两跳统计")
            self.detail_out_title.setText("可从这里前往（0）")
            self.detail_in_title.setText("可直接来到这里（0）")
            for widget in (self.detail_out_list, self.detail_in_list):
                widget.clear()
                self._add_empty_detail_item(widget)
            return
        stats = neighbor_stats(self._nodes, self._edges, candidate)
        name = self._scene_name(candidate)
        self.detail_name.setText(name)
        self.detail_name.setToolTip(name)
        self.detail_stats.setText(
            f"直连 {stats['direct_count']} · 双向 {stats['mutual_count']} · "
            f"两跳可达 {stats['two_hop_count']}")
        self.detail_out_title.setText(f"可从这里前往（{stats['out_count']}）")
        self.detail_in_title.setText(f"可直接来到这里（{stats['in_count']}）")
        mutual = set(stats["mutual_ids"])
        self._fill_detail_list(self.detail_out_list, stats["out_ids"], mutual)
        self._fill_detail_list(self.detail_in_list, stats["in_ids"], mutual)

    def _on_detail_item_clicked(self, item: QListWidgetItem | None) -> None:
        if item is None:
            return
        scene_id = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if scene_id in self._nodes:
            self._navigate_to_scene(scene_id)

    # ---------------------------------------------------------------- 视图/导航
    def _default_focus_id(self) -> str:
        for scene_id, node in self._nodes.items():
            if str(node.get("name") or "") == "主场景":
                return scene_id
        return next(iter(self._nodes), "")

    def _filter_active(self) -> bool:
        return (self._filter_mode or "all") != "all" or bool(self._filter_text)

    def _visible_scene_ids(self) -> set[str]:
        """按分类下拉 + 名称搜索计算可见的规范场景 id。"""
        mode = self._filter_mode or "all"
        keyword = self._filter_text
        neighbors: set[str] = set()
        for edge in self._edges:
            neighbors.add(str(edge.get("source_scene_id", "")))
            neighbors.add(str(edge.get("target_scene_id", "")))
        visible: set[str] = set()
        for scene_id, node in self._nodes.items():
            name = str(node.get("name", "")).lower()
            if keyword and keyword not in name:
                continue
            if mode == "has_base" and not node.get("hasBaseImage"):
                continue
            if mode == "no_base" and node.get("hasBaseImage"):
                continue
            if mode == "has_symbol" and not node.get("hasSymbol"):
                continue
            if mode == "no_symbol" and node.get("hasSymbol"):
                continue
            if mode == "isolated" and scene_id in neighbors:
                continue
            visible.add(scene_id)
        return visible

    def _reset_filters(self) -> None:
        """定位/路径目标被筛选隐藏时恢复“全部场景”（不触发额外重绘）。"""
        self._filter_mode = "all"
        self._filter_text = ""
        index = self.filter_box.findData("all")
        self.filter_box.blockSignals(True)
        if index >= 0:
            self.filter_box.setCurrentIndex(index)
        self.filter_box.blockSignals(False)
        self.search_edit.blockSignals(True)
        self.search_edit.clear()
        self.search_edit.blockSignals(False)

    def _ensure_focus_state(self) -> None:
        if not self._nodes:
            self._focus_id = ""
            self._focus_history = []
            return
        if self._focus_id not in self._nodes:
            self._focus_id = self._default_focus_id()
            self._focus_history = [self._focus_id] if self._focus_id else []
            self._focus_expanded = None
        self._focus_history = [sid for sid in self._focus_history
                               if sid in self._nodes]
        if not self._focus_history or self._focus_history[-1] != self._focus_id:
            if self._focus_id in self._focus_history:
                latest = len(self._focus_history) - 1 - self._focus_history[::-1].index(self._focus_id)
                self._focus_history = self._focus_history[:latest + 1]
            else:
                self._focus_history.append(self._focus_id)

    def _clear_path(self) -> None:
        self._path_node_ids = []
        self._path_edge_keys = set()
        if hasattr(self, "canvas"):
            self.canvas.set_path_highlight((), ())

    def _apply_path_highlight(self) -> None:
        if not self._path_node_ids:
            self.canvas.set_path_highlight((), ())
            return
        present = set(self.canvas.nodes().keys())
        nodes = [sid for sid in self._path_node_ids if sid in present]
        edges = {(src, dst) for src, dst in self._path_edge_keys
                 if src in present and dst in present}
        self.canvas.set_path_highlight(nodes, edges)

    def _reset_view_state_for_new_data(self) -> None:
        self._focus_id = ""
        self._focus_history = []
        self._focus_expanded = None
        self._cluster_expanded = set()
        self._detail_scene_id = ""
        self._selected_id = ""
        self._clear_path()

    def _render_current_view(self, force_layout: bool = False) -> None:
        """按当前视图模式生成画布数据（焦点/分组/全局），并应用筛选与路径高亮。"""
        self._rebuild_node_edges()
        self._ensure_focus_state()
        allowed = self._visible_scene_ids() if self._filter_active() else None
        if not self._nodes:
            self._focus_view = None
            self._cluster_view = None
            self.canvas.set_data({}, [])
            return
        if self._view_mode == "focus":
            view = build_focus_view(self._nodes, self._edges, self._focus_id,
                                    expanded=self._focus_expanded, allowed=allowed)
            self._focus_view = view
            self._cluster_view = None
            self.canvas.set_data(view["nodes"], view["edges"],
                                 center_id=self._focus_id,
                                 annotations=view["annotations"],
                                 fit_zoom_factor=1.0, fit_anchor="content")
        elif self._view_mode == "clusters":
            view = build_cluster_view(self._nodes, self._edges,
                                      expanded=self._cluster_expanded, allowed=allowed)
            self._cluster_view = view
            self._focus_view = None
            self.canvas.set_data(view["nodes"], view["edges"], boxes=view["boxes"],
                                 fit_zoom_factor=1.0, fit_anchor="content")
        else:
            self._focus_view = None
            self._cluster_view = None
            self._ensure_layout(force=force_layout)
            self.canvas.set_data(self._nodes, self._edges)
            self.canvas.set_filter(allowed)
        self._apply_path_highlight()

    def _render(self, force_layout: bool = False) -> None:
        """重建节点边索引 → 当前视图（布局/缓存）→ 画布、明细与导航状态。"""
        self._render_current_view(force_layout=force_layout)
        self.status_label.setText(
            f"{len(self._nodes)} 个场景 / {len(self._edges)} 条边"
            f"（{self._edge_counts_text()}）")
        set_prop(self.status_label, "tag", "success")
        if self._filter_active():
            self.hint.setText(
                f"筛选：显示 {len(self._visible_scene_ids())}/{len(self._nodes)} 个场景")
        elif self.hint.text().startswith("筛选："):
            self.hint.setText(f"{len(self._nodes)} 个场景 / {len(self._edges)} 条边")
        self._update_detail_panel()
        self._sync_nav_controls()

    def _sync_nav_controls(self) -> None:
        if not hasattr(self, "view_box"):
            return
        index = self.view_box.findData(self._view_mode)
        if index >= 0 and index != self.view_box.currentIndex():
            self.view_box.blockSignals(True)
            self.view_box.setCurrentIndex(index)
            self.view_box.blockSignals(False)
        focus_mode = self._view_mode == "focus"
        has_nodes = bool(self._nodes)
        for widget in (self.locate_edit, self.locate_btn, self.path_btn):
            widget.setEnabled(has_nodes)
        self.clear_path_btn.setEnabled(has_nodes and bool(self._path_node_ids))
        self.home_btn.setEnabled(has_nodes)
        self.fold_btn.setVisible(focus_mode)
        self.fold_btn.setEnabled(focus_mode and has_nodes)
        self.breadcrumb_label.setVisible(True)
        if focus_mode and has_nodes:
            names = [self._scene_name(sid) for sid in self._focus_history
                     if sid in self._nodes]
            full = " › ".join(names)
            available = max(40, self.breadcrumb_label.width())
            shown = self.breadcrumb_label.fontMetrics().elidedText(
                full, Qt.TextElideMode.ElideMiddle, available)
            self.breadcrumb_label.setText(shown)
            self.breadcrumb_label.setToolTip(f"当前焦点路径：{full}")
        elif self._view_mode == "clusters" and has_nodes:
            count = len((self._cluster_view or {}).get("categories") or [])
            text = f"分组总览 · {count} 个业务组 / {len(self._nodes)} 个场景"
            self.breadcrumb_label.setText(text)
            self.breadcrumb_label.setToolTip(text)
        elif has_nodes:
            text = f"全局总览 · {len(self._nodes)} 个场景 / {len(self._edges)} 条边"
            self.breadcrumb_label.setText(text)
            self.breadcrumb_label.setToolTip(text)
        else:
            self.breadcrumb_label.setText("")
            self.breadcrumb_label.setToolTip("")

    def _switch_view(self, mode: str) -> None:
        if mode not in {value for _label, value in VIEW_MODES}:
            return
        self._view_mode = mode
        self._selected_id = ""
        self._clear_path()
        if mode == "focus":
            self._ensure_focus_state()
            self._detail_scene_id = self._focus_id
        else:
            self._detail_scene_id = ""
        self._render(force_layout=False)
        if mode == "focus":
            name = self._scene_name(self._focus_id) if self._focus_id else "（无场景）"
            self.hint.setText(
                f"焦点导航：{name}（点击邻居重定中心；点击分组节点展开；"
                "可用“折叠分组”收回）")
        elif mode == "clusters":
            self.hint.setText(
                "分组总览：点击业务组节点展开成员；展开后点头部节点可收起；"
                "边标签为组间连接数")
        else:
            self.hint.setText(
                "全局总览：力导向全图；单击节点查看连接明细，双击进编辑器，"
                "可拖拽/缩放/平移")

    def _on_view_changed(self, *_args) -> None:
        self._switch_view(str(self.view_box.currentData() or "focus"))

    def _set_focus_scene(self, scene_id: str) -> None:
        if scene_id not in self._nodes:
            return
        self._view_mode = "focus"
        if scene_id != self._focus_id:
            if scene_id in self._focus_history:
                latest = len(self._focus_history) - 1 - self._focus_history[::-1].index(scene_id)
                self._focus_history = self._focus_history[:latest + 1]
            else:
                self._focus_history.append(scene_id)
                self._focus_history = self._focus_history[-16:]
            self._focus_id = scene_id
            self._focus_expanded = None
        self._clear_path()
        self._selected_id = ""
        self._detail_scene_id = scene_id
        self._render(force_layout=False)
        self.hint.setText(
            f"焦点已切到「{self._scene_name(scene_id)}」"
            "（点击邻居继续导航；可点“回到主场景”）")

    def _go_home(self) -> None:
        focus_id = self._default_focus_id()
        if not focus_id:
            return
        self._view_mode = "focus"
        self._focus_id = focus_id
        self._focus_history = [focus_id]
        self._focus_expanded = None
        self._clear_path()
        self._selected_id = ""
        self._detail_scene_id = focus_id
        self._render(force_layout=False)
        self.hint.setText(f"已回到主场景「{self._scene_name(focus_id)}」焦点导航")

    def _fold_focus_groups(self) -> None:
        if self._view_mode != "focus":
            return
        self._focus_expanded = set()
        self._clear_path()
        self._selected_id = ""
        self._detail_scene_id = self._focus_id
        self._render_current_view(force_layout=False)
        self._update_detail_panel(self._focus_id)
        self._sync_nav_controls()
        self.hint.setText("已折叠焦点视图全部分组（点击分组节点可再次展开）")

    def _toggle_focus_group(self, group_id: str) -> None:
        view = self._focus_view or {}
        node = (view.get("nodes") or {}).get(group_id) or {}
        key = str(node.get("group_key") or "")
        if not key:
            return
        actual = set(view.get("expanded") or self._focus_expanded or set())
        if key in actual:
            actual.discard(key)
        else:
            actual.add(key)
        self._focus_expanded = actual
        self._clear_path()
        self._selected_id = ""
        self._detail_scene_id = self._focus_id
        self._render_current_view(force_layout=False)
        self._update_detail_panel(self._focus_id)
        self._sync_nav_controls()
        verb = "展开" if key in actual else "折叠"
        self.hint.setText(
            f"已{verb}分组「{node.get('category', '')}」"
            f"（{node.get('count', 0)} 个场景）")

    def _toggle_cluster_group(self, group_id: str) -> None:
        view = self._cluster_view or {}
        node = (view.get("nodes") or {}).get(group_id) or {}
        category = str(node.get("category") or "")
        if not category:
            return
        if category in self._cluster_expanded:
            self._cluster_expanded.discard(category)
            verb = "收起"
        else:
            # 一次只展开一个业务组，避免多个成员网格同时撑开/连线穿框
            self._cluster_expanded = {category}
            verb = "展开"
        self._clear_path()
        self._selected_id = ""
        self._detail_scene_id = ""
        self._render_current_view(force_layout=False)
        self._update_detail_panel()
        self._sync_nav_controls()
        self.hint.setText(
            f"已{verb}业务分组「{category}」（{node.get('count', 0)} 个场景）")

    def _navigate_to_scene(self, scene_id: str) -> None:
        """定位场景：焦点视图重定中心；全局选中居中；分组视图展开并选中。"""
        if scene_id not in self._nodes:
            return
        name = self._scene_name(scene_id)
        if self._view_mode == "focus":
            if scene_id == self._focus_id:
                self._detail_scene_id = scene_id
                self._update_detail_panel(scene_id)
                self.hint.setText(f"当前焦点：{name}")
                return
            self._set_focus_scene(scene_id)
            return
        if self._path_node_ids:
            self._clear_path()
        filters_reset = False
        if self._filter_active() and scene_id not in self._visible_scene_ids():
            self._reset_filters()
            filters_reset = True
        if self._view_mode == "clusters":
            category = scene_category(name)
            if category not in self._cluster_expanded or filters_reset:
                self._cluster_expanded = {category}
                self._clear_path()
                self._selected_id = ""
                self._detail_scene_id = ""
                self._render_current_view(force_layout=False)
            if scene_id in self.canvas.nodes():
                self.canvas.set_selected(scene_id)
                self.canvas.center_on_node(scene_id)
                self._selected_id = scene_id
                self._detail_scene_id = scene_id
                self._update_detail_panel(scene_id)
                self._sync_nav_controls()
                self.hint.setText(f"已定位场景「{name}」（已展开业务组并选中）")
            return
        if scene_id not in self.canvas.nodes():
            self._reset_filters()
            self._render_current_view(force_layout=False)
        if scene_id in self.canvas.nodes():
            self.canvas.set_selected(scene_id)
            self.canvas.center_on_node(scene_id)
            self._selected_id = scene_id
            self._detail_scene_id = scene_id
            self._update_detail_panel(scene_id)
            self._sync_nav_controls()
            self.hint.setText(f"已定位场景「{name}」")

    def _on_locate_requested(self) -> None:
        if not self._nodes:
            return
        query = self.locate_edit.text().strip()
        if not query:
            self.hint.setText("请在定位框输入场景名")
            return
        scene_id = find_scene_id(self._nodes, query)
        if not scene_id:
            self.hint.setText(f"未找到名称匹配「{query}」的场景")
            return
        self._navigate_to_scene(scene_id)

    def _on_path_requested(self) -> None:
        if not self._nodes:
            return
        query = self.locate_edit.text().strip()
        if not query:
            self.hint.setText("先在定位框输入目标场景名，再点“最短路”")
            return
        target = find_scene_id(self._nodes, query)
        if not target:
            self.hint.setText(f"未找到路径目标「{query}」")
            return
        if self._view_mode == "focus" and self._focus_id in self._nodes:
            source = self._focus_id
        elif self._selected_id in self._nodes:
            source = self._selected_id
        else:
            source = self._default_focus_id()
        path = shortest_path(self._nodes, self._edges, source, target)
        if path is None:
            self._clear_path()
            self._sync_nav_controls()
            self.hint.setText(
                f"未找到有向路径：{self._scene_name(source)} → {self._scene_name(target)}")
            return
        if self._filter_active() and any(
                sid not in self._visible_scene_ids() for sid in path):
            self._reset_filters()
        self._path_node_ids = list(path)
        self._path_edge_keys = {(path[i], path[i + 1]) for i in range(len(path) - 1)}
        stay_focus = (
            self._view_mode == "focus" and source == self._focus_id and len(path) <= 2)
        if not stay_focus and self._view_mode != "global":
            self._view_mode = "global"
            self._selected_id = ""
            self._detail_scene_id = target
        self._selected_id = ""
        self._render_current_view(force_layout=False)
        if stay_focus and len(path) == 2:
            # 目标所在分组被手动折叠时焦点视图里没有该节点/边 → 退回全局总览高亮
            if (target not in self.canvas.nodes()
                    or (path[0], path[1]) not in self.canvas._path_edges):
                stay_focus = False
                self._view_mode = "global"
                self._selected_id = ""
                self._detail_scene_id = target
                self._render_current_view(force_layout=False)
        if not stay_focus and len(path) > 1:
            # 完整适配路径包围盒（必要时缩小到 0.55，名称仍绘制）；不只居中中段节点
            self.canvas.fit_nodes(path, padding=60.0, min_scale=0.55,
                                  max_scale=min(self.canvas.view_scale, 1.2))
        self._update_detail_panel(target)
        self._sync_nav_controls()
        hops = len(path) - 1
        if hops == 0:
            self.hint.setText(
                f"已在目标场景「{self._scene_name(source)}」（橙色高亮当前节点）")
        else:
            route = " → ".join(self._scene_name(sid) for sid in path)
            self.hint.setText(
                f"最短路径（{hops} 跳）：{route}；橙色高亮，可点“清除高亮”取消")

    def _on_clear_path(self) -> None:
        if not self._path_node_ids and not self._path_edge_keys:
            self.hint.setText("当前没有最短路径高亮")
            return
        self._clear_path()
        self._sync_nav_controls()
        self.hint.setText("已清除最短路径高亮")

    # ---------------------------------------------------------------- 筛选
    def _on_filter_changed(self, *_args) -> None:
        self._filter_mode = str(self.filter_box.currentData() or "all")
        self._filter_text = self.search_edit.text().strip().lower()
        self._apply_filter()

    def _apply_filter(self) -> None:
        """按分类 + 名称搜索计算可见节点；全局图走画布过滤，焦点/分组视图重建视图。"""
        if self._view_mode == "global":
            visible = self._visible_scene_ids()
            self.canvas.set_filter(visible if self._filter_active() else None)
        else:
            self._render_current_view(force_layout=False)
            self._update_detail_panel()
            self._sync_nav_controls()
        if self._filter_active():
            self.hint.setText(
                f"筛选：显示 {len(self._visible_scene_ids())}/{len(self._nodes)} 个场景")
        elif self.hint.text().startswith("筛选："):
            self.hint.setText(f"{len(self._nodes)} 个场景 / {len(self._edges)} 条边")

    # ---------------------------------------------------------------- 交互
    def _on_node_selected(self, scene_id: str) -> None:
        self._selected_id = scene_id
        if not scene_id:
            self._detail_scene_id = (self._focus_id
                                     if self._view_mode == "focus" else "")
            self._update_detail_panel()
            return
        if scene_id in self._nodes:
            self._detail_scene_id = scene_id
            self._update_detail_panel(scene_id)
            node = self._nodes.get(scene_id) or {}
            self.hint.setText(f"已选中场景「{node.get('name', scene_id)}」"
                              "（单击空白取消 · 双击进编辑器）")
        elif scene_id:
            # 分组超节点/头部节点：点击回执在 node_clicked 中展开/收起，不显示场景明细
            self._detail_scene_id = ""
            self._update_detail_panel("")

    def _on_node_clicked(self, scene_id: str) -> None:
        if self._view_mode == "focus":
            if scene_id.startswith(FOCUS_GROUP_PREFIX):
                self._toggle_focus_group(scene_id)
                return
            if scene_id in self._nodes and scene_id != self._focus_id:
                self._set_focus_scene(scene_id)
            return
        if self._view_mode == "clusters" and scene_id.startswith(CLUSTER_GROUP_PREFIX):
            self._toggle_cluster_group(scene_id)

    def _on_open_editor(self, scene_id: str) -> None:
        if scene_id not in self._nodes:
            return
        node = self._nodes.get(scene_id) or {}
        self.open_editor.emit(scene_id, str(node.get("name", "")))

    def _scene_name(self, scene_id: str) -> str:
        return str((self._nodes.get(scene_id) or {}).get("name", scene_id))

    # ---- 右键菜单 ----
    def _on_context_menu(self, scene_id: str, global_pos: QPoint) -> None:
        if scene_id not in self._nodes:
            return
        menu = self.build_context_menu(scene_id)
        menu.exec(global_pos)

    def build_context_menu(self, scene_id: str) -> QMenu:
        """构造节点右键菜单（旧前端 ctxMenuOptions 语义）。"""
        if scene_id not in self._nodes:
            return QMenu(self)
        node = self._nodes.get(scene_id) or {}
        name = str(node.get("name", scene_id))
        menu = QMenu(self)
        copy_action = menu.addAction(f"复制场景名称「{name}」")
        copy_action.triggered.connect(lambda: self._on_copy_name(scene_id))
        # 已连接的出边目标
        connected = {str(edge.get("target_scene_id"))
                     for edge in node.get("edges") or []
                     if str(edge.get("source_scene_id")) == scene_id}
        unconnected = [other_id for other_id in self._nodes
                       if other_id != scene_id and other_id not in connected]
        connect_menu = menu.addMenu("连接到场景")
        if unconnected:
            for target_id in unconnected:
                action = connect_menu.addAction(self._scene_name(target_id))
                action.triggered.connect(
                    lambda _checked=False, target=target_id:
                    self._on_connect(scene_id, target))
        else:
            connect_menu.addAction("（无未连接场景）").setEnabled(False)
        disconnect_menu = menu.addMenu("断开连接")
        if connected:
            for target_id in connected:
                action = disconnect_menu.addAction(self._scene_name(target_id))
                action.triggered.connect(
                    lambda _checked=False, target=target_id:
                    self._on_disconnect(scene_id, target))
        else:
            disconnect_menu.addAction("（无已连接场景）").setEnabled(False)
        menu.addSeparator()
        delete_action = menu.addAction("删除场景")
        delete_action.triggered.connect(lambda: self._on_delete_scene(scene_id))
        return menu

    def _on_copy_name(self, scene_id: str) -> None:
        if scene_id not in self._nodes:
            return
        name = self._scene_name(scene_id)
        QGuiApplication.clipboard().setText(name)
        self.hint.setText(f"已复制场景名称「{name}」")

    def _on_connect(self, source_id: str, target_id: str) -> None:
        if not self._require_http():
            return
        if source_id == target_id:
            self.hint.setText("源场景与目标场景不能相同")
            return
        self.hint.setText("正在创建连接…")
        self._pending_edge = ("connect", source_id, target_id)
        self._edge_seq += 1
        self._call_http("post", ROUTE_EDGES,
                        {"source_scene_id": source_id,
                         "target_scene_id": target_id},
                        tag=("scene.edge", "connect", source_id, target_id,
                             self._edge_seq))

    def _on_disconnect(self, source_id: str, target_id: str) -> None:
        if not self._require_http():
            return
        self.hint.setText("正在断开连接…")
        self._pending_edge = ("disconnect", source_id, target_id)
        self._edge_seq += 1
        self._call_http("delete_body", ROUTE_EDGES, {
            "source_scene_id": source_id,
            "target_scene_id": target_id,
        }, tag=("scene.edge", "disconnect", source_id, target_id,
                self._edge_seq))

    def _on_apply_learned_edges(self) -> None:
        """把当前内存学习边写入资源库（人工确认，不自动写）。"""
        if not self._require_http():
            return
        if not self._learned_edges:
            self.hint.setText("当前没有学习边")
            return
        if not confirm_dialog.confirm(
                self, "应用学习边",
                f"将 {len(self._learned_edges)} 条学习边写入资源库？\n"
                "学习边来自识别兜底，可能包含误判，请确认后再写入。",
                confirm_text="写入", destructive=True):
            return
        edges = [{"source": item.get("source"), "target": item.get("target")}
                 for item in self._learned_edges if isinstance(item, dict)]
        self.hint.setText(f"正在写入 {len(edges)} 条学习边…")
        self._edge_seq += 1
        self._call_http("post", ROUTE_PENDING_APPLY, {"edges": edges},
                        tag=("scene.edges.apply", self._edge_seq))

    def _on_delete_scene(self, scene_id: str) -> None:
        if not self._require_http():
            return
        name = self._scene_name(scene_id)
        if not confirm_dialog.confirm(
                self, "删除场景",
                f"确定删除场景「{name}」及其所有元素、连接边吗？\n此操作不可恢复！",
                confirm_text="删除", destructive=True):
            return
        self.hint.setText(f"正在删除场景「{name}」…")
        self._generation += 1
        self._deleting_scene = scene_id
        self._deleting_tag = ("scene.delete", scene_id, self._generation)
        self._call_http("delete", f"/api/resource/scenes/{scene_id}",
                        tag=self._deleting_tag)

    # ---- 新建场景 ----
    def _on_create_scene(self) -> None:
        if not self._require_http():
            return
        name, ok = confirm_dialog.ask_text(self, "新建场景", "场景名称：")
        name = (name or "").strip()
        if not ok or not name:
            return
        self.hint.setText(f"正在新建场景「{name}」…")
        self._create_seq += 1
        self._call_http("post", "/api/resource/scenes", {"name": name},
                        tag=("scene.create", self._create_seq))

    # ---------------------------------------------------------------- 响应
    def _remove_deleted_scene(self, scene_id: str) -> None:
        if scene_id and scene_id in self._nodes:
            del self._nodes[scene_id]
            self._edges = [
                edge for edge in self._edges
                if str(edge.get("source_scene_id")) != scene_id
                and str(edge.get("target_scene_id")) != scene_id]
            if self._selected_id == scene_id:
                self._selected_id = ""
            self._focus_history = [sid for sid in self._focus_history
                                   if sid != scene_id]
            if self._focus_id == scene_id:
                self._focus_id = ""
                self._focus_expanded = None
            if self._detail_scene_id == scene_id:
                self._detail_scene_id = ""
            self._clear_path()
            self._rebuild_node_edges()
            self._layout_cache = (self._layout_key(), self._current_positions())
            self._render(force_layout=False)

    def _on_json_tagged(self, path: str, tag, data) -> None:
        """M-29：按请求 tag 校验回执，无关成功/失败绝不触碰进行中的删除。"""
        kind = tag[0] if isinstance(tag, tuple) and tag else ""
        result = data if isinstance(data, dict) else {}
        if kind == "scene.delete":
            if self._deleting_tag != tag or self._deleting_scene != tag[1]:
                return                       # 过期/非当前删除回执
            scene_id = str(tag[1])
            if result.get("ok"):
                self._deleting_scene = ""
                self._deleting_tag = None
                self._remove_deleted_scene(scene_id)
                self.hint.setText("场景已删除")
            else:
                self._deleting_scene = ""
                self._deleting_tag = None
                self.hint.setText(
                    f"删除场景失败：{result.get('detail') or result.get('message') or '未知原因'}")
            return
        if kind == "scene.graph.refresh":
            if len(tag) > 1 and tag[1] != self._graph_seq:
                return
            self._loading = False
            self.refresh_btn.setEnabled(True)
            self._on_json(path, result)
            return
        if kind == "scene.edge":
            expected = (tag[1], tag[2], tag[3]) if len(tag) >= 4 else None
            if len(tag) > 4 and tag[4] != self._edge_seq:
                return
            if expected is not None and self._pending_edge != expected:
                return
            self._on_json(path, result)
            return
        if kind in ("scene.create", "scene.edges.apply"):
            self._on_json(path, result)
            return

    def _on_failed_tagged(self, path: str, tag, message: str) -> None:
        kind = tag[0] if isinstance(tag, tuple) and tag else ""
        if kind == "scene.delete":
            if self._deleting_tag != tag:
                return                       # 旧删除失败不得干扰当前
            self._deleting_scene = ""
            self._deleting_tag = None
            self.hint.setText(f"删除场景失败：{message}")
            return
        if kind == "scene.graph.refresh":
            if len(tag) > 1 and tag[1] != self._graph_seq:
                return
            self._loading = False
            self.refresh_btn.setEnabled(True)
            self.status_label.setText("加载失败")
            set_prop(self.status_label, "tag", "error")
            self.hint.setText(f"场景资源图请求失败：{message}")
            return
        if kind == "scene.edge":
            if len(tag) > 4 and tag[4] != self._edge_seq:
                return
            self._pending_edge = ("", "", "")
            self.hint.setText(f"跳转边操作失败：{message}")
            return
        self.hint.setText(f"场景资源图请求失败：{message}")

    def _require_http(self) -> bool:
        if self._http is None:
            self.hint.setText("演示模式：写操作需要连接后端")
            return False
        return True

    def _on_json(self, path: str, data) -> None:
        route = path.split("?")[0]
        result = data if isinstance(data, dict) else {}
        if route.endswith("/resource/graph"):
            self._apply_graph(result)
            return
        # 学习边应用回执：成功后刷新图（边从蓝虚线变灰/绿）
        if route.endswith("/scene-edges/pending/apply"):
            if result.get("ok"):
                applied = int(result.get("applied") or 0)
                failed = int(result.get("failed") or 0)
                remaining = int(result.get("remaining") or 0)
                self.hint.setText(
                    f"学习边已应用 {applied} 条"
                    + (f"，失败 {failed} 条" if failed else "")
                    + (f"，剩余 {remaining} 条" if remaining else ""))
                self.refresh()
            else:
                self.hint.setText(f"应用学习边失败：{result.get('detail') or '未知原因'}")
            return
        # 新建场景回执：本地插入节点 + 重排（不再全量刷新）
        if "/resource/scenes" in route and "scene" in result:
            scene = result.get("scene") or {}
            scene_id = str(scene.get("id") or "")
            name = str(scene.get("name") or "")
            if scene_id and scene_id not in self._nodes:
                self._nodes[scene_id] = {
                    "id": scene_id, "name": name,
                    "x": 0.0, "y": 0.0,
                    "width": node_width(name), "height": node_height(),
                    "hasSymbol": False, "hasBaseImage": False, "edges": [],
                }
                self._layout_cache = None
                self._render(force_layout=True)
            self.hint.setText(f"场景「{name}」已创建")
            return
        # 删除场景回执：本地移除节点与关联边（不再全量刷新）。
        # 必须由 _deleting_scene 明确标记；旧实现用 _selected_id 兜底，会把
        # PUT 改名 / POST 换底图的 {"ok": True} 回执误当删除，导致节点消失。
        if (self._deleting_scene
                and route == f"/api/resource/scenes/{self._deleting_scene}"
                and result.get("ok")):
            scene_id = self._deleting_scene
            self._deleting_scene = ""
            self._deleting_tag = None
            self._remove_deleted_scene(scene_id)
            self.hint.setText("场景已删除")
            return
        # 跳转边写回执：本地增删（不再全量刷新/重排）
        if route.endswith("/resource/edges"):
            if result.get("ok") and self._pending_edge[0]:
                action, source, target = self._pending_edge
                self._pending_edge = ("", "", "")
                if action == "connect":
                    is_nav = (f"{self._scene_name(source)}"
                              f"->{self._scene_name(target)}"
                              in self._transitions)
                    self._edges.append({
                        "id": f"local-{source}-{target}",
                        "source_scene_id": source,
                        "target_scene_id": target,
                        "kind": "nav" if is_nav else "jump",
                        "implemented": is_nav,
                    })
                    self.hint.setText("连接已创建")
                else:
                    self._edges = [
                        edge for edge in self._edges
                        if not (str(edge.get("source_scene_id")) == source
                                and str(edge.get("target_scene_id")) == target)]
                    self.hint.setText("已断开连接")
                self._clear_path()
                self._rebuild_node_edges()
                self._layout_cache = (self._layout_key(), self._current_positions())
                self._render(force_layout=False)
                self.hint.setText("连接已创建" if action == "connect" else "已断开连接")
            else:
                self._pending_edge = ("", "", "")
                self.hint.setText(f"跳转边操作失败：{result.get('detail') or result}")
            return

    def _on_failed(self, path: str, message: str) -> None:
        route = path.split("?")[0]
        # M-29：只有当前删除请求自身的失败才清掉删除标记；无关失败不得影响在途删除。
        if (self._deleting_scene
                and route == f"/api/resource/scenes/{self._deleting_scene}"):
            self._deleting_scene = ""
            self._deleting_tag = None
            self.hint.setText(f"删除场景失败：{message}")
            return
        if route.endswith("/resource/graph"):
            self._loading = False
            self.refresh_btn.setEnabled(True)
            self.status_label.setText("加载失败")
            set_prop(self.status_label, "tag", "error")
            self.hint.setText(f"场景资源图请求失败：{message}")
            return
        if route.endswith("/resource/edges"):
            self._pending_edge = ("", "", "")
            self.hint.setText(f"跳转边操作失败：{message}")
            return
        self.hint.setText(f"场景资源图请求失败：{message}")


__all__ = ["SceneGraphPage", "HINT_TEXT", "ROUTE_GRAPH", "ROUTE_FULL",
           "ROUTE_EDGES", "ROUTE_TRANSITIONS", "_demo_data"]
