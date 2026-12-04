# -*- coding: utf-8 -*-
"""可执行窗口「提前进入」偏移（天地战场 / 要塞争夺战）。

背景
----
这两个任务的活动入口只在固定时刻开启（周三 21:00 / 周六 20:00），而"从主场景寻路到
活动界面"要花时间。严格等到 21:00 才开始寻路的用户，往往走到界面时已经错过最佳入场
时机。因此允许把窗口**起点**整体提前 N 秒：程序先寻路到界面，入口一开就能进。

约定
----
- 只允许**提前**，不允许推迟：``seconds <= 0`` 时窗口原样返回；
- 只移动起点，**终点不变**（终点仍由"本任务执行多少分钟后执行叛忍"控制）；
- 上限 ``MAX_ADVANCE_SECONDS`` 与 ``DefaultConfig.json`` 的 ``最大值`` 保持一致。
  提前过多会让任务在活动入口尚未开启时就去点入口（点不到 / 报步骤失败），
  参数描述的警告就是针对这一点。
"""
from __future__ import annotations

import datetime as _dt
from typing import Iterable, List

from backend.core.legacy.Task.schedule import Window

PARAM_ADVANCE_SECONDS = "提前多少秒进入界面"
"""任务执行参数名：可执行窗口起点提前秒数（0~120，默认 0）"""

MAX_ADVANCE_SECONDS = 120
"""提前上限（秒），与 ``src/DefaultConfig.json`` 中该参数的 ``最大值`` 一致"""


def read_advance_seconds(ctx, task_name: str) -> int:
    """读取任务参数「提前多少秒进入界面」，返回收敛到 ``[0, MAX]`` 的秒数。

    容错：``ctx`` 为 None（未绑定排期）、参数缺失、非数字、布尔值一律按 0 处理；
    手改配置写出负数或超过 120 时收敛到边界，避免窗口起点被推到离谱的位置。
    """
    if ctx is None:
        return 0
    raw = ctx.param(task_name, PARAM_ADVANCE_SECONDS, 0)
    if isinstance(raw, bool):
        # bool 是 int 的子类（True == 1），但布尔值对这个参数没有意义 → 按 0 处理
        return 0
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return max(0, min(value, MAX_ADVANCE_SECONDS))


def advance_windows(windows: Iterable[Window], seconds: int) -> List[Window]:
    """把每个窗口的**起点**前移 ``seconds`` 秒（终点不变）。

    ``seconds <= 0`` 时原样返回（行为与引入该参数前逐字一致）；start 为 None 的
    无界窗口保持 None（不会凭空造出一个起点）。
    """
    items = list(windows)
    if seconds <= 0:
        return items
    delta = _dt.timedelta(seconds=seconds)
    return [Window(None if item.start is None else item.start - delta, item.end)
            for item in items]


__all__ = [
    "PARAM_ADVANCE_SECONDS",
    "MAX_ADVANCE_SECONDS",
    "read_advance_seconds",
    "advance_windows",
]
