# -*- coding: utf-8 -*-
"""帧中枢：同一次截图同时服务"识别"和"实时画面"。

## 为什么需要它

识别循环（OCR）和实时画面推送线程各自调用 ``Device.screen_cap()``，同一瞬间会截两次
图；更要命的是**两条流时序不同**，UI 上会出现"画面闪回一帧再继续"——因为先到的推送帧
比后到的识别帧旧。用户提的方案是对的：一个进程内只保留"最新一帧"，30ms 内需要帧的人
直接复用，超时才重新截。

## 契约

* ``publish()``：真正截图成功后写入，``seq`` 单调自增（同一进程内）；
* ``take()``：``reuse_window``（默认 30ms）内直接返回同一帧，超时返回 None；
* ``latest()``：取最新帧（可指定最大年龄），给推送线程兜底用；
* 帧对象**按只读约定共享**：消费方不得原位修改（识别侧只做 cv2 读取操作）。
  若将来出现原位改写的调用点，必须在 ``publish`` 里存副本。

层级：放在 ``core``，``api``（推帧）与 ``core.legacy``（Device）都能用，
不违反「services 不得 import api」的分层规则。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

#: 30ms 内复用同一次截图（用户给的窗口；小于一帧推送间隔 66ms，画面不会迟滞）
REUSE_WINDOW = 0.030
#: 超过这个年龄的帧视为过期（不做"复用"，但仍可作为推送兜底）
MAX_AGE = 5.0


@dataclass(frozen=True)
class FrameEntry:
    """一帧 + 它的时间戳与序号。"""

    frame: object
    ts: float
    seq: int

    def age(self) -> float:
        return time.time() - self.ts


class FrameHub:
    """最新帧缓存（线程安全）。"""

    def __init__(self, reuse_window: float = REUSE_WINDOW,
                 max_age: float = MAX_AGE) -> None:
        self.reuse_window = float(reuse_window)
        self.max_age = float(max_age)
        self._lock = threading.Lock()
        self._frames: dict[str, FrameEntry] = {}
        self._seq: dict[str, int] = {}

    # ---------------- 写 ----------------
    def publish(self, config_id: str, frame) -> FrameEntry | None:
        """截图成功后登记这一帧（同一配置 seq 自增）。"""
        if not config_id or frame is None:
            return None
        with self._lock:
            seq = self._seq.get(config_id, 0) + 1
            self._seq[config_id] = seq
            entry = FrameEntry(frame=frame, ts=time.time(), seq=seq)
            self._frames[config_id] = entry
        return entry

    # ---------------- 读 ----------------
    def latest(self, config_id: str, max_age: float | None = None) -> FrameEntry | None:
        """取最新帧；超过 ``max_age`` 视为没有。"""
        if not config_id:
            return None
        limit = self.max_age if max_age is None else float(max_age)
        with self._lock:
            entry = self._frames.get(config_id)
        if entry is None:
            return None
        if limit >= 0 and entry.age() > limit:
            return None
        return entry

    def take(self, config_id: str) -> FrameEntry | None:
        """30ms 内的帧直接复用（识别/推送共用同一次截图）。"""
        entry = self.latest(config_id, max_age=self.reuse_window)
        return entry if entry is not None else None

    # ---------------- 维护 ----------------
    def clear(self, config_id: str | None = None) -> None:
        with self._lock:
            if config_id is None:
                self._frames.clear()
                self._seq.clear()
            else:
                self._frames.pop(config_id, None)
                self._seq.pop(config_id, None)

    def stats(self) -> dict:
        with self._lock:
            return {cid: {"seq": e.seq, "age_ms": round(e.age() * 1000, 1)}
                    for cid, e in self._frames.items()}


#: 进程级单例
frame_hub = FrameHub()


__all__ = ["FrameHub", "FrameEntry", "frame_hub", "REUSE_WINDOW"]
