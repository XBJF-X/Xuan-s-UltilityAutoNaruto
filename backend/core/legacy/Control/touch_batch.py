"""MiniTouch 单周期指令构造（连点器每次只投递一个按下→保持→抬起周期）。

连点器采用单周期主机节拍：``tap_command_batch`` 每次只发送一个周期，周期
之间由主机等待 ``max(连点间隔, hold) + 20ms``；不再把多个周期拼成一条批量
命令流，避免设备端命令排队积压。设备端仅有本周期自身的 ``w hold`` 等待。

本模块只负责**构造命令字符串**（纯函数，不碰设备），便于单测：
``test_scene/verify_clicker_batching.py``。
"""
from typing import List, Sequence, Tuple

# 单个周期的「按下保持」默认时长（毫秒）。游戏对触摸的判定需要一次完整的
# down→up，太短的按住时间在部分机型上会被判为无效点击。
DEFAULT_TAP_HOLD_MS = 80


def build_tap_points_cycle(points: Sequence[Sequence[int]], pressure: int,
                           hold_ms: int) -> str:
    """构造「单周期按下全部触点 → 保持 hold_ms → 抬起全部触点」的命令片段。

    :param points: 已转换/已裁剪的坐标列表 ``[[x, y], ...]``
    :param pressure: 按压力度
    :param hold_ms: 按下保持时长（毫秒）
    :return: 不含结尾 ``c`` 的命令片段（每行一条指令）
    """
    lines: List[str] = []
    for idx, (x, y) in enumerate(points):
        lines.append(f"d {idx} {x} {y} {pressure}")
    # 所有触点先一起提交，保证"同时按下"
    lines.append("c")
    if hold_ms > 0:
        lines.append(f"w {hold_ms}")
    for idx in range(len(points)):
        lines.append(f"u {idx}")
    # 所有触点一起提交，保证"同时抬起"
    lines.append("c")
    return "\n".join(lines)


def build_tap_batch(points: Sequence[Sequence[int]], pressure: int = 100,
                    hold_ms: int = DEFAULT_TAP_HOLD_MS) -> Tuple[str, int]:
    """构造单周期命令流（一次 ``tap_command_batch`` 提交）。

    设备端只有该周期自身的 ``w hold_ms`` 等待；周期之间的间隔由连点引擎在
    主机侧按 ``max(连点间隔, hold) + 20ms`` 控制，命令流中不再插入 ``w interval``。

    :param points: 坐标列表 ``[[x, y], ...]``（需已做过坐标转换与触点数量裁剪）
    :param pressure: 按压力度
    :param hold_ms: 本周期按下保持时长（毫秒）
    :return: ``(单周期命令流, 设备端显式等待毫秒数)``
    """
    if not points:
        raise ValueError("坐标列表为空，无法构造连点命令")

    hold_ms = max(0, int(hold_ms))
    cycle = build_tap_points_cycle(points, pressure, hold_ms)
    return cycle + "\n", hold_ms
