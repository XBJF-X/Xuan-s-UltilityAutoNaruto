# -*- coding: utf-8 -*-
"""场景资源图力导向布局（M7 S2.2b，基准对齐旧前端 ResourceGraph.vue 的 d3-force）。

基准参数（见 ``docs/m7-resource-parity.md`` §2.2 / §11）：
* 初始**环形分布**：半径 ``max(250, min(900, 节点数×80))``，随机种子 ``42``；
* 斥力 ``-800``（按节点数温和放大）；连线目标 ``280``（随节点数放大）；
* 居中；约 **70 tick** 收敛（alpha 从 1 衰减到 0.02）。

2026-12-21 用户反馈“节点再分散一些”后的调整（保持“每条边统一目标长度”语义）：
* 弹簧强度 ``0.4 → 0.6 → 0.66``：位置松弛把节点推开后，较强弹簧把边拉回统一目标；
* 每 tick 除碰撞斥力外再做 **2 次位置松弛**（``COLLISION_RELAX_PASSES``）：直接
  按碰撞圆拆开仍重叠的节点，使中心与 hub 邻域真正分散，而非只靠 alpha 衰减的力；
* 软碰撞 padding 两轮提高：``12+min(16,count×0.08) → 8+min(12,...) → 36+min(28,...)``
  （200 节点约 52）；实际最小间距由位置松弛按同一碰撞半径（含 hub 留白）保证；
* 连线目标距离两轮提高：``280 → 392``（200 节点约 550，仍**所有边统一**），斥力
  基准 ``-800 → -1120``（200 节点约 -1400），迭代 ``70 → 85``：在首屏字号可读
  （12px）不变的前提下进一步拉开节点，首屏可见节点/边更少、留白更大，可平移看全图。

实现说明：Qt 侧不引入 d3；这里用 numpy 做向量化力导向（200 节点 85 tick 亚秒级），
输出节点 ``x/y`` 后由 ``SceneGraphCanvas`` 负责渲染（fitView 在画布侧做）。
"""
from __future__ import annotations

import math
import random

try:
    import numpy as np
except Exception:                                   # pragma: no cover - 理论不进入
    np = None

DEFAULT_ITERATIONS = 85
DEFAULT_SEED = 42
CHARGE = -1120.0
LINK_DISTANCE = 392.0
#: 旧前端基准 0.4；位置松弛会推开节点，较强弹簧把边长拉回统一目标附近
LINK_STRENGTH = 0.66
CENTER_STRENGTH = 0.01
VELOCITY_DECAY = 0.4
COLLIDE_PADDING = 36.0
#: 每 tick 的碰撞位置松弛次数（把仍重叠的碰撞圆直接拆开，保证节点真正分散）
COLLISION_RELAX_PASSES = 2
#: 高出入度节点：碰撞半径额外留白 = min(MAX, 度数 × FACTOR)
#: 注意：**不能再按度数放大连线长度**——场景图的每条边都表示 1 个跳转，
#: 长度差太大反而误导（2026-12-08 用户反馈长射线）。hub 的空间只靠碰撞泡泡。
HUB_COLLIDE_FACTOR = 1.0
HUB_COLLIDE_MAX = 36.0


def charge_strength(count: int) -> float:
    """斥力强度：200 节点时约 -1400（旧前端 -800 基准上随节点数放大）。

    2026-12-21 第二轮“仍不够分散”后由 -1000 提高到约 -1400；弹簧目标仍统一，
    不让单条边按度数变长（2026-12-08 用户反馈过“长射线”）。
    """
    return CHARGE * min(1.5, max(1.0, count / 160.0))


def link_distance(count: int) -> float:
    """所有边统一目标长度（随节点数适度放大；2026-12-21 第二轮再分散到约 550）。"""
    return LINK_DISTANCE * (1.0 + min(0.6, count / 500.0))


def collide_padding(count: int) -> float:
    """软碰撞 padding：36 + min(28, count×0.08)（200 节点约 52）。

    配合每 tick 的位置松弛按同一半径（含 hub 留白）保证最小间距；2026-12-21
    第二轮“仍不够分散”后由 20 提高到约 52，节点间距相对名称宽度明显拉开。
    """
    return COLLIDE_PADDING + min(28.0, count * 0.08)


def hub_collide_padding(degree: int) -> float:
    """高出入度节点的额外碰撞半径（hub 周围留出更宽的"泡泡"）。

    这是"让高度数节点离其他节点远一点"的**唯一**手段；连线目标长度保持统一，
    保证场景图里每条跳转边的视觉长度接近 1 单位（用户 2026-12-08 反馈）。
    """
    return min(HUB_COLLIDE_MAX, max(0, int(degree)) * HUB_COLLIDE_FACTOR)


def link_weight(degree_source: int, degree_target: int) -> float:
    """连线弹簧的度归一化权重（2026-12-08 去中心拥挤）。

    旧实现每条边对两端施加同等拉力，度数 50 的 hub 会把 50 个邻居全拽在
    中心形成密集团。这里按两端最大度数衰减：``1 / sqrt(max(1, deg))``，
    hub 对每个邻居的拉拽显著变弱，邻居由斥力自然摊开。

    纯 Python 兜底与 numpy 主路径共用同一权重，保证结果一致。
    """
    degree = max(1, int(degree_source), int(degree_target))
    return 1.0 / math.sqrt(float(degree))


def _seed_ring(node_ids: list[str], nodes: dict[str, dict],
               seed: int = DEFAULT_SEED) -> list[list[float]]:
    """环形初始分布（半径与随机抖动同旧前端）。"""
    count = len(node_ids)
    radius = max(250.0, min(900.0, count * 80.0))
    rand = random.Random(seed)
    positions = []
    for index in range(count):
        angle = (index * 2 * math.pi) / count if count else 0.0
        x = radius * math.cos(angle) + (rand.random() - 0.5) * 20
        y = radius * math.sin(angle) + (rand.random() - 0.5) * 20
        positions.append([x, y])
    return positions


def _layout_numpy(node_ids: list[str], nodes: dict[str, dict],
                  links: list[tuple[int, int]], iterations: int,
                  seed: int) -> list[list[float]]:
    positions = np.array(_seed_ring(node_ids, nodes, seed), dtype=float)
    count = len(node_ids)
    velocities = np.zeros_like(positions)
    charge = charge_strength(count)
    distance_target = link_distance(count)
    padding = collide_padding(count)
    link_pairs = [(source, target) for source, target in links
                  if source != target]
    degrees = np.zeros(count, dtype=float)
    for source, target in link_pairs:
        degrees[source] += 1
        degrees[target] += 1
    # 高度数节点的碰撞半径轻微放大：hub 邻域留出空隙（不与弹簧权重重复过强）
    hub_pad = np.minimum(HUB_COLLIDE_MAX, degrees * HUB_COLLIDE_FACTOR)
    radii = np.array([
        max(float(nodes[sid].get("width") or 60.0),
            float(nodes[sid].get("height") or 22.0)) / 2.0 + padding
        for sid in node_ids], dtype=float) + hub_pad
    # 成对索引只算一次（~20000 对），碰撞从 O(n²) Python 循环改为 numpy 向量化
    pair_i, pair_j = np.triu_indices(count, k=1)
    pair_radii = radii[pair_i] + radii[pair_j]
    link_src = np.array([source for source, _target in link_pairs], dtype=int)
    link_dst = np.array([target for _source, target in link_pairs], dtype=int)
    link_weights = np.array(
        [link_weight(int(degrees[s]), int(degrees[t]))
         for s, t in link_pairs], dtype=float)
    # 所有连线使用同一目标长度：边表示 1 个跳转，长度差过大会误导（用户反馈）
    link_targets = np.full(len(link_pairs), distance_target, dtype=float)
    link_count = max(1, len(link_pairs))

    for step in range(max(1, iterations)):
        # alpha：从 1 线性衰减到 alphaMin=0.02（与 d3 alphaDecay 目标一致）
        alpha = float(1.0 - (1.0 - 0.02) * (step / max(1, iterations - 1)))
        # ---- 斥力（O(n²) 向量化）----
        delta = positions[:, None, :] - positions[None, :, :]
        distance_sq = (delta ** 2).sum(axis=2) + 1e-6
        np.fill_diagonal(distance_sq, np.inf)
        distance = np.sqrt(distance_sq)
        repulsion = (-charge) * delta / (distance_sq[:, :, None] * distance[:, :, None])
        force = repulsion.sum(axis=1)
        # ---- 连线弹簧（向量化）----
        if link_count:
            vectors = positions[link_dst] - positions[link_src]
            lengths = np.linalg.norm(vectors, axis=1, keepdims=True)
            lengths[lengths == 0] = 1e-6
            correction = ((lengths - link_targets[:, None]) / lengths
                          * LINK_STRENGTH * 0.5 * link_weights[:, None])
            contributions = vectors * correction
            np.add.at(force, link_src, contributions)
            np.add.at(force, link_dst, -contributions)
        # ---- 向心 ----
        force -= positions * CENTER_STRENGTH
        # ---- 碰撞拆分（向量化成对处理）----
        pair_delta = positions[pair_j] - positions[pair_i]
        pair_distance = np.linalg.norm(pair_delta, axis=1)
        pair_distance[pair_distance == 0] = 1e-6
        overlap = pair_distance < pair_radii
        if bool(overlap.any()):
            push = ((pair_radii[overlap] - pair_distance[overlap])
                    / pair_distance[overlap] * 0.5)[:, None]
            correction = pair_delta[overlap] * push
            np.add.at(force, pair_i[overlap], -correction)
            np.add.at(force, pair_j[overlap], correction)
        # ---- 速度积分（速度衰减 0.4，等价 d3 velocityDecay）----
        velocities = (velocities + force * alpha) * (1.0 - VELOCITY_DECAY)
        positions = positions + velocities
        # ---- 碰撞位置松弛：直接拆开仍重叠的碰撞圆，避免中心/hub 邻居挤在一起 ----
        for _pass in range(max(0, COLLISION_RELAX_PASSES)):
            pair_delta = positions[pair_j] - positions[pair_i]
            pair_distance = np.linalg.norm(pair_delta, axis=1)
            pair_distance[pair_distance == 0] = 1e-6
            overlap = pair_distance < pair_radii
            if not bool(overlap.any()):
                break
            push = ((pair_radii[overlap] - pair_distance[overlap])
                    / pair_distance[overlap] * 0.5)[:, None]
            correction = pair_delta[overlap] * push
            np.add.at(positions, pair_i[overlap], -correction)
            np.add.at(positions, pair_j[overlap], correction)
        if not np.all(np.isfinite(positions)):
            positions = np.nan_to_num(positions, nan=0.0, posinf=5000.0,
                                      neginf=-5000.0)
        positions = np.clip(positions, -15000.0, 15000.0)
    return [[float(x), float(y)] for x, y in positions]


def _layout_pure(node_ids: list[str], nodes: dict[str, dict],
                 links: list[tuple[int, int]], iterations: int,
                 seed: int) -> list[list[float]]:
    """numpy 不可用时的纯 Python 兜底（同参数，速度较慢）。"""
    positions = _seed_ring(node_ids, nodes, seed)
    count = len(positions)
    velocities = [[0.0, 0.0] for _ in range(count)]
    charge = charge_strength(count)
    padding = collide_padding(count)
    degrees = [0] * count
    for source, target in links:
        degrees[source] += 1
        degrees[target] += 1
    radii = [
        max(float(nodes[sid].get("width") or 60.0),
            float(nodes[sid].get("height") or 22.0)) / 2.0 + padding
        + hub_collide_padding(degrees[position])
        for position, sid in enumerate(node_ids)]
    for step in range(max(1, iterations)):
        alpha = float(1.0 - (1.0 - 0.02) * (step / max(1, iterations - 1)))
        forces = [[0.0, 0.0] for _ in range(count)]
        for i in range(count):
            for j in range(count):
                if i == j:
                    continue
                dx = positions[i][0] - positions[j][0]
                dy = positions[i][1] - positions[j][1]
                distance_sq = dx * dx + dy * dy + 1e-6
                scale = (-charge) / (distance_sq * math.sqrt(distance_sq))
                forces[i][0] += dx * scale
                forces[i][1] += dy * scale
        for source, target in links:
            if source == target:
                continue
            dx = positions[target][0] - positions[source][0]
            dy = positions[target][1] - positions[source][1]
            length = math.hypot(dx, dy) or 1e-6
            weight = link_weight(degrees[source], degrees[target])
            target_distance = link_distance(count)
            correction = ((length - target_distance) / length
                          * LINK_STRENGTH * 0.5 * weight)
            forces[source][0] += dx * correction
            forces[source][1] += dy * correction
            forces[target][0] -= dx * correction
            forces[target][1] -= dy * correction
        for i in range(count):
            forces[i][0] -= positions[i][0] * CENTER_STRENGTH
            forces[i][1] -= positions[i][1] * CENTER_STRENGTH
            for j in range(i + 1, count):
                dx = positions[j][0] - positions[i][0]
                dy = positions[j][1] - positions[i][1]
                length = math.hypot(dx, dy) or 1e-6
                minimum = radii[i] + radii[j]
                if length < minimum:
                    push = (minimum - length) / length * 0.5
                    forces[i][0] -= dx * push
                    forces[i][1] -= dy * push
                    forces[j][0] += dx * push
                    forces[j][1] += dy * push
        for i in range(count):
            velocities[i][0] = (velocities[i][0] + forces[i][0] * alpha) * (1.0 - VELOCITY_DECAY)
            velocities[i][1] = (velocities[i][1] + forces[i][1] * alpha) * (1.0 - VELOCITY_DECAY)
            positions[i][0] += velocities[i][0]
            positions[i][1] += velocities[i][1]
        # 位置松弛与 numpy 主路径保持一致；放在边界裁剪之前统一处理
        for _pass in range(max(0, COLLISION_RELAX_PASSES)):
            moved = False
            for i in range(count):
                for j in range(i + 1, count):
                    dx = positions[j][0] - positions[i][0]
                    dy = positions[j][1] - positions[i][1]
                    length = math.hypot(dx, dy) or 1e-6
                    minimum = radii[i] + radii[j]
                    if length < minimum:
                        push = (minimum - length) / length * 0.5
                        positions[i][0] -= dx * push
                        positions[i][1] -= dy * push
                        positions[j][0] += dx * push
                        positions[j][1] += dy * push
                        moved = True
            if not moved:
                break
        for i in range(count):
            positions[i][0] = max(-15000.0, min(15000.0, positions[i][0]))
            positions[i][1] = max(-15000.0, min(15000.0, positions[i][1]))
    return positions


def run_force_layout(nodes: dict[str, dict], edges: list[dict], *,
                     iterations: int = DEFAULT_ITERATIONS,
                     seed: int = DEFAULT_SEED) -> None:
    """就地写入 ``nodes[...]["x"/"y"]``（dict 顺序即节点顺序，结果可复现）。

    ``edges`` 项需含 ``source_scene_id`` / ``target_scene_id``（不存在的节点忽略）。
    """
    node_ids = list(nodes.keys())
    if not node_ids:
        return
    index = {scene_id: position for position, scene_id in enumerate(node_ids)}
    links: list[tuple[int, int]] = []
    for edge in edges:
        source = index.get(str(edge.get("source_scene_id", "")))
        target = index.get(str(edge.get("target_scene_id", "")))
        if source is not None and target is not None:
            links.append((source, target))
    if np is not None:
        positions = _layout_numpy(node_ids, nodes, links, iterations, seed)
    else:                                            # pragma: no cover
        positions = _layout_pure(node_ids, nodes, links, iterations, seed)
    for scene_id, (x, y) in zip(node_ids, positions):
        nodes[scene_id]["x"] = x
        nodes[scene_id]["y"] = y


def node_width(name: str) -> float:
    """节点宽度：``min(240, max(60, 名称字符数×14 + 12))``（旧前端公式）。"""
    return max(60.0, min(240.0, len(name) * 14.0 + 12.0))


def node_height() -> float:
    return 22.0


__all__ = ["run_force_layout", "node_width", "node_height",
           "charge_strength", "link_distance", "collide_padding", "link_weight",
           "hub_collide_padding",
           "DEFAULT_ITERATIONS", "DEFAULT_SEED", "CHARGE", "LINK_DISTANCE",
           "LINK_STRENGTH", "CENTER_STRENGTH", "VELOCITY_DECAY",
           "COLLIDE_PADDING", "COLLISION_RELAX_PASSES",
           "HUB_COLLIDE_FACTOR", "HUB_COLLIDE_MAX"]
