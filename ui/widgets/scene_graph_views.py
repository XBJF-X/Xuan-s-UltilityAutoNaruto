# -*- coding: utf-8 -*-
"""场景资源图视图模型：焦点导航（左入 / 右出 / 上双向）、连接统计与路径。

纯数据/布局函数（不依赖 Qt），供 `SceneGraphPage` 和回归测试复用：
* `neighbor_stats`：选中场景的直达/双向/两跳统计与入/出邻居列表；
* `shortest_path`：有向图 BFS 最短路径（页面搜索/路径高亮用）；
* `build_focus_view`：中心焦点场景，左侧放可进入中心的来源节点，右侧放可前往
  的目标节点，上侧放双向互达节点。所有邻居都是真实场景节点，不使用超节点
  （不再有业务分组聚合节点、折叠分组或分组总览）。
"""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from typing import Iterable

from ui.resources.theme import SEMANTIC_COLORS


def _name_key(nodes: dict[str, dict], scene_id: str) -> tuple[str, str]:
    return (str((nodes.get(scene_id) or {}).get("name", scene_id)).casefold(), scene_id)


def _sorted_ids(nodes: dict[str, dict], ids: Iterable[str]) -> list[str]:
    return sorted((str(item) for item in ids), key=lambda sid: _name_key(nodes, sid))


def _edge_kind(edge: dict) -> str:
    kind = str(edge.get("kind") or "")
    if kind in ("nav", "jump", "learned"):
        return kind
    return "nav" if edge.get("implemented") else "jump"


def _majority_kind(kinds: Iterable[str], default: str = "nav") -> str:
    counts = Counter(k for k in kinds if k in ("nav", "jump", "learned"))
    if not counts:
        return default
    # 计数相同时优先 nav（导航边语义），保证确定性
    priority = {"nav": 0, "learned": 1, "jump": 2}
    return sorted(counts.items(), key=lambda kv: (-kv[1], priority[kv[0]]))[0][0]


# ====================================================================== 统计 / 路径
def _empty_stats() -> dict:
    return {
        "out_ids": [], "in_ids": [], "mutual_ids": [], "direct_ids": [],
        "two_hop_ids": [], "out_count": 0, "in_count": 0, "mutual_count": 0,
        "direct_count": 0, "two_hop_count": 0,
    }


def neighbor_stats(nodes: dict[str, dict], edges: list[dict], scene_id: str) -> dict:
    """选中节点的连接统计（按场景名排序，列表/计数一致）。

    * ``out_ids``：存在当前→对方 直接边；
    * ``in_ids``：存在对方→当前 直接边；
    * ``mutual_ids``：两方向都有；
    * ``direct_ids``：并集（直接相连的唯一场景）；
    * ``two_hop_ids``：沿出边恰好 2 步可达、且不是自身/直达邻居的场景。
    """
    if scene_id not in nodes:
        return _empty_stats()
    out_set: set[str] = set()
    in_set: set[str] = set()
    outgoing: dict[str, set[str]] = defaultdict(set)
    for edge in edges or []:
        source = str(edge.get("source_scene_id", ""))
        target = str(edge.get("target_scene_id", ""))
        if source not in nodes or target not in nodes or source == target:
            continue
        outgoing[source].add(target)
        if source == scene_id:
            out_set.add(target)
        if target == scene_id:
            in_set.add(source)
    mutual = out_set & in_set
    direct = out_set | in_set
    two_hop: set[str] = set()
    for mid in out_set:
        for target in outgoing.get(mid, ()):
            if target != scene_id and target not in direct:
                two_hop.add(target)
    return {
        "out_ids": _sorted_ids(nodes, out_set),
        "in_ids": _sorted_ids(nodes, in_set),
        "mutual_ids": _sorted_ids(nodes, mutual),
        "direct_ids": _sorted_ids(nodes, direct),
        "two_hop_ids": _sorted_ids(nodes, two_hop),
        "out_count": len(out_set),
        "in_count": len(in_set),
        "mutual_count": len(mutual),
        "direct_count": len(direct),
        "two_hop_count": len(two_hop),
    }


def find_scene_id(nodes: dict[str, dict], query: str) -> str:
    """按名称查场景：精确（忽略大小写）→ 前缀 → 包含，按名称稳定排序。"""
    needle = str(query or "").strip().casefold()
    if not needle:
        return ""
    ids = _sorted_ids(nodes, nodes.keys())
    for matcher in (
        lambda name: name == needle,
        lambda name: name.startswith(needle),
        lambda name: needle in name,
    ):
        for scene_id in ids:
            name = str((nodes.get(scene_id) or {}).get("name", scene_id)).casefold()
            if matcher(name):
                return scene_id
    return ""


def shortest_path(nodes: dict[str, dict], edges: list[dict],
                  source: str, target: str) -> list[str] | None:
    """有向跳转图 BFS 最短路径（含源/目标）；不可达返回 None。"""
    if source not in nodes or target not in nodes:
        return None
    if source == target:
        return [source]
    adjacency: dict[str, set[str]] = defaultdict(set)
    for edge in edges or []:
        src = str(edge.get("source_scene_id", ""))
        dst = str(edge.get("target_scene_id", ""))
        if src in nodes and dst in nodes and src != dst:
            adjacency[src].add(dst)
    frontier: deque[str] = deque([source])
    previous: dict[str, str | None] = {source: None}
    while frontier:
        current = frontier.popleft()
        for nxt in sorted(adjacency.get(current, ()),
                          key=lambda sid: _name_key(nodes, sid)):
            if nxt in previous:
                continue
            previous[nxt] = current
            if nxt == target:
                path: list[str] = []
                cursor: str | None = target
                while cursor is not None:
                    path.append(cursor)
                    cursor = previous[cursor]
                path.reverse()
                return path
            frontier.append(nxt)
    return None


# ====================================================================== 焦点导航图
def focus_relation_edges(nodes: dict[str, dict], edges: list[dict],
                         focus_id: str, allowed: set[str] | None = None) -> dict:
    """把与焦点直接相连的边按出/入/双向分到三类（供焦点视图与测试复用）。"""
    out_map: dict[str, list[dict]] = defaultdict(list)
    in_map: dict[str, list[dict]] = defaultdict(list)
    if focus_id not in nodes:
        return {"out_only": {}, "mutual": {}, "in_only": {}}
    for edge in edges or []:
        src = str(edge.get("source_scene_id", ""))
        dst = str(edge.get("target_scene_id", ""))
        if src not in nodes or dst not in nodes or src == dst:
            continue
        if src == focus_id:
            if allowed is None or dst in allowed:
                out_map[dst].append(edge)
        if dst == focus_id:
            if allowed is None or src in allowed:
                in_map[src].append(edge)
    out_set = set(out_map)
    in_set = set(in_map)
    return {
        "out_only": {sid: out_map[sid] for sid in out_set - in_set},
        "mutual": {sid: out_map[sid] + in_map[sid] for sid in out_set & in_set},
        "in_only": {sid: in_map[sid] for sid in in_set - out_set},
    }


def build_focus_view(nodes: dict[str, dict], edges: list[dict], focus_id: str,
                     *, allowed: set[str] | None = None) -> dict:
    """构造以 ``focus_id`` 为中心的焦点导航图。

    * 右侧 ``out_only``：可前往（只有中心→邻居）；
    * 上侧 ``mutual``：双向互达；
    * 左侧 ``in_only``：可回到这里（只有邻居→中心）；
    * 每个直接邻居都是独立真实场景节点，不再包装为超节点/分组。
    """
    if focus_id not in nodes:
        return {"nodes": {}, "edges": [], "annotations": [],
                "focus_id": "", "sector_counts": {}}
    rel = focus_relation_edges(nodes, edges, focus_id, allowed)
    sectors = (
        ("out_only", "可前往"),
        ("mutual", "双向互达"),
        ("in_only", "可回到这里"),
    )
    view_nodes: dict[str, dict] = {}
    center = dict(nodes[focus_id])
    center.update({"x": 0.0, "y": 0.0, "edges": [], "view": "focus",
                   "sector": "center"})
    view_nodes[focus_id] = center
    view_edges: list[dict] = []
    sector_items: dict[str, list[str]] = {"out_only": [], "mutual": [], "in_only": []}

    def add_edge(source: str, target: str, kind: str, **extra) -> None:
        item = {
            "id": f"focus:{source}->{target}",
            "source_scene_id": source,
            "target_scene_id": target,
            "kind": kind,
            "implemented": kind == "nav",
        }
        item.update(extra)
        view_edges.append(item)

    for sector, _label in sectors:
        for sid in _sorted_ids(nodes, rel[sector]):
            node = dict(nodes[sid])
            node.update({"x": 0.0, "y": 0.0, "edges": [],
                         "view": "focus", "sector": sector})
            view_nodes[sid] = node
            sector_items[sector].append(sid)
            kind = _majority_kind(_edge_kind(e) for e in rel[sector][sid])
            if sector == "out_only":
                add_edge(focus_id, sid, kind)
            elif sector == "in_only":
                add_edge(sid, focus_id, kind)
            else:
                add_edge(focus_id, sid, kind, bidirectional=True)

    annotations = _layout_focus_view(view_nodes, sector_items, focus_id)
    sector_counts = {sector: len(rel[sector]) for sector, _label in sectors}
    return {
        "nodes": view_nodes,
        "edges": view_edges,
        "annotations": annotations,
        "focus_id": focus_id,
        "sector_counts": sector_counts,
    }


def _layout_focus_view(view_nodes: dict[str, dict],
                       sector_items: dict[str, list[str]],
                       focus_id: str) -> list[dict]:
    """焦点导航图布局：中心焦点；左=可回到这里（可进入），右=可前往，上=双向互达。"""
    center = view_nodes[focus_id]
    center_w = float(center.get("width") or 80.0)
    center_h = float(center.get("height") or 22.0)
    center["x"], center["y"] = 0.0, 0.0
    col_gap = 28.0
    row_gap = 24.0
    sector_gap = 82.0
    max_col_items = 9
    top_max_w = 860.0
    sector_boxes: dict[str, tuple[float, float, float, float]] = {}

    def _box(ids: list[str]) -> tuple[float, float, float, float]:
        min_x = min(float(view_nodes[i]["x"]) - float(view_nodes[i]["width"]) / 2
                    for i in ids)
        max_x = max(float(view_nodes[i]["x"]) + float(view_nodes[i]["width"]) / 2
                    for i in ids)
        min_y = min(float(view_nodes[i]["y"]) - float(view_nodes[i]["height"]) / 2
                    for i in ids)
        max_y = max(float(view_nodes[i]["y"]) + float(view_nodes[i]["height"]) / 2
                    for i in ids)
        return min_x, max_x, min_y, max_y

    # 左（in_only）/右（out_only）：按列排，自上而下、向两侧展开
    for sector, sign in (("out_only", 1.0), ("in_only", -1.0)):
        items = sector_items.get(sector) or []
        if not items:
            continue
        columns = [items[i:i + max_col_items]
                   for i in range(0, len(items), max_col_items)]
        cursor_x = sign * (center_w / 2.0 + sector_gap)
        for column in columns:
            col_w = max(float(view_nodes[i]["width"]) for i in column)
            total_h = (sum(float(view_nodes[i]["height"]) for i in column)
                       + col_gap * (len(column) - 1))
            y = -total_h / 2.0
            x_center = cursor_x + sign * col_w / 2.0
            for item_id in column:
                node = view_nodes[item_id]
                h = float(node["height"])
                node["x"] = x_center
                node["y"] = y + h / 2.0
                y += h + col_gap
            cursor_x += sign * (col_w + 30.0)
        sector_boxes[sector] = _box(items)

    # 上（mutual）：多行横向排，整体抬到左右分区上方，避免与入向/出向节点重叠
    top_items = sector_items.get("mutual") or []
    if top_items:
        rows: list[list[str]] = []
        current: list[str] = []
        current_w = 0.0
        for item_id in top_items:
            width = float(view_nodes[item_id]["width"])
            extra = width if not current else width + 26.0
            if current and current_w + extra > top_max_w:
                rows.append(current)
                current, current_w = [], 0.0
                extra = width
            current.append(item_id)
            current_w += extra
        if current:
            rows.append(current)
        side_top = min(
            (box[2] for key, box in sector_boxes.items() if key in ("out_only", "in_only")),
            default=0.0)
        row_bottom = min(-(center_h / 2.0 + sector_gap), side_top - 44.0)
        for row in rows:
            row_h = max(float(view_nodes[i]["height"]) for i in row)
            row_w = (sum(float(view_nodes[i]["width"]) for i in row)
                     + 26.0 * (len(row) - 1))
            x = -row_w / 2.0
            center_y = row_bottom - row_h / 2.0
            for item_id in row:
                node = view_nodes[item_id]
                w = float(node["width"])
                node["x"] = x + w / 2.0
                node["y"] = center_y
                x += w + 26.0
            row_bottom = center_y - row_h / 2.0 - row_gap
        sector_boxes["mutual"] = _box(top_items)

    labels = {
        "out_only": "可前往",
        "mutual": "双向互达",
        "in_only": "可回到这里",
    }
    annotations: list[dict] = []
    for sector in ("out_only", "mutual", "in_only"):
        bbox = sector_boxes.get(sector)
        if bbox is None:
            continue
        min_x, _max_x, min_y, _max_y = bbox
        total_scenes = len(sector_items.get(sector) or [])
        annotations.append({
            "text": f"{labels[sector]} · {total_scenes} 个场景",
            "x": min_x,
            "y": min_y - 32.0,
            "color": (SEMANTIC_COLORS["cluster_mutual"] if sector == "mutual"
                      else SEMANTIC_COLORS["cluster_default"]),
        })
    return annotations


__all__ = [
    "neighbor_stats", "find_scene_id", "shortest_path",
    "focus_relation_edges", "build_focus_view",
]
