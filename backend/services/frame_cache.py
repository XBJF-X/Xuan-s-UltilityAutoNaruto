# -*- coding: utf-8 -*-
"""最新帧缓存（卡片墙实时缩略图的数据源）。

为什么需要它：``GET /api/device/{id}/screenshot`` 返回 1600×900 的 base64 PNG（1~3MB），
一轮 6 张卡片就是 10MB+ 流量，而且每次都要新建 Device（几百 ms~数秒）——不能当"实时画面"用。

本缓存的三个设计点（对应 docs/ui-qt-full-rewrite-plan.md §2.3）：

1. **复用识别帧**：任务循环本来每帧就会截图做识别，这里顺手把帧压成 320 宽的 JPEG（≈20KB）；
2. **有人看才编码**：``request()`` 由缩略图接口调用并带 TTL（默认 8s）。没人看时
   ``publish()`` 直接返回 None，**不产生任何编码开销**（识别循环零成本）；
3. **节流**：同一配置两次编码至少间隔 ``min_interval``（默认 0.7s），即使多张卡片同时看
   也不会把 CPU 打满。

线程安全：识别线程在写、HTTP 线程在读，全部走 ``threading.Lock``。
"""

from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)

MAX_WIDTH = 320
JPEG_QUALITY = 60
DEFAULT_MAX_AGE = 5.0        # 缓存多久算"新鲜"（超过就让接口自己截一帧）
DEFAULT_MIN_INTERVAL = 0.7   # 同一配置两次编码的最小间隔
DEMAND_TTL = 8.0             # "有人在看"的有效期


def _encode_jpeg(frame, max_width: int, quality: int) -> bytes | None:
    """把 BGR/GRAY 帧压成 JPEG（宽 ≤ max_width）。cv2 不可用时返回 None 并留痕。"""
    try:
        import cv2
    except ImportError as e:  # 运行期缺 cv2 属于环境损坏，必须留痕
        logger.warning("缺少 cv2，缩略图无法编码: %s", e)
        return None
    try:
        height, width = frame.shape[:2]
        if width > max_width:
            scale = max_width / float(width)
            frame = cv2.resize(frame, (max_width, max(1, int(round(height * scale)))),
                               interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
        if not ok:
            logger.warning("缩略图 JPEG 编码失败（%dx%d）", width, height)
            return None
        return buf.tobytes()
    except Exception as e:  # 帧结构异常（非 ndarray 等）不应影响识别主流程
        logger.warning("缩略图编码异常: %s", e)
        return None


class FrameCache:
    def __init__(self, max_width: int = MAX_WIDTH, quality: int = JPEG_QUALITY,
                 max_age: float = DEFAULT_MAX_AGE,
                 min_interval: float = DEFAULT_MIN_INTERVAL,
                 demand_ttl: float = DEMAND_TTL) -> None:
        self.max_width = int(max_width)
        self.quality = int(quality)
        self.max_age = float(max_age)
        self.min_interval = float(min_interval)
        self.demand_ttl = float(demand_ttl)
        self._lock = threading.Lock()
        self._frames: dict[str, tuple[float, bytes]] = {}
        self._demand: dict[str, float] = {}
        self._last_encode: dict[str, float] = {}

    # ---------------- 需求侧 ----------------
    def request(self, config_id: str) -> None:
        """标记"有人正在看这个配置的缩略图"（TTL 内有效）。"""
        if not config_id:
            return
        with self._lock:
            self._demand[config_id] = time.time()

    def wanted(self, config_id: str) -> bool:
        with self._lock:
            seen = self._demand.get(config_id, 0.0)
        return (time.time() - seen) <= self.demand_ttl

    # ---------------- 写入侧 ----------------
    def publish(self, config_id: str, frame) -> bytes | None:
        """识别帧到达时调用：无人看 / 帧为空 / 未到节流间隔 → 直接跳过（返回 None）。"""
        if not config_id or frame is None:
            return None
        now = time.time()
        with self._lock:
            seen = self._demand.get(config_id, 0.0)
            if (now - seen) > self.demand_ttl:
                return None
            last = self._last_encode.get(config_id, 0.0)
            if (now - last) < self.min_interval:
                return None
            self._last_encode[config_id] = now
        data = _encode_jpeg(frame, self.max_width, self.quality)
        if data is None:
            return None
        with self._lock:
            self._frames[config_id] = (now, data)
        return data

    def encode_now(self, config_id: str, frame) -> bytes | None:
        """接口兜底用：不受节流限制，立即编码并存缓存。"""
        if not config_id or frame is None:
            return None
        data = _encode_jpeg(frame, self.max_width, self.quality)
        if data is None:
            return None
        with self._lock:
            self._frames[config_id] = (time.time(), data)
            self._last_encode[config_id] = time.time()
        return data

    # ---------------- 读取侧 ----------------
    def get(self, config_id: str, max_age: float | None = None) -> bytes | None:
        limit = self.max_age if max_age is None else float(max_age)
        with self._lock:
            entry = self._frames.get(config_id)
        if entry is None:
            return None
        ts, data = entry
        if limit >= 0 and (time.time() - ts) > limit:
            return None
        return data

    def age(self, config_id: str) -> float | None:
        with self._lock:
            entry = self._frames.get(config_id)
        return None if entry is None else (time.time() - entry[0])

    def clear(self, config_id: str | None = None) -> None:
        with self._lock:
            if config_id is None:
                self._frames.clear()
                self._last_encode.clear()
                self._demand.clear()
            else:
                self._frames.pop(config_id, None)
                self._last_encode.pop(config_id, None)
                self._demand.pop(config_id, None)

    def stats(self) -> dict:
        with self._lock:
            return {
                "configs": len(self._frames),
                "bytes": sum(len(d) for _ts, d in self._frames.values()),
                "demand": [k for k, seen in self._demand.items()
                           if (time.time() - seen) <= self.demand_ttl],
            }


#: 进程级单例（识别线程写、HTTP 线程读）
frame_cache = FrameCache()
