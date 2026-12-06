# -*- coding: utf-8 -*-
"""卡片实时缩略图拉取器（M3.2）。

规则（docs/ui-qt-full-rewrite-plan.md §2.3 的 D2 决策）：

| 窗口状态 | 运行中的卡片 | 未启动卡片 |
|---|---|---|
| 可见 + 有焦点 | 1 fps | 默认封面（不发请求） |
| 可见 + 无焦点 | 0.5 fps（2s 一帧） | 默认封面 |
| 最小化 / 隐藏 | **停止**（计时器停表，恢复时立刻补一帧） | — |

只为**运行中**的卡片请求，且每拍最多并发 2 个请求（`QThreadPool` 只有 4 个线程，
不能把日志/状态请求挤掉）；后端那边还有 demand + 节流（`frame_cache`）。
"""

from __future__ import annotations

from PySide6.QtCore import QObject, QTimer, Signal

from ui.api.client import HttpClient

THUMB_PATH = "/api/device/{cid}/thumbnail"
FOCUS_INTERVAL_MS = 1000
UNFOCUS_INTERVAL_MS = 2000
MAX_INFLIGHT = 2


class ThumbnailPoller(QObject):
    thumb_ready = Signal(str, bytes)      # config_id, JPEG 字节

    def __init__(self, client: HttpClient, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._client = client
        self._ids: list[str] = []
        self._inflight: set[str] = set()
        self._cursor = 0
        self._enabled = True
        self._interval = FOCUS_INTERVAL_MS
        self._timer = QTimer(self)
        self._timer.setInterval(self._interval)
        self._timer.timeout.connect(self._tick)
        client.bytes_ready.connect(self._on_bytes)
        client.failed.connect(self._on_failed)

    # ---- 对外 ----
    def set_ids(self, config_ids: list[str]) -> None:
        """设置"运行中"的配置（其余卡片不会被请求）。"""
        self._ids = [c for c in dict.fromkeys(config_ids) if c]
        self._inflight &= set(self._ids)
        if self._ids:
            self._tick()          # 立刻先取一轮，避免等一个周期
            if self._enabled:
                self._timer.start()
        else:
            self._timer.stop()

    def set_interval(self, ms: int) -> None:
        self._interval = max(200, int(ms))
        self._timer.setInterval(self._interval)

    def set_enabled(self, on: bool) -> None:
        self._enabled = bool(on)
        if self._enabled and self._ids:
            self._timer.start()
            self._tick()
        else:
            self._timer.stop()

    @property
    def ids(self) -> list[str]:
        return list(self._ids)

    # ---- 内部 ----
    def _tick(self) -> None:
        if not self._enabled or not self._ids:
            return
        budget = MAX_INFLIGHT - len(self._inflight)
        if budget <= 0:
            return
        for _ in range(min(budget, len(self._ids))):
            cid = self._ids[self._cursor % len(self._ids)]
            self._cursor += 1
            if cid in self._inflight:
                continue
            self._inflight.add(cid)
            self._client.get_bytes(THUMB_PATH.format(cid=cid))

    @staticmethod
    def _cid_from_path(path: str) -> str:
        parts = path.strip("/").split("/")
        if len(parts) >= 4 and parts[0] == "api" and parts[1] == "device":
            return parts[2]
        return ""

    def _on_bytes(self, path: str, data: bytes) -> None:
        if not path.endswith("/thumbnail"):
            return
        cid = self._cid_from_path(path)
        if cid:
            self._inflight.discard(cid)
        if cid and data:
            self.thumb_ready.emit(cid, data)

    def _on_failed(self, path: str, _message: str) -> None:
        """失败也必须释放 inflight，否则这张卡以后再也请求不到。"""
        if not path.endswith("/thumbnail"):
            return
        cid = self._cid_from_path(path)
        if cid:
            self._inflight.discard(cid)
