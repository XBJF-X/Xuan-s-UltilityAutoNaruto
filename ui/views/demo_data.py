# -*- coding: utf-8 -*-
"""离线演示数据（截图/评审/无后端演示用）。

2026-12-08：资源管理器页面删除后，场景资源图/场景编辑器/截图模式仍然需要这份示例数据，
从 ``ui/views/resource_page.py`` 抽离到这里，避免把已删除页面的代码当数据源。

* ``demo_resource_payload()``：3 个场景 + 14 个元素（字段与真实接口一致）
* ``demo_resource_edges()``：2 条跳转边
"""
from __future__ import annotations

def demo_resource_payload() -> dict:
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


def demo_resource_edges() -> list[dict]:
    return [
        {"id": "demo-edge-1", "source_scene_id": "demo-scene-1",
         "target_scene_id": "demo-scene-2"},
        {"id": "demo-edge-2", "source_scene_id": "demo-scene-2",
         "target_scene_id": "demo-scene-3"},
    ]


__all__ = ["demo_resource_payload", "demo_resource_edges"]
