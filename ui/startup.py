# -*- coding: utf-8 -*-
"""Qt UI 启动期自适应：UI 缩放档位 + 初始窗口几何（纯函数，便于单测）。

背景（2026-12-21 用户反馈）：固定 1.25 倍 UI + 固定 1380×860 窗口，在
1366×768 或 1920×1080@125%/150% 的 Windows 缩放下会超出可用屏幕。

说明：Qt 的 ``QScreen.availableGeometry()`` 返回的是**逻辑像素**，已经包含
Windows 缩放（DPR 越高逻辑分辨率越小）；因此这里用可用逻辑宽高决定档位，
不再重复乘 ``devicePixelRatio``（否则等于双重缩放）。``device_pixel_ratio``
参数仅保留给调用方记录/测试，不改变逻辑像素计算。
"""
from __future__ import annotations

from dataclasses import dataclass

#: 初始窗口目标上限（与历史默认 `--size 1380x860` 对齐）
DEFAULT_DESIRED_W = 1380
DEFAULT_DESIRED_H = 860
#: 大档基准最小窗口（基准像素，按当前 UI SCALE 缩放）
BASE_MIN_W = 800
BASE_MIN_H = 520
#: 可用区域安全边距（避免贴边/任务栏/窗口阴影被裁切）
SCREEN_MARGIN_W = 40
SCREEN_MARGIN_H = 50

AUTO_SCALE_LEVELS = (
    (1600, 900, 1.25),
    (1440, 810, 1.10),
    (1280, 720, 1.00),
)
AUTO_SCALE_FALLBACK = 0.90


@dataclass(frozen=True)
class WindowGeometry:
    x: int
    y: int
    width: int
    height: int
    min_width: int
    min_height: int


def auto_scale_for_available(avail_width: int, avail_height: int,
                             device_pixel_ratio: float = 1.0) -> float:
    """按屏幕可用逻辑尺寸选择启动 UI 缩放档（0.90 ~ 1.25）。

    * 大屏/1080p 100%：保持历史 1.25；
    * 1920×1080@125% 约 1536×824 → 1.10；
    * 1920×1080@150% 或 1366×768@100% → 1.00 / 0.90；
    * 可用逻辑尺寸已含系统 DPI；``device_pixel_ratio`` 仅用于日志/测试。
    """
    del device_pixel_ratio  # 逻辑尺寸已包含系统缩放；避免重复缩放
    width = max(1, int(avail_width or 0))
    height = max(1, int(avail_height or 0))
    for need_w, need_h, scale in AUTO_SCALE_LEVELS:
        if width >= need_w and height >= need_h:
            return scale
    return AUTO_SCALE_FALLBACK


def window_geometry_for_screen(avail_x: int, avail_y: int,
                               avail_width: int, avail_height: int,
                               scale: float = 1.25,
                               desired_width: int = DEFAULT_DESIRED_W,
                               desired_height: int = DEFAULT_DESIRED_H,
                               ) -> WindowGeometry:
    """计算完整落在可用区域内的初始窗口几何（居中、夹取到屏幕）。

    目标尺寸先按可用区域的 90% 宽 / 86% 高计算，再受历史默认上限约束；
    小屏下最小尺寸不高于可用区域（否则 Qt 仍会撑出屏幕）。
    """
    av_w = max(1, int(avail_width or 1))
    av_h = max(1, int(avail_height or 1))
    scale = max(0.5, float(scale or 1.0))
    min_w = min(max(1, round(BASE_MIN_W * scale)),
                max(1, av_w - SCREEN_MARGIN_W))
    min_h = min(max(1, round(BASE_MIN_H * scale)),
                max(1, av_h - SCREEN_MARGIN_H))
    target_w = int(min(int(desired_width or DEFAULT_DESIRED_W),
                       max(min_w, round(av_w * 0.90))))
    target_h = int(min(int(desired_height or DEFAULT_DESIRED_H),
                       max(min_h, round(av_h * 0.86))))
    target_w = max(1, min(av_w, max(min_w, target_w)))
    target_h = max(1, min(av_h, max(min_h, target_h)))
    x = int(avail_x) + max(0, (av_w - target_w) // 2)
    y = int(avail_y) + max(0, (av_h - target_h) // 2)
    return WindowGeometry(x=x, y=y, width=target_w, height=target_h,
                          min_width=min_w, min_height=min_h)


__all__ = [
    "DEFAULT_DESIRED_W", "DEFAULT_DESIRED_H",
    "WindowGeometry", "auto_scale_for_available",
    "window_geometry_for_screen",
]
