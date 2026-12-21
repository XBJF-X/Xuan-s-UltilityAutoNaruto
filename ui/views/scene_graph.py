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
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox,
    QVBoxLayout, QWidget,
)

from ui.api.client import HttpClient
from ui.resources.theme import px
from ui.widgets.common import icon_button, set_prop, toolbar_button
from ui.widgets.controls import NoWheelComboBox, make_dense
from ui.widgets.force_layout import node_height, node_width, run_force_layout
from ui.widgets.scene_graph_canvas import SceneGraphCanvas
from ui.views.demo_data import demo_resource_edges, demo_resource_payload

LOG = logging.getLogger("SceneGraph")

ROUTE_GRAPH = "/api/resource/graph"
ROUTE_PENDING_APPLY = "/api/resource/scene-edges/pending/apply"
#: 旧接口常量保留（其它工具/历史脚本可能 import）；本页不再使用
ROUTE_FULL = "/api/resource/full"
ROUTE_EDGES = "/api/resource/edges"
ROUTE_TRANSITIONS = "/api/resource/transitions"

HINT_TEXT = ("单击选中 · 双击进入编辑器 · 右键节点菜单 · 拖拽移动/平移查看全图 · 滚轮缩放"
             "（节点名称始终显示；首屏以主场景为中心；悬停/选中仅变色高亮连线）")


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
        #: 正在进行的边写操作 (action, source, target)；回执后本地增删
        self._pending_edge: tuple[str, str, str] = ("", "", "")
        self._loading = False
        #: (layout_key, {scene_id: (x, y)})；节点/边集合不变时直接复用，不重排
        self._layout_cache: tuple[tuple, dict[str, tuple[float, float]]] | None = None
        #: 节点筛选：combo 数据值 + 名称搜索（空=不过滤）
        self._filter_mode = "all"
        self._filter_text = ""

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

        # ---- 画布 ----
        self.canvas = SceneGraphCanvas()
        self.canvas.node_selected.connect(self._on_node_selected)
        self.canvas.open_editor_requested.connect(self._on_open_editor)
        self.canvas.context_menu_requested.connect(self._on_context_menu)
        root.addWidget(self.canvas, 1)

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
            self._http.json_ready.connect(self._on_json)
            self._http.failed.connect(self._on_failed)

    # ---------------------------------------------------------------- HTTP
    def attach_http(self, http: HttpClient | None) -> None:
        if http is self._http:
            return
        self._http = http
        if http is not None:
            http.json_ready.connect(self._on_json)
            http.failed.connect(self._on_failed)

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
        self._http.get(ROUTE_GRAPH, timeout=15.0)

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

    def _render(self, force_layout: bool = False) -> None:
        """重建节点边索引 → 布局（或缓存）→ 交给画布。"""
        self._rebuild_node_edges()
        self._ensure_layout(force=force_layout)
        self.canvas.set_data(self._nodes, self._edges)
        self.status_label.setText(
            f"{len(self._nodes)} 个场景 / {len(self._edges)} 条边"
            f"（{self._edge_counts_text()}）")
        set_prop(self.status_label, "tag", "success")
        self._apply_filter()

    # ---------------------------------------------------------------- 筛选
    def _on_filter_changed(self, *_args) -> None:
        self._filter_mode = str(self.filter_box.currentData() or "all")
        self._filter_text = self.search_edit.text().strip().lower()
        self._apply_filter()

    def _apply_filter(self) -> None:
        """按分类 + 名称搜索计算可见节点，交给画布过滤（不重排布局）。"""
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
        active = mode != "all" or bool(keyword)
        self.canvas.set_filter(visible if active else None)
        if active:
            self.hint.setText(f"筛选：显示 {len(visible)}/{len(self._nodes)} 个场景")
        elif self.hint.text().startswith("筛选："):
            self.hint.setText(f"{len(self._nodes)} 个场景 / {len(self._edges)} 条边")

    # ---------------------------------------------------------------- 交互
    def _on_node_selected(self, scene_id: str) -> None:
        self._selected_id = scene_id
        if scene_id:
            node = self._nodes.get(scene_id) or {}
            self.hint.setText(f"已选中场景「{node.get('name', scene_id)}」"
                              "（单击空白取消 · 双击进编辑器）")

    def _on_open_editor(self, scene_id: str) -> None:
        node = self._nodes.get(scene_id) or {}
        self.open_editor.emit(scene_id, str(node.get("name", "")))

    def _scene_name(self, scene_id: str) -> str:
        return str((self._nodes.get(scene_id) or {}).get("name", scene_id))

    # ---- 右键菜单 ----
    def _on_context_menu(self, scene_id: str, global_pos: QPoint) -> None:
        menu = self.build_context_menu(scene_id)
        menu.exec(global_pos)

    def build_context_menu(self, scene_id: str) -> QMenu:
        """构造节点右键菜单（旧前端 ctxMenuOptions 语义）。"""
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
        self._http.post(ROUTE_EDGES, {"source_scene_id": source_id,
                                      "target_scene_id": target_id})

    def _on_disconnect(self, source_id: str, target_id: str) -> None:
        if not self._require_http():
            return
        self.hint.setText("正在断开连接…")
        self._pending_edge = ("disconnect", source_id, target_id)
        self._http.delete_body(ROUTE_EDGES, {
            "source_scene_id": source_id,
            "target_scene_id": target_id,
        })

    def _on_apply_learned_edges(self) -> None:
        """把当前内存学习边写入资源库（人工确认，不自动写）。"""
        if not self._require_http():
            return
        if not self._learned_edges:
            self.hint.setText("当前没有学习边")
            return
        answer = QMessageBox.question(
            self, "应用学习边",
            f"将 {len(self._learned_edges)} 条学习边写入资源库？\n"
            "学习边来自识别兜底，可能包含误判，请确认后再写入。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        edges = [{"source": item.get("source"), "target": item.get("target")}
                 for item in self._learned_edges if isinstance(item, dict)]
        self.hint.setText(f"正在写入 {len(edges)} 条学习边…")
        self._http.post(ROUTE_PENDING_APPLY, {"edges": edges})

    def _on_delete_scene(self, scene_id: str) -> None:
        if not self._require_http():
            return
        name = self._scene_name(scene_id)
        answer = QMessageBox.question(
            self, "删除场景",
            f"确定删除场景「{name}」及其所有元素、连接边吗？\n此操作不可恢复！",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.hint.setText(f"正在删除场景「{name}」…")
        self._deleting_scene = scene_id
        self._http.delete(f"/api/resource/scenes/{scene_id}")

    # ---- 新建场景 ----
    def _on_create_scene(self) -> None:
        if not self._require_http():
            return
        name, ok = QInputDialog.getText(self, "新建场景", "场景名称：")
        name = (name or "").strip()
        if not ok or not name:
            return
        self.hint.setText(f"正在新建场景「{name}」…")
        self._http.post("/api/resource/scenes", {"name": name})

    # ---------------------------------------------------------------- 响应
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
        if self._deleting_scene and "/resource/scenes" in route and result.get("ok"):
            scene_id = self._deleting_scene
            self._deleting_scene = ""
            if scene_id and scene_id in self._nodes:
                del self._nodes[scene_id]
                self._edges = [
                    edge for edge in self._edges
                    if str(edge.get("source_scene_id")) != scene_id
                    and str(edge.get("target_scene_id")) != scene_id]
                if self._selected_id == scene_id:
                    self._selected_id = ""
                    self.canvas.set_selected("")
                # 其余节点位置不变：直接更新缓存 key，避免重排整图
                self._rebuild_node_edges()
                self._layout_cache = (self._layout_key(), self._current_positions())
                self.canvas.set_data(self._nodes, self._edges)
                self.status_label.setText(
                    f"{len(self._nodes)} 个场景 / {len(self._edges)} 条边")
                set_prop(self.status_label, "tag", "success")
                self._apply_filter()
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
                self._rebuild_node_edges()
                self._layout_cache = (self._layout_key(), self._current_positions())
                self.canvas.set_data(self._nodes, self._edges)
                self.status_label.setText(
                    f"{len(self._nodes)} 个场景 / {len(self._edges)} 条边")
                set_prop(self.status_label, "tag", "success")
                self._apply_filter()
            else:
                self._pending_edge = ("", "", "")
                self.hint.setText(f"跳转边操作失败：{result.get('detail') or result}")
            return

    def _on_failed(self, path: str, message: str) -> None:
        route = path.split("?")[0]
        # 删除失败后必须清掉标记，否则下一次无关的 {"ok": True} 回执
        # 仍会被误判成删除回执。
        self._deleting_scene = ""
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
