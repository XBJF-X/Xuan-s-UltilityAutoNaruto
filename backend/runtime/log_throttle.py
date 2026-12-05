# -*- coding: utf-8 -*-
"""日志限流（v0.18.2）：把"战斗循环里每秒重复的 DEBUG"压成"10s 一条 + 重复次数"。

## 为什么
2026-12-05 实测：要塞争夺战 30 分钟产生 **21452 行日志（96% 是 DEBUG）**，
其中同一组消息每秒重复 5 条：

    transition 返回位置: ...            ×6476
    识别到场景: 决斗场-战斗中            ×3739
    连点器: 点击线程已启动，忽略重复启动请求 ×3739
    连点器: 连点已停止（引擎线程保留复用）   ×2797

这些日志会经 WebSocket 推给前端日志面板并在渲染进程里累积，是那一轮
内存从 744MB 涨到 1802MB 的主要驱动（renderer 157→450MB、backend 162→372MB）。

## 语义（既不丢信息，也不刷屏）
- 同一个 key 在 window 秒内的重复只输出**第 1 条**；
- 窗口到期后，如果期间有被压掉的重复，输出**一条**带"重复 N 次"的补记；
- 不同 key 互不影响；表格有上限（默认 1024 个 key），按最近使用淘汰；
- 线程安全（调度器/任务线程都会打日志）。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict

DEFAULT_WINDOW = 10.0
MAX_KEYS = 1024

_lock = threading.Lock()
_state: Dict[str, Dict[str, Any]] = {}


def _now() -> float:
    return time.monotonic()


def should_emit(key: str, window: float = DEFAULT_WINDOW) -> tuple:
    """判断这个 key 本次是否应该输出（不写日志，供 WS 出口等调用方自行处理）。

    Returns:
        (emit, repeat)：emit=True 时输出；repeat>0 表示"上次输出到现在累计被压掉几条"。
    """
    now = _now()
    with _lock:
        entry = _state.get(key)
        if entry is None:
            if len(_state) >= MAX_KEYS:
                # 按最近使用淘汰一半，避免无界增长（key 都来自固定日志点）
                for stale in sorted(_state, key=lambda k: _state[k]["at"])[:MAX_KEYS // 2]:
                    _state.pop(stale, None)
            _state[key] = {"at": now, "count": 0}
            return True, 0
        if now - entry["at"] >= max(0.0, float(window)):
            repeat = int(entry["count"])
            entry["at"] = now
            entry["count"] = 0
            return True, repeat
        entry["count"] = int(entry["count"]) + 1
        return False, 0


def log_throttled(logger: logging.Logger, level: int, key: str,
                  message: str, window: float = DEFAULT_WINDOW) -> bool:
    """按 key 限流输出；返回本次是否真的写了日志（便于回归断言）。"""
    log_it, repeat = should_emit(key, window)
    if not log_it:
        return False
    if repeat > 0:
        logger.log(level, "%s（过去 %.0fs 重复 %d 次，已合并）", message, window, repeat)
    else:
        logger.log(level, message)
    return True


def reset_for_tests() -> None:
    with _lock:
        _state.clear()


def active_keys() -> int:
    with _lock:
        return len(_state)


__all__ = ["log_throttled", "reset_for_tests", "active_keys", "DEFAULT_WINDOW", "MAX_KEYS"]
