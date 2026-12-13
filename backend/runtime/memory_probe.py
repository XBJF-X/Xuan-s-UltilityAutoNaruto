# -*- coding: utf-8 -*-
"""后端阶段内存采样（定位"设备初始化/截图循环/停止后"的 RSS 变化）。

设计原则：
- 只在**阶段边界/低频节拍**采样，绝不在每帧热路径里做 IO 或扫描；
- 采样本身只用 psutil 读当前进程 RSS，开销可忽略；
- 日志统一为 ``[MEM] phase=... rss=...MB delta=...MB ...``，便于从 Main.log 过滤；
- 基线在第一次 mark 时固定（通常是 backend 启动完成），delta 相对该基线。

用途：下次真实调度器运行时，Main.log 会记录：
    [MEM] phase=scheduler:lazy_init:begin ...
    [MEM] phase=scheduler:scene_graph ...
    [MEM] phase=scheduler:device ...
    [MEM] phase=scheduler:operationer ...
    [MEM] phase=screenshot:first ...
    [MEM] phase=screenshot:loop frames=... ...
    [MEM] phase=scheduler:stop:done ...
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from typing import Any, Deque, Dict

logger = logging.getLogger("MemoryProbe")

#: 截图循环采样间隔（秒）：够稀疏，不污染日志/性能
SCREENSHOT_SAMPLE_SECONDS = 30.0


def _rss_mb() -> float | None:
    try:
        import psutil
        return round(psutil.Process(os.getpid()).memory_info().rss / 1048576.0, 1)
    except Exception as e:
        logger.debug("读取进程 RSS 失败（忽略）: %s", e)
        return None


class MemoryProbe:
    """轻量阶段内存采样器（进程内单例）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._baseline: float | None = None
        self._last_rss: float | None = None
        self._last_screenshot_rss: float | None = None
        self._screenshot_frames = 0
        self._last_screenshot_at = 0.0
        self._history: Deque[Dict[str, Any]] = deque(maxlen=256)

    # ---------------------------------------------------------------- 阶段
    def mark(self, phase: str, *, logger_: logging.Logger | None = None,
             **fields: Any) -> Dict[str, Any]:
        """记录一个阶段点；同一次运行内所有 delta 相对第一次 mark。"""
        rss = _rss_mb()
        with self._lock:
            if rss is not None and self._baseline is None:
                self._baseline = rss
            baseline = self._baseline
            last = self._last_rss
            if rss is not None:
                self._last_rss = rss
            delta = (round(rss - baseline, 1)
                     if rss is not None and baseline is not None else None)
            since_last = (round(rss - last, 1)
                          if rss is not None and last is not None else None)
            entry = {
                "phase": str(phase),
                "rss_mb": rss,
                "baseline_mb": baseline,
                "delta_mb": delta,
                "since_last_mb": since_last,
                "at": time.time(),
                "fields": dict(fields),
            }
            self._history.append(entry)
        extra = " ".join(f"{k}={v}" for k, v in fields.items())
        text = (f"[MEM] phase={phase} rss={rss}MB baseline={baseline}MB "
                f"delta={delta}MB since_last={since_last}MB"
                + (f" {extra}" if extra else ""))
        self._write(text)
        return entry

    @staticmethod
    def _write(text: str) -> None:
        """[MEM] 是程序级内存事件，写日期目录下的 System.log，不写配置 Xuan.log。"""
        try:
            from backend.log_setup import get_program_file_handler
            system_logger = logging.getLogger("SystemMonitor.Memory")
            system_logger.setLevel(logging.INFO)
            system_logger.propagate = False
            handler = get_program_file_handler("System.log")
            if handler not in system_logger.handlers:
                system_logger.addHandler(handler)
            system_logger.info(text)
        except Exception as e:
            logger.debug("写入程序级 System.log 失败: %s", e)

    # ---------------------------------------------------------------- 截图
    def note_screenshot(self, config_id: str = "", *,
                        logger_: logging.Logger | None = None) -> None:
        """截图循环低频采样：第一帧 + 每 ``SCREENSHOT_SAMPLE_SECONDS`` 一次。"""
        now = time.monotonic()
        with self._lock:
            self._screenshot_frames += 1
            first = self._screenshot_frames == 1
            due = (now - self._last_screenshot_at) >= SCREENSHOT_SAMPLE_SECONDS
            if not first and not due:
                return
            self._last_screenshot_at = now
            frames = self._screenshot_frames
        self.mark("screenshot:first" if first else "screenshot:loop",
                  logger_=logger_, frames=frames, config=str(config_id or ""))

    # ---------------------------------------------------------------- 查询
    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "baseline_mb": self._baseline,
                "last_rss_mb": self._last_rss,
                "screenshot_frames": self._screenshot_frames,
                "history": list(self._history),
            }

    def reset(self) -> None:
        with self._lock:
            self._baseline = None
            self._last_rss = None
            self._last_screenshot_at = 0.0
            self._screenshot_frames = 0
            self._history.clear()


memory_probe = MemoryProbe()

__all__ = ["MemoryProbe", "memory_probe", "SCREENSHOT_SAMPLE_SECONDS"]
