# -*- coding: utf-8 -*-
"""战力截图保存（Todo：每日分享「保存战力截图」参数，统一待办 T3）。

需求原文：``[每日分享] 增加任务参数是否保存每日分享战力截图，默认关闭；
如果开启，则在根目录下 screen_shot/<配置用户名>/战力截图/ 保存当天点击分享后的图像``。

独立于调度器每日配额/日志清理体系：按用户名存放，不随日志 3 天清理删除，
不受每日截图上限限制，不参与反馈打包，也不随删除配置归档。

放在 Task 包内（同级）而不是 services：任务层属旧的 ``core/legacy``，反向依赖
services 会破坏分层；这里只依赖 ``backend.utils``（路径/清洗）与 cv2（编码）。
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("PowerShot")

#: 子目录名（放用户目录下的固定目录，方便用户找）
POWER_SHOT_DIR = "战力截图"
#: 根目录名（项目根下的 screen_shot/）
ROOT_DIR = "screen_shot"


def power_shot_root() -> Path:
    """根目录 ``<程序根>/screen_shot``（测试可 patch 本函数）。"""
    from backend.utils import get_real_path

    return Path(get_real_path(ROOT_DIR))


def save_power_screenshot(frame: Any, username: str, *,
                          when: datetime | None = None,
                          root: Path | str | None = None) -> Path:
    """把分享前的画面存成 PNG，返回保存路径。

    :param frame: ``Device.screen_cap()`` / ``Operationer.screen_cap()`` 的返回
        （OpenCV BGR ndarray）
    :param username: 配置用户名（进路径前必须清洗，防 ``..``/斜杠越界）
    :param when: 文件名时间戳（默认当前时间；测试注入固定值）
    :param root: 根目录覆盖（默认 ``power_shot_root()``；测试用 tmp）
    :raises ValueError: frame 为空/无法编码
    """
    if frame is None:
        raise ValueError("画面为空（截图失败）")
    from backend.runtime.paths import safe_component

    base = power_shot_root() if root is None else (Path(root) / ROOT_DIR)
    folder = base / safe_component(username, fallback="unknown") / POWER_SHOT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    stamp = (when or datetime.now()).strftime("%Y-%m-%d_%H-%M-%S")
    path = folder / f"{stamp}.png"
    import cv2

    ok, buffer = cv2.imencode(".png", frame)
    if not ok or buffer is None:
        raise ValueError("画面编码 PNG 失败")
    path.write_bytes(buffer.tobytes())
    logger.info("战力截图已保存：%s", path)
    return path


__all__ = ["POWER_SHOT_DIR", "ROOT_DIR", "power_shot_root", "save_power_screenshot"]
