# -*- coding: utf-8 -*-
"""场景资源图视图模型：业务分类、主场景焦点导航图、分类聚合总览、连接统计/路径。

纯数据/布局函数（不依赖 Qt），供 `SceneGraphPage` 和回归测试复用：
* `scene_category`：按业务名称归类为 9 个业务组（不再用 111 个原始名称前缀）；
* `neighbor_stats`：选中场景的直达/双向/两跳统计与入/出邻居列表；
* `shortest_path`：有向图 BFS 最短路径（页面搜索/路径高亮用）；
* `build_focus_view`：以焦点场景为中心的入/出/双向分区导航图，支持邻居按业务组
  折叠/展开（collapsed group 为聚合节点，点击展开；不丢原始场景节点）；
* `build_cluster_view`：按业务组的超节点总览，可展开成成员网格；组间有向边聚合
  计数（互反向的两条边用偏移错开），供“分组总览”模式使用。
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict, deque
from typing import Iterable

from ui.widgets.force_layout import node_height, node_width
from ui.resources.theme import SEMANTIC_COLORS

#: 业务分类顺序（也是聚合总览里的稳定排列顺序）
CATEGORY_ORDER = (
    "主场景与系统",
    "决斗与竞技",
    "组织与要塞",
    "冒险与副本",
    "任务与赛季",
    "福利与运营活动",
    "招募与养成",
    "情报与社交",
    "忍界指引与新手",
    "其他场景",
)

#: 业务分类规则：按名称前缀/关键词归类；未命中归“其他场景”
_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("主场景与系统", (
        "主场景", "设置", "公告", "登录界面", "退出游戏", "网络", "版本更新",
        "安装包更新", "响应超时", "重连提示", "登录授权", "是否隐藏气泡",
        "没有响应", "对方数据异常", "你的对手离开了游戏", "对手已经掉线",
        "铜币不足", "体力不足", "二级密码", "恭喜获得新徽章",
    )),
    ("忍界指引与新手", ("忍界指引", "重返木叶")),
    ("任务与赛季", ("忍法帖", "赛季任务", "周活跃大礼", "任务集会所", "任务奖励")),
    ("决斗与竞技", (
        "决斗场", "忍术对战", "更多玩法", "大蛇丸试炼", "绝迹战场", "积分赛",
        "忍者大赛", "忍者站", "忍者挑战", "火影格斗大赛", "无差别", "战区赛事",
        "决斗任务",
    )),
    ("组织与要塞", (
        "组织", "叛忍来袭", "追击晓组织", "要塞", "X之要塞", "跨服要塞战",
        "天地战场", "天之战场", "地之战场", "小队突袭", "离开队伍",
        "团队挑战",
    )),
    ("冒险与副本", (
        "冒险", "秘境探险", "丰饶之间", "试炼之地", "生存挑战", "修行之路",
        "副本内", "副本结算", "精英副本", "便捷扫荡", "扫荡-",
        "出战名单", "修罗副本",
    )),
    ("情报与社交", ("情报站", "好友", "聊天", "个人信息", "排行榜")),
    ("招募与养成", (
        "招募", "装备", "材料详情", "升级", "忍道称号", "格斗称号", "段位",
        "恭喜获得新称号",
    )),
    ("福利与运营活动", (
        "福利站", "活动", "冬日烟花季", "商城", "充值", "奖励", "每月签到",
        "邮件", "招财", "一乐外卖", "心悦俱乐部", "购物甜心", "购买体力",
        "恭喜你获得", "恭喜获得", "一键领取",
    )),
)

#: 业务组代表色（深色底 + 白字，浅/暗主题都可读）
CATEGORY_COLORS = {
    "主场景与系统": SEMANTIC_COLORS["category_main"],
    "决斗与竞技": SEMANTIC_COLORS["category_duel"],
    "组织与要塞": SEMANTIC_COLORS["category_org"],
    "冒险与副本": SEMANTIC_COLORS["category_adv"],
    "任务与赛季": SEMANTIC_COLORS["category_task"],
    "福利与运营活动": SEMANTIC_COLORS["category_welfare"],
    "招募与养成": SEMANTIC_COLORS["category_recruit"],
    "情报与社交": SEMANTIC_COLORS["category_intel"],
    "忍界指引与新手": SEMANTIC_COLORS["category_guide"],
    "其他场景": SEMANTIC_COLORS["category_other"],
}

FOCUS_GROUP_PREFIX = "group:focus:"
CLUSTER_GROUP_PREFIX = "group:cluster:"


def scene_category(name: str) -> str:
    """把场景名归到业务分类（确定性，未知场景安全退到“其他场景”）。"""
    text = str(name or "")
    for category, keys in _CATEGORY_RULES:
        for key in keys:
            if text.startswith(key) or key in text:
                return category
    return "其他场景"


def category_color(category: str) -> str:
    return CATEGORY_COLORS.get(str(category), CATEGORY_COLORS["其他场景"])


def category_order_key(category: str) -> tuple[int, str]:
    try:
        return CATEGORY_ORDER.index(category), category
    except ValueError:
        return len(CATEGORY_ORDER), category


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


def _focus_group_id(sector: str, category: str) -> str:
    return f"{FOCUS_GROUP_PREFIX}{sector}:{category}"


def build_focus_view(nodes: dict[str, dict], edges: list[dict], focus_id: str,
                     *, expanded: set[str] | None = None,
                     allowed: set[str] | None = None) -> dict:
    """构造以 ``focus_id`` 为中心的焦点导航图。

    * 出/入/双向分区：可前往（出向独有）、双向互达、可回到这里（入向独有）；
    * 每个分区按 ``scene_category`` 业务分组；默认出向/双向展开、入向折叠；
    * ``expanded=None`` 用默认展开；传集合则按集合展开对应 ``sector:category``；
      传空集为全部折叠（分组节点点击可展开）；
    * 返回 ``nodes/edges/annotations/expanded/groups/focus_id``。
    """
    if focus_id not in nodes:
        return {"nodes": {}, "edges": [], "annotations": [], "expanded": set(),
                "groups": {}, "focus_id": "", "sector_counts": {}}
    rel = focus_relation_edges(nodes, edges, focus_id, allowed)
    sectors = (
        ("out_only", "可前往"),
        ("mutual", "双向互达"),
        ("in_only", "可回到这里"),
    )
    groups: dict[str, dict[str, list[str]]] = {}
    valid_keys: set[str] = set()
    for sector, _label in sectors:
        by_cat: dict[str, list[str]] = defaultdict(list)
        for sid in rel[sector]:
            category = scene_category(str(nodes[sid].get("name", sid)))
            by_cat[category].append(sid)
        by_cat = {cat: _sorted_ids(nodes, ids) for cat, ids in by_cat.items()}
        groups[sector] = dict(sorted(by_cat.items(),
                                     key=lambda kv: category_order_key(kv[0])))
        for cat in groups[sector]:
            valid_keys.add(f"{sector}:{cat}")

    default_expanded = {
        f"{sector}:{cat}" for sector in ("out_only", "mutual")
        for cat in groups[sector]
    }
    actual_expanded = (default_expanded if expanded is None
                       else set(expanded) & valid_keys)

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
        for category, member_ids in groups[sector].items():
            key = f"{sector}:{category}"
            if key in actual_expanded:
                for sid in member_ids:
                    node = dict(nodes[sid])
                    node.update({"x": 0.0, "y": 0.0, "edges": [],
                                 "view": "focus", "sector": sector})
                    view_nodes[sid] = node
                    sector_items[sector].append(sid)
                    source_edges = rel[sector][sid]
                    kind = _majority_kind(_edge_kind(e) for e in source_edges)
                    if sector == "out_only":
                        add_edge(focus_id, sid, kind)
                    elif sector == "in_only":
                        add_edge(sid, focus_id, kind)
                    else:
                        add_edge(focus_id, sid, kind, bidirectional=True)
            else:
                gid = _focus_group_id(sector, category)
                label = f"{category} ({len(member_ids)})"
                group = {
                    "id": gid, "name": label, "x": 0.0, "y": 0.0,
                    "width": node_width(label), "height": node_height(),
                    "hasSymbol": True, "hasBaseImage": True, "edges": [],
                    "view": "focus", "sector": sector, "group": True,
                    "group_kind": "focus", "group_key": key,
                    "category": category, "count": len(member_ids),
                    "member_ids": list(member_ids),
                    "color": category_color(category),
                }
                view_nodes[gid] = group
                sector_items[sector].append(gid)
                kinds = []
                for sid in member_ids:
                    kinds.extend(_edge_kind(e) for e in rel[sector][sid])
                kind = _majority_kind(kinds)
                if sector == "out_only":
                    add_edge(focus_id, gid, kind)
                elif sector == "in_only":
                    add_edge(gid, focus_id, kind)
                else:
                    add_edge(focus_id, gid, kind, bidirectional=True)

    annotations = _layout_focus_view(view_nodes, sector_items, focus_id)
    sector_counts = {sector: len(rel[sector]) for sector, _label in sectors}
    return {
        "nodes": view_nodes,
        "edges": view_edges,
        "annotations": annotations,
        "expanded": actual_expanded,
        "groups": groups,
        "focus_id": focus_id,
        "sector_counts": sector_counts,
    }


def _layout_focus_view(view_nodes: dict[str, dict],
                       sector_items: dict[str, list[str]],
                       focus_id: str) -> list[dict]:
    """焦点导航图布局：中心焦点；左=可回到这里，右=可前往，上=双向互达。"""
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
        items = sector_items.get(sector) or []
        total_scenes = sum(
            int(view_nodes[item_id].get("count") or 1)
            if view_nodes[item_id].get("group") else 1
            for item_id in items)
        group_count = sum(1 for item_id in items
                          if view_nodes[item_id].get("group"))
        suffix = f"（{group_count} 组）" if group_count else ""
        annotations.append({
            "text": f"{labels[sector]} · {total_scenes} 个场景{suffix}",
            "x": min_x,
            "y": min_y - 32.0,
            "color": (SEMANTIC_COLORS["cluster_mutual"] if sector == "mutual"
                      else SEMANTIC_COLORS["cluster_default"]),
        })
    return annotations


# ====================================================================== 分类聚合总览
def _cluster_group_id(category: str) -> str:
    return f"{CLUSTER_GROUP_PREFIX}{category}"


def build_cluster_view(nodes: dict[str, dict], edges: list[dict],
                       *, expanded: set[str] | None = None,
                       allowed: set[str] | None = None) -> dict:
    """按业务分类聚合的超节点总览（可展开为成员网格 + 组间边计数）。

    * 折叠分类：一个超节点 ``业务组 (N)``；
    * 展开分类：保留分类头部节点（点击收起）+ 成员场景节点网格，用分类底色框
      标识范围；成员节点只作场景清单/选中定位，边仍保持在业务组层级；
    * 组间有向边按计数聚合为一条边并带数量标签；互为反向的两条边做垂直偏移，
      避免重叠；展开不会把几十条成员边重新倒进总览，避免再次变成毛线团。
    """
    active = {str(sid) for sid in nodes
              if sid in nodes and (allowed is None or str(sid) in allowed)}
    groups: dict[str, list[str]] = defaultdict(list)
    for sid in active:
        groups[scene_category(str(nodes[sid].get("name", sid)))].append(sid)
    categories = sorted(groups.keys(), key=category_order_key)
    for cat in categories:
        groups[cat] = _sorted_ids(nodes, groups[cat])
    actual_expanded = set(expanded or ()) & set(categories)

    pad = 16.0
    gap_x = 24.0
    gap_y = 16.0
    block_gap = 38.0
    max_row_w = 780.0
    blocks: list[dict] = []
    view_nodes: dict[str, dict] = {}
    boxes: list[dict] = []

    for category in categories:
        member_ids = groups[category]
        count = len(member_ids)
        color = category_color(category)
        if category in actual_expanded:
            header_label = f"{category} ({count})"
            header_w = node_width(header_label)
            header_h = node_height()
            header = {
                "id": _cluster_group_id(category), "name": header_label,
                "x": 0.0, "y": 0.0, "width": header_w, "height": header_h,
                "hasSymbol": True, "hasBaseImage": True, "edges": [],
                "view": "cluster", "group": True, "group_kind": "cluster_header",
                "category": category, "count": count,
                "member_ids": list(member_ids), "color": color,
            }
            cols = max(1, min(5, int(math.ceil(math.sqrt(count * 1.4)))))
            col_w = max(float(nodes[sid].get("width") or 60.0)
                        for sid in member_ids)
            row_h = node_height() + gap_y
            rows = int(math.ceil(count / cols))
            grid_w = cols * col_w + (cols - 1) * gap_x
            block_w = max(header_w + 2 * pad, grid_w + 2 * pad)
            members_bottom = pad + (rows - 1) * row_h + node_height()
            # 分组锚点在成员网格下方居中：对外连线向下离开，不穿过成员卡片
            header_center_y = members_bottom + gap_y + 10.0 + header_h / 2.0
            block_h = header_center_y + header_h / 2.0 + pad
            local_nodes: list[tuple[dict, float, float]] = [
                (header, block_w / 2.0, header_center_y)]
            for index, sid in enumerate(member_ids):
                row, col = divmod(index, cols)
                member = dict(nodes[sid])
                member.update({"x": 0.0, "y": 0.0, "edges": [],
                               "view": "cluster"})
                member_h = float(member.get("height") or 22.0)
                local_x = pad + col * (col_w + gap_x) + col_w / 2.0
                local_y = pad + row * row_h + member_h / 2.0
                local_nodes.append((member, local_x, local_y))
            box = {
                "id": f"box:cluster:{category}", "x": 0.0, "y": 0.0,
                "width": block_w, "height": block_h, "color": color,
                "category": category, "label": "",
            }
            blocks.append({"category": category, "expanded": True,
                           "width": block_w, "height": block_h,
                           "nodes": local_nodes, "box": box})
        else:
            label = f"{category} ({count})"
            width = node_width(label)
            height = node_height()
            group = {
                "id": _cluster_group_id(category), "name": label,
                "x": 0.0, "y": 0.0, "width": width, "height": height,
                "hasSymbol": True, "hasBaseImage": True, "edges": [],
                "view": "cluster", "group": True, "group_kind": "cluster",
                "category": category, "count": count,
                "member_ids": list(member_ids), "color": color,
            }
            block_w = width + 2 * pad
            block_h = height + 2 * (pad - 4.0)
            blocks.append({"category": category, "expanded": False,
                           "width": block_w, "height": block_h,
                           "nodes": [(group, block_w / 2.0, block_h / 2.0)],
                           "box": None})

    # 展开组各占一行并放在最上方（锚点底边朝下连线）；其余组按业务顺序紧凑排列
    ordered_blocks = ([block for block in blocks if block["expanded"]]
                      + [block for block in blocks if not block["expanded"]])
    cursor_x = 0.0
    cursor_y = 0.0
    row_h = 0.0
    previous_expanded = False
    for block in ordered_blocks:
        expanded = bool(block["expanded"])
        if cursor_x > 0.0 and (
                expanded or previous_expanded or cursor_x + block["width"] > max_row_w):
            cursor_x = 0.0
            cursor_y += row_h + block_gap
            row_h = 0.0
        ox, oy = cursor_x, cursor_y
        for node, local_x, local_y in block["nodes"]:
            node["x"] = ox + local_x
            node["y"] = oy + local_y
            view_nodes[str(node["id"])] = node
        if block["box"] is not None:
            box = block["box"]
            box["x"] = ox
            box["y"] = oy
            boxes.append(box)
        cursor_x += block["width"] + block_gap
        row_h = max(row_h, block["height"])
        previous_expanded = expanded

    # 聚合边：无论业务组是否展开，边都落在业务组头部节点上（成员节点不画边）
    def resolve(scene_id: str) -> str:
        category = scene_category(str(nodes[scene_id].get("name", scene_id)))
        return _cluster_group_id(category)

    aggregated: dict[tuple[str, str], dict] = {}
    for edge in edges or []:
        src = str(edge.get("source_scene_id", ""))
        dst = str(edge.get("target_scene_id", ""))
        if src not in active or dst not in active or src == dst:
            continue
        view_src, view_dst = resolve(src), resolve(dst)
        if view_src == view_dst:
            continue
        info = aggregated.setdefault(
            (view_src, view_dst), {"count": 0, "kinds": []})
        info["count"] += 1
        info["kinds"].append(_edge_kind(edge))
    view_edges: list[dict] = []
    for (view_src, view_dst), info in sorted(aggregated.items()):
        reciprocal = (view_dst, view_src) in aggregated
        offset = 0.0
        if reciprocal:
            offset = 8.0 if view_src < view_dst else -8.0
        kind = _majority_kind(info["kinds"])
        label = str(info["count"])
        item = {
            "id": f"cluster:{view_src}->{view_dst}",
            "source_scene_id": view_src,
            "target_scene_id": view_dst,
            "kind": kind,
            "implemented": kind == "nav",
            "count": info["count"],
        }
        if offset:
            item["offset"] = offset
        item["label"] = label
        view_edges.append(item)
    return {
        "nodes": view_nodes,
        "edges": view_edges,
        "boxes": boxes,
        "expanded": actual_expanded,
        "groups": {cat: list(ids) for cat, ids in groups.items()},
        "categories": categories,
    }


__all__ = [
    "CATEGORY_ORDER", "CATEGORY_COLORS", "FOCUS_GROUP_PREFIX",
    "CLUSTER_GROUP_PREFIX", "scene_category", "category_color",
    "neighbor_stats", "find_scene_id", "shortest_path",
    "focus_relation_edges", "build_focus_view", "build_cluster_view",
]
