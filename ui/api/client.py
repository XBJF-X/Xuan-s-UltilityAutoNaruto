# -*- coding: utf-8 -*-
"""UI 侧唯一的通信出口：HTTP + WebSocket（v1 信封协议）。

分层约束（由 ``test_scene/verify_qt_layering.py`` 守护）：

* ``ui/`` 下任何模块**不得** import ``backend.*``（UI 只能走 HTTP/WS）；
* **网络出口**只允许本文件出现 ``127.0.0.1`` / ``ws://``；用户提示文案里的
  示例串（如 ``config_page.py`` 的串口格式说明）由测试显式登记，不算网络出口。

协议事实（与 ``frontend/src/api/ws/protocol.ts`` 对齐，后端零改动）：

* 连上后先发 ``{"type":"subscribe","protocol":1}`` 才切到 v1 信封；
* 信封：``{v, type, seq, ts, config_id, payload}``；
* 事件：``hello / log.batch / status / task.state / scheduler.snapshot /
  screenshot.limit / task.notice / error``；未知类型**必须忽略**（前向兼容）。

线程模型：HTTP 用 ``QThreadPool``，WS 用 ``QThread`` 内的独立 asyncio 事件循环，
两者都通过 Qt 信号把结果投递回 UI 线程——**UI 线程里不跑任何 asyncio**。
"""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any

from PySide6.QtCore import QObject, QRunnable, QThread, QThreadPool, Signal

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4199

#: v1 事件类型 → legacy 类型（Qt 侧统一按 legacy 语义处理，方便与 Vue 版行为对齐）
V1_TO_LEGACY = {
    "status": "status",
    "task.state": "task_state",
    "scheduler.snapshot": "scheduler_snapshot",
    "screenshot.limit": "screenshot_limit",
    "task.notice": "task_notice",
}

KNOWN_TYPES = {"hello", "log.batch", "error", "log.truncated", *V1_TO_LEGACY}


def error_text(exc: Exception) -> str:
    """HTTP 失败提示：优先取 FastAPI 的 detail，避免页面只看到 409。"""
    text = str(exc)
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            data = response.json()
            if isinstance(data, dict):
                detail = data.get("detail")
                if isinstance(detail, str) and detail:
                    return detail
        except Exception:
            pass
    return text


def base_url(port: int = DEFAULT_PORT) -> str:
    return f"http://{DEFAULT_HOST}:{port}"


def ws_url(port: int = DEFAULT_PORT) -> str:
    return f"ws://{DEFAULT_HOST}:{port}/ws/logs"


def subscribe_frame(config_ids: list[str] | None = None) -> str:
    frame: dict[str, Any] = {"type": "subscribe", "protocol": 1}
    if config_ids:
        frame["config_ids"] = list(config_ids)
    return json.dumps(frame, ensure_ascii=False)


def normalize_frame(raw: Any) -> dict[str, Any]:
    """把三类帧归一：``logs`` / ``message`` / ``unknown``（纯函数，便于离线单测）。"""
    if isinstance(raw, list):
        # legacy 数组帧：["log", batch]
        if len(raw) == 2 and raw[0] == "log":
            batch = raw[1] if isinstance(raw[1], list) else [raw[1]]
            return {"kind": "logs", "entries": [_log_entry(x) for x in batch], "dropped": 0}
        return {"kind": "unknown", "type": str(raw[0]) if raw else ""}
    if not isinstance(raw, dict):
        return {"kind": "unknown", "type": ""}
    if "v" in raw and "type" in raw:
        ftype = str(raw.get("type") or "")
        payload = raw.get("payload") or {}
        if ftype == "log.batch":
            entries = payload.get("entries") or []
            return {"kind": "logs", "entries": [_log_entry(x) for x in entries],
                    "dropped": int(payload.get("dropped") or 0)}
        if ftype in V1_TO_LEGACY:
            msg = {"type": V1_TO_LEGACY[ftype], "data": payload,
                   "config_id": payload.get("config_id") or raw.get("config_id") or ""}
            return {"kind": "message", "message": msg}
        if ftype in ("hello", "error", "log.truncated"):
            msg = dict(payload)
            msg["type"] = ftype
            return {"kind": "message", "message": msg}
        return {"kind": "unknown", "type": ftype}
    # legacy 单帧
    mtype = str(raw.get("type") or "")
    if mtype == "log":
        return {"kind": "logs", "entries": [_log_entry(raw)], "dropped": 0}
    return {"kind": "message", "message": raw}


def _log_entry(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {"level": "INFO", "message": str(item), "config_id": "", "ts": 0}
    return {
        "level": str(item.get("level") or "INFO"),
        "message": str(item.get("message") or ""),
        "config_id": str(item.get("config_id") or ""),
        "logger_name": str(item.get("logger_name") or ""),
        "ts": int(item.get("ts") or 0),
    }


def history_key(entry: dict[str, Any]) -> str:
    """历史/实时日志去重键（与 Vue 版逐字一致：秒级 ts + 级别 + logger + 内容）。"""
    ts = int(entry.get("ts") or 0) // 1000
    return f"{ts}:{entry.get('level', '')}:{entry.get('logger_name', '')}:" \
           f"{entry.get('message', '')}"


# ---------------------------------------------------------------- HTTP
class _HttpJob(QRunnable):
    def __init__(self, fn, on_ok, on_err) -> None:
        super().__init__()
        self._fn = fn
        self._on_ok = on_ok
        self._on_err = on_err

    def run(self) -> None:  # noqa: D102
        try:
            self._on_ok(self._fn())
        except Exception as exc:  # noqa: BLE001 - 网络层任何异常都只上报，不吞
            self._on_err(exc)


class HttpClient(QObject):
    """轻量 HTTP 客户端：所有请求在线程池里跑，结果用信号回主线程。"""

    json_ready = Signal(str, object)   # path, data（兼容旧调用点）
    #: path, tag, data。tag 为调用方自定义的关联键（如 "scene.delete"），
    #: 让页面不必再靠 path 子串猜"这条回执是不是我的"（2026-12 架构审阅 A3）。
    json_tagged = Signal(str, object, object)
    bytes_ready = Signal(str, bytes)   # path, 原始字节（缩略图用）
    failed = Signal(str, str)          # path, message
    #: 带请求票据的原始字节/失败回执（H-11/M-29/L-11：页面按自己的 tag 过滤）
    bytes_tagged = Signal(str, object, object)
    failed_tagged = Signal(str, object, str)

    def __init__(self, port: int = DEFAULT_PORT, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._port = port
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(4)

    def set_port(self, port: int) -> None:
        self._port = port

    def get(self, path: str, timeout: float = 5.0, tag: object = "") -> None:
        self._request("GET", path, None, timeout, tag=tag)

    def post(self, path: str, payload: dict | None = None, timeout: float = 15.0,
             tag: object = "") -> None:
        self._request("POST", path, payload, timeout, tag=tag)

    def put(self, path: str, payload: dict | None = None, timeout: float = 15.0,
             tag: object = "") -> None:
        self._request("PUT", path, payload, timeout, tag=tag)

    def delete(self, path: str, timeout: float = 15.0, tag: object = "") -> None:
        self._request("DELETE", path, None, timeout, tag=tag)

    def delete_body(self, path: str, payload: dict | None = None,
                    timeout: float = 15.0, tag: object = "") -> None:
        """带请求体的 DELETE（资源库跳转边删除接口把 source/target 放 body）。"""
        self._request("DELETE", path, payload, timeout, tag=tag)

    def post_file(self, path: str, file_path: str, *, field: str = "file",
                  timeout: float = 60.0, tag: object = "") -> None:
        """multipart 上传单个文件（资源库换图用），成功后按 JSON 回调。

        表情/图片接口（`POST /api/resource/elements/{id}/image`）收的是
        ``UploadFile``（multipart 字段名 ``file``），普通 ``_request`` 只发 JSON。
        """
        import requests

        url = base_url(self._port) + path

        def call():
            name = file_path.replace("\\", "/").rsplit("/", 1)[-1] or "upload.bin"
            with open(file_path, "rb") as handle:
                files = {field: (name, handle, "application/octet-stream")}
                resp = requests.post(url, files=files, timeout=timeout)
            resp.raise_for_status()
            if not resp.content:
                return {}
            return resp.json()

        def ok(data):
            self.json_ready.emit(path, data)
            self.json_tagged.emit(path, tag, data)

        def err(exc):
            self.failed.emit(path, error_text(exc))
            self.failed_tagged.emit(path, tag, error_text(exc))

        self._pool.start(_HttpJob(call, ok, err))

    def get_bytes(self, path: str, timeout: float = 4.0, tag: object = "") -> None:
        """取原始字节（缩略图 JPEG）：不走 json 解析。"""
        import requests

        url = base_url(self._port) + path

        def call():
            resp = requests.get(url, timeout=timeout)
            resp.raise_for_status()
            return resp.content

        def ok(data):
            raw = bytes(data or b"")
            self.bytes_ready.emit(path, raw)
            self.bytes_tagged.emit(path, tag, raw)

        def err(exc):
            message = error_text(exc)
            self.failed.emit(path, message)
            self.failed_tagged.emit(path, tag, message)

        self._pool.start(_HttpJob(call, ok, err))

    def _request(self, method: str, path: str, payload: dict | None,
                 timeout: float, tag: object = "") -> None:
        import requests

        url = base_url(self._port) + path

        def call():
            resp = requests.request(method, url, json=payload, timeout=timeout)
            resp.raise_for_status()
            if not resp.content:
                return {}
            return resp.json()

        def ok(data):
            self.json_ready.emit(path, data)
            self.json_tagged.emit(path, tag, data)

        def err(exc):
            message = error_text(exc)
            self.failed.emit(path, message)
            self.failed_tagged.emit(path, tag, message)

        self._pool.start(_HttpJob(call, ok, err))


# ---------------------------------------------------------------- WebSocket
class _WsWorker(QThread):
    frame = Signal(dict)
    state = Signal(bool)
    notice = Signal(str)

    def __init__(self, url: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._url = url
        self._stop = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws = None

    def stop(self) -> None:
        self._stop.set()
        loop, ws = self._loop, self._ws
        if loop is not None and ws is not None:
            try:
                loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_safe_close(ws)))
            except RuntimeError:
                pass  # 事件循环已关闭：worker 自己会退出

    def send_json(self, message: dict) -> None:
        """从 GUI 线程往 WS 发一条消息（投递到 worker 的事件循环）。"""
        loop, ws = self._loop, self._ws
        if loop is None or ws is None:
            return

        async def _send():
            try:
                await ws.send(json.dumps(message, ensure_ascii=False))
            except Exception as e:      # 连接刚断：忽略，订阅会在重连后重发
                self.notice.emit(f"WS 发送失败：{e}")

        try:
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_send()))
        except RuntimeError:
            return

    def run(self) -> None:  # noqa: D102
        try:
            asyncio.run(self._main())
        except Exception as exc:  # noqa: BLE001 - 线程顶层兜底，必须留下痕迹
            self.notice.emit(f"WS 线程异常退出：{exc}")

    async def _main(self) -> None:
        try:
            import websockets
        except ImportError as exc:
            self.notice.emit(f"缺少 websockets 依赖：{exc}")
            return
        self._loop = asyncio.get_running_loop()
        while not self._stop.is_set():
            try:
                async with websockets.connect(
                    self._url, open_timeout=5, ping_interval=20, ping_timeout=20,
                    max_queue=64,
                ) as ws:
                    self._ws = ws
                    self.state.emit(True)
                    await ws.send(subscribe_frame())
                    async for raw in ws:
                        if self._stop.is_set():
                            break
                        if isinstance(raw, (bytes, bytearray)):
                            continue
                        try:
                            payload = json.loads(raw)
                        except (ValueError, TypeError):
                            continue  # 服务端可能回文本 pong
                        if isinstance(payload, dict):
                            self.frame.emit(payload)
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001 - 断线是常态，重连即可
                self.notice.emit(f"WS 断开：{exc}")
            finally:
                self._ws = None
            self.state.emit(False)
            for _ in range(30):  # 3s 后重连；分片等待以便及时响应 stop()
                if self._stop.is_set():
                    return
                await asyncio.sleep(0.1)


async def _safe_close(ws) -> None:
    try:
        await ws.close()
    except Exception:  # noqa: BLE001 - 关闭失败无需处理，连接已断
        return


class WsClient(QObject):
    """WS 客户端门面：连接状态 + 归一化后的帧 + 实时画面。"""

    frame = Signal(dict)          # 原始帧
    parsed = Signal(dict)         # normalize_frame 的结果
    video_frame = Signal(str, bytes, int)   # config_id, JPEG 字节, seq（用于丢弃旧帧）
    connected = Signal(bool)
    notice = Signal(str)

    def __init__(self, port: int = DEFAULT_PORT, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._port = port
        self._worker: _WsWorker | None = None
        self._connected = False
        #: 期望的实时画面订阅 {config_id: fps}（重连后自动补发）
        self._video_subs: dict[str, int] = {}

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def video_subs(self) -> dict:
        """当前的实时画面订阅（副本，供 UI 判断哪些卡片不用再轮询）。"""
        return dict(self._video_subs)

    def start(self) -> None:
        if self._worker is not None:
            return
        worker = _WsWorker(ws_url(self._port), self)
        worker.frame.connect(self.frame)
        worker.frame.connect(self._on_frame)
        worker.state.connect(self._on_state)
        worker.notice.connect(self.notice)
        worker.start()
        self._worker = worker

    # ---- 实时画面订阅 ----
    def request_video(self, config_id: str, fps: int) -> None:
        """订阅/调整某个配置的实时画面（fps<=0 表示退订）。"""
        if not config_id:
            return
        fps = int(fps)
        if fps <= 0:
            if self._video_subs.pop(config_id, None) is None:
                return
            self._send_video("video.unsubscribe", config_id, 0)
            return
        if self._video_subs.get(config_id) == fps:
            return
        self._video_subs[config_id] = fps
        self._send_video("video.subscribe", config_id, fps)

    def sync_video(self, wanted: dict) -> None:
        """把订阅集合同步成 ``wanted``（多退少补），供"页面切换"时一次性对齐。"""
        for config_id in list(self._video_subs):
            if config_id not in wanted:
                self.request_video(config_id, 0)
        for config_id, fps in (wanted or {}).items():
            self.request_video(config_id, int(fps))

    def _send_video(self, kind: str, config_id: str, fps: int) -> None:
        worker = self._worker
        if worker is None:
            return
        worker.send_json({"type": kind, "config_id": config_id, "fps": int(fps)})

    def _on_state(self, ok: bool) -> None:
        self._connected = ok
        if ok and self._video_subs:
            # 重连后服务端订阅已清空，补发一次
            for config_id, fps in list(self._video_subs.items()):
                self._send_video("video.subscribe", config_id, fps)
        self.connected.emit(ok)

    def stop(self) -> None:
        worker, self._worker = self._worker, None
        if worker is None:
            return
        worker.stop()
        if not worker.wait(3000):
            self.notice.emit("WS 线程未在 3s 内退出")

    def _on_frame(self, raw: dict) -> None:
        if str(raw.get("type") or "") == "video.frame":
            self._on_video(raw)
            return
        self.parsed.emit(normalize_frame(raw))

    def _on_video(self, raw: dict) -> None:
        """实时画面帧：base64 → 字节，交给 UI 线程做 QPixmap。"""
        import base64

        config_id = str(raw.get("config_id") or "")
        text = str(raw.get("data") or "")
        if not config_id or not text:
            return
        try:
            data = base64.b64decode(text)
        except (ValueError, TypeError):
            return
        if not data:
            return
        try:
            seq = int(raw.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        self.video_frame.emit(config_id, data, seq)
