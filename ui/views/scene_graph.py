# -*- coding: utf-8 -*-
"""场景资源图（M7 S2.2b，对齐旧前端 ResourceGraph.vue）。

功能（与旧前端一致）：
* 顶部：标题「场景资源图」+「资源管理器」入口 +「新建场景节点」+「刷新场景」；
* 画布：力导向布局、节点/边渲染、选中高亮**出边**、未实现跳转边标红、
  无底图节点黄字；拖拽节点/平移/滚轮缩放；双击节点进场景编辑器；
* 右键节点菜单：复制场景名称 / 连接到场景 ▸ 未连接场景 / 断开连接 ▸ 已连接出边 /
  删除场景（确认后连带元素与边）；
* 数据：GET /resource/full + /edges + /transitions；底图探测（并发由 HttpClient 线程池控制）。
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QHBoxLayout, QInputDialog, QLabel, QMenu, QMessageBox,
    QVBoxLayout, QWidget,
)

from ui.api.client import HttpClient
from ui.resources.theme import px
from ui.widgets.common import icon_button, set_prop, text_button
from ui.widgets.force_layout import node_height, node_width, run_force_layout
from ui.widgets.scene_graph_canvas import SceneGraphCanvas

ROUTE_FULL = "/api/resource/full"
ROUTE_EDGES = "/api/resource/edges"
ROUTE_TRANSITIONS = "/api/resource/transitions"

HINT_TEXT = "单击节点高亮关联 · 双击进入编辑器 · 右键节点菜单 · 拖拽节点移动 · 滚轮缩放"


def _demo_data() -> tuple[dict, list[dict]]:
    """离线演示：3 个场景 + 2 条跳转边（复用资源管理器的示例数据）。"""
    from ui.views.resource_page import _demo_edges, _demo_payload

    scenes = _demo_payload()["scenes"]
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
            "hasBaseImage": False,
            "edges": [],
        }
    edges = []
    for edge in _demo_edges():
        source = str(edge.get("source_scene_id", ""))
        target = str(edge.get("target_scene_id", ""))
        if source in nodes and target in nodes:
            item = {"source_scene_id": source, "target_scene_id": target,
                    "implemented": True}
            edges.append(item)
            nodes[source]["edges"].append(item)
            nodes[target]["edges"].append(item)
    if nodes:
        first = next(iter(nodes.values()))
        first["hasBaseImage"] = True
        for node in nodes.values():
            node["hasBaseImage"] = True
        # 演示里保留一个"无底图"节点，便于看黄字效果
        last_id = list(nodes)[-1]
        nodes[last_id]["hasBaseImage"] = False
    return nodes, edges


class SceneGraphPage(QWidget):
    """场景资源图（力导向）。"""

    back = Signal()
    open_editor = Signal(str, str)          # scene_id, scene_name
    open_manager = Signal()

    def __init__(self, http: HttpClient | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._http = http
        self._scenes: list[dict] = []
        self._edges: list[dict] = []
        self._nodes: dict[str, dict] = {}
        self._transitions: set[str] = set()
        self._full_loaded = False
        self._edges_loaded = False
        self._transitions_loaded = False
        self._selected_id = ""
        #: 正在删除的场景 id（删除回执时定位用；选中态可能已被清空）
        self._deleting_scene = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(10), px(16), px(8))
        root.setSpacing(px(8))

        # ---- 顶部工具栏 ----
        top = QHBoxLayout()
        top.setSpacing(px(8))
        self.back_btn = icon_button("ArrowBackBold", "返回卡片首页")
        self.back_btn.clicked.connect(self.back)
        top.addWidget(self.back_btn)
        self.title = QLabel("场景资源图")
        self.title.setProperty("role", "title")
        top.addWidget(self.title)
        self.status_label = QLabel("加载中…")
        set_prop(self.status_label, "tag", "warning")
        top.addWidget(self.status_label)
        top.addStretch(1)
        self.manager_btn = text_button("资源管理器", "MenuOutlined")
        self.manager_btn.clicked.connect(self.open_manager)
        top.addWidget(self.manager_btn)
        self.create_btn = text_button("新建场景节点", "AddOutlined", "primary")
        self.create_btn.clicked.connect(self._on_create_scene)
        top.addWidget(self.create_btn)
        self.refresh_btn = text_button("刷新场景", "RefreshOutlined")
        self.refresh_btn.clicked.connect(self.refresh)
        top.addWidget(self.refresh_btn)
        root.addLayout(top)

        # ---- 画布 ----
        self.canvas = SceneGraphCanvas()
        self.canvas.node_selected.connect(self._on_node_selected)
        self.canvas.open_editor_requested.connect(self._on_open_editor)
        self.canvas.context_menu_requested.connect(self._on_context_menu)
        root.addWidget(self.canvas, 1)

        # ---- 底部提示 ----
        footer = QHBoxLayout()
        footer.addStretch(1)
        self.hint_label = QLabel(HINT_TEXT)
        self.hint_label.setProperty("role", "tertiary")
        footer.addWidget(self.hint_label)
        root.addLayout(footer)

        self.hint = QLabel("")
        self.hint.setProperty("role", "tertiary")
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)

        if self._http is not None:
            self._http.json_ready.connect(self._on_json)
            self._http.bytes_ready.connect(self._on_bytes)
            self._http.failed.connect(self._on_failed)

    # ---------------------------------------------------------------- HTTP
    def attach_http(self, http: HttpClient | None) -> None:
        if http is self._http:
            return
        self._http = http
        if http is not None:
            http.json_ready.connect(self._on_json)
            http.bytes_ready.connect(self._on_bytes)
            http.failed.connect(self._on_failed)

    def refresh(self) -> None:
        """刷新场景图数据（全量场景 + 跳转边 + 已实现跳转集合）。"""
        if self._http is None:
            nodes, edges = _demo_data()
            self._nodes = nodes
            self._edges = edges
            run_force_layout(self._nodes, self._edges)
            self.canvas.set_data(self._nodes, self._edges)
            self.status_label.setText(f"{len(self._nodes)} 个场景 / {len(self._edges)} 条边")
            set_prop(self.status_label, "tag", "success")
            self.hint.setText("演示模式：以上为示例数据（未连接后端）")
            return
        self.hint.setText("正在加载场景数据…")
        self.status_label.setText("加载中…")
        set_prop(self.status_label, "tag", "warning")
        self._full_loaded = self._edges_loaded = self._transitions_loaded = False
        self._transitions = set()
        self.refresh_btn.setEnabled(False)
        self._http.get(ROUTE_FULL, timeout=30.0)
        self._http.get(ROUTE_EDGES, timeout=15.0)
        self._http.get(ROUTE_TRANSITIONS, timeout=15.0)

    # ---------------------------------------------------------------- 数据
    def _apply_full(self, data: dict) -> None:
        scenes = data.get("scenes") if isinstance(data, dict) else None
        self._scenes = list(scenes or [])
        self._full_loaded = True
        self._maybe_build()

    def _apply_edges(self, data) -> None:
        edges = data.get("edges") if isinstance(data, dict) else data
        self._edges = list(edges or [])
        self._edges_loaded = True
        self._maybe_build()

    def _apply_transitions(self, data) -> None:
        transitions = data.get("transitions") if isinstance(data, dict) else data
        self._transitions = {
            f"{item.get('source')}->{item.get('target')}"
            for item in transitions or [] if isinstance(item, dict)
        }
        self._transitions_loaded = True
        self._maybe_build()

    def _maybe_build(self) -> None:
        if not (self._full_loaded and self._edges_loaded
                and self._transitions_loaded):
            return
        self._build_graph()

    def _build_graph(self) -> None:
        nodes: dict[str, dict] = {}
        for scene in self._scenes:
            scene_id = str(scene.get("id"))
            name = str(scene.get("name", scene_id[:8]))
            nodes[scene_id] = {
                "id": scene_id,
                "name": name,
                "x": 0.0, "y": 0.0,
                "width": node_width(name),
                "height": node_height(),
                "hasSymbol": any(element.get("symbol")
                                 for element in scene.get("elements") or []),
                "hasBaseImage": False,
                "edges": [],
            }
        edges: list[dict] = []
        for edge in self._edges:
            source = str(edge.get("source_scene_id", ""))
            target = str(edge.get("target_scene_id", ""))
            source_node = nodes.get(source)
            target_node = nodes.get(target)
            if source_node is None or target_node is None:
                continue
            implemented = (f"{source_node['name']}->{target_node['name']}"
                           in self._transitions)
            item = {"source_scene_id": source, "target_scene_id": target,
                    "id": edge.get("id", ""), "implemented": implemented}
            edges.append(item)
            source_node["edges"].append(item)
            target_node["edges"].append(item)
        self._nodes = nodes
        self._edges = edges
        run_force_layout(self._nodes, self._edges)
        self.canvas.set_data(self._nodes, self._edges)
        self.status_label.setText(
            f"{len(self._nodes)} 个场景 / {len(self._edges)} 条边")
        set_prop(self.status_label, "tag", "success")
        self.refresh_btn.setEnabled(True)
        self.hint.setText("场景图已加载（拖拽/缩放/右键菜单可用）")
        self._probe_base_images()

    def _probe_base_images(self) -> None:
        """异步探测底图（旧前端并发 12；这里由 HttpClient 线程池自然限流）。"""
        if self._http is None:
            return
        for scene_id in list(self._nodes):
            self._http.get_bytes(f"/api/resource/scenes/{scene_id}/base_image",
                                 timeout=20.0)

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
        self._http.post(ROUTE_EDGES, {"source_scene_id": source_id,
                                      "target_scene_id": target_id})

    def _on_disconnect(self, source_id: str, target_id: str) -> None:
        if not self._require_http():
            return
        self.hint.setText("正在断开连接…")
        self._http.delete_body(ROUTE_EDGES, {
            "source_scene_id": source_id,
            "target_scene_id": target_id,
        })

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
        if route.endswith("/resource/full"):
            if isinstance(data, dict):
                self._apply_full(data)
            else:
                self.hint.setText("场景数据格式不正确")
            return
        if route.endswith("/resource/edges") and "edges" in result:
            self._apply_edges(result)
            return
        if route.endswith("/resource/transitions"):
            self._apply_transitions(result)
            return
        # 新建场景回执：本地插入节点（旧前端不触发全量刷新）
        if "/resource/scenes" in route and "scene" in result:
            scene = result.get("scene") or {}
            scene_id = str(scene.get("id", ""))
            name = str(scene.get("name", ""))
            if scene_id:
                self._nodes[scene_id] = {
                    "id": scene_id, "name": name,
                    "x": 0.0, "y": 0.0,
                    "width": node_width(name), "height": node_height(),
                    "hasSymbol": False, "hasBaseImage": False, "edges": [],
                }
                run_force_layout(self._nodes, self._edges)
                self.canvas.set_data(self._nodes, self._edges)
                self.status_label.setText(
                    f"{len(self._nodes)} 个场景 / {len(self._edges)} 条边")
                set_prop(self.status_label, "tag", "success")
            self.hint.setText(f"场景「{name}」已创建")
            return
        # 删除场景回执：有边则全量刷新，无边则本地移除（旧前端行为）
        if "/resource/scenes" in route and result.get("ok"):
            scene_id = self._deleting_scene or self._selected_id
            self._deleting_scene = ""
            node = self._nodes.get(scene_id) or {}
            if node.get("edges"):
                self.refresh()
            elif scene_id:
                self._nodes.pop(scene_id, None)
                self._edges = [edge for edge in self._edges
                               if edge.get("source_scene_id") != scene_id
                               and edge.get("target_scene_id") != scene_id]
                self.canvas.set_data(self._nodes, self._edges)
                self.status_label.setText(
                    f"{len(self._nodes)} 个场景 / {len(self._edges)} 条边")
            self.hint.setText("场景已删除")
            return
        # 跳转边写回执：重载数据（旧前端 loadData）
        if route.endswith("/resource/edges"):
            if result.get("ok") or "edge" in result:
                self.refresh()
                self.hint.setText("跳转边已更新，正在刷新…")
            else:
                self.hint.setText(f"跳转边操作失败：{result.get('detail') or result}")

    def _on_bytes(self, path: str, data: bytes) -> None:
        route = path.split("?")[0]
        if "/scenes/" in route and route.endswith("/base_image"):
            scene_id = route.split("/scenes/")[-1].split("/base_image")[0]
            node = self._nodes.get(scene_id)
            if node is not None:
                node["hasBaseImage"] = bool(data)
                self.canvas.update()

    def _on_failed(self, path: str, message: str) -> None:
        route = path.split("?")[0]
        if route.endswith("/resource/transitions"):
            # 过期/失败时按"没有已实现跳转"处理（旧前端 catch → null → 空集合）
            self._apply_transitions({"transitions": []})
            return
        if "/scenes/" in route and route.endswith("/base_image"):
            scene_id = route.split("/scenes/")[-1].split("/base_image")[0]
            node = self._nodes.get(scene_id)
            if node is not None:
                node["hasBaseImage"] = False
                self.canvas.update()
            return
        if route.endswith("/resource/full") or route.endswith("/resource/edges"):
            self.status_label.setText("加载失败")
            set_prop(self.status_label, "tag", "error")
            self.refresh_btn.setEnabled(True)
        self.hint.setText(f"场景资源图请求失败：{message}")


__all__ = ["SceneGraphPage", "HINT_TEXT", "ROUTE_FULL", "ROUTE_EDGES",
           "ROUTE_TRANSITIONS", "_demo_data"]
