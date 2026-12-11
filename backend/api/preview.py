# -*- coding: utf-8 -*-
"""实时画面推送（v0.18：卡片墙 10fps / 二级页 15fps）。

## 为什么不用 HTTP 轮询

``GET /device/{id}/thumbnail`` 每次都要过 ASGI + 线程池 + single-flight 闸门，
15fps × N 张卡片就是每秒几十次请求，接口开销比编码本身还大；而且 HTTP 轮询的
最短间隔受 ``frame_cache.min_interval``（0.7s）限制，天生到不了 15fps。

## 设计

* 客户端用 WS 消息订阅：``{"type":"video.subscribe","config_id":"Config_1","fps":15}``，
  退订 ``video.unsubscribe``；**订阅挂在连接上**，连接断开即自动失效；
* **只推调度器正在运行的配置**：此时 device 已存在，``screen_cap()`` 是
  LD/MuMu DLL 的内存拷贝（实测 2~6ms），不需要新建任何连接；
  未启动的配置仍走原来的 1fps 缩略图轮询（卡片封面本来就是静态占位）；
* 一个后台线程按 30Hz 打拍，每个订阅按自己的 fps 取样；同一配置**非阻塞**取帧锁，
  拿不到就跳过这一帧（绝不排队堆积）；
* 帧压成 JPEG（卡片 320 宽 / 二级页 640 宽）后 base64 塞进
  ``{"type":"video.frame","config_id":..,"data":..,"fps":..,"ts":..}``。

## 并发假设

``screen_cap()`` 会在识别循环之外被调用（识别循环另有自己的节拍）。这里用
**每配置一把非阻塞锁**保证本模块自身不并发截图；与识别循环的重叠窗口仍然存在，
但 LD/MuMu 的 cap 只是读内部缓冲（不改变会话状态），实测无异常。若某配置连续
取帧失败，会自动退订并向客户端发 ``video.stopped``，不会无限刷错误日志。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import threading
import time
from collections.abc import MutableMapping
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: 打拍间隔（秒）：30Hz 调度精度足够做出 10/15fps，又不至于空转太多
TICK = 1.0 / 30.0
#: 卡片与二级页的编码宽度
CARD_WIDTH = 320
DETAIL_WIDTH = 640
JPEG_QUALITY = 60
#: 连续失败多少次后进入页面重试退避
MAX_FAILURES = 6
#: 预览暂时取不到帧时的重试退避（秒）：不删除客户端订阅，调度器启动完成后自动恢复
PREVIEW_RETRY_BASE = 1.0
PREVIEW_RETRY_MAX = 5.0


def _jpeg(frame, max_width: int) -> bytes | None:
    """帧 → JPEG 字节（宽度上限 max_width）。"""
    try:
        import cv2

        height, width = frame.shape[:2]
        if width > max_width:
            scale = max_width / float(width)
            frame = cv2.resize(frame, (max_width, max(1, int(round(height * scale)))),
                               interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", frame,
                               [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])
        if not ok:
            return None
        return buf.tobytes()
    except Exception as e:
        logger.debug("实时画面编码失败: %s", e)
        return None


@dataclass
class PreviewSession:
    """单个配置的实时画面会话（v0.19：每配置一个状态对象，不再 6 个并行字典）。"""

    failures: int = 0
    last_sent: float = 0.0
    last_seq: int = 0
    retry_after: float = 0.0
    retry_delay: float = 0.0
    gave_up: bool = False


class _SessionFieldView(MutableMapping):
    """把 PreviewStream._sessions 的一个字段暴露成旧 dict/set 视图（兼容测试）。"""

    def __init__(self, stream: "PreviewStream", field: str, default) -> None:
        self._stream = stream
        self._field = field
        self._default = default

    def _session(self, config_id, create=True):
        return self._stream._session(str(config_id), create=create)

    def __getitem__(self, config_id):
        sess = self._session(config_id, create=False)
        if sess is None:
            return self._default
        return getattr(sess, self._field)

    def __setitem__(self, config_id, value):
        setattr(self._session(config_id), self._field, value)

    def __delitem__(self, config_id):
        sess = self._session(config_id, create=False)
        if sess is None:
            raise KeyError(config_id)
        setattr(sess, self._field, self._default)

    def __iter__(self):
        for cid, sess in list(self._stream._sessions.items()):
            if getattr(sess, self._field) != self._default:
                yield cid

    def __len__(self):
        return sum(1 for _ in self)

    def __contains__(self, config_id):
        sess = self._session(config_id, create=False)
        return sess is not None and getattr(sess, self._field) != self._default

    def get(self, config_id, default=None):
        sess = self._session(config_id, create=False)
        if sess is None:
            return default
        return getattr(sess, self._field)

    def pop(self, config_id, default=None):
        sess = self._session(config_id, create=False)
        if sess is None:
            return default
        value = getattr(sess, self._field)
        setattr(sess, self._field, self._default)
        return value

    def clear(self):
        for sess in list(self._stream._sessions.values()):
            setattr(sess, self._field, self._default)

    # set 风格（_gave_up）
    def add(self, config_id):
        self[config_id] = True

    def discard(self, config_id):
        sess = self._session(config_id, create=False)
        if sess is not None:
            setattr(sess, self._field, self._default)

    def remove(self, config_id):
        if config_id not in self:
            raise KeyError(config_id)
        self.discard(config_id)


class PreviewStream:
    """按订阅推送实时画面（进程级单例；每配置一个 PreviewSession）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._capture_locks: dict[str, threading.Lock] = {}
        self._sessions: dict[str, PreviewSession] = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        #: 统计（运维/测试用）
        self.frames_sent = 0
        self.frames_skipped = 0

    # ---------------- 兼容视图（旧测试/外部直接读字段） ----------------
    @property
    def _failures(self):
        return _SessionFieldView(self, "failures", 0)

    @property
    def _last_sent(self):
        return _SessionFieldView(self, "last_sent", 0.0)

    @property
    def _last_seq(self):
        return _SessionFieldView(self, "last_seq", 0)

    @property
    def _retry_after(self):
        return _SessionFieldView(self, "retry_after", 0.0)

    @property
    def _retry_delay(self):
        return _SessionFieldView(self, "retry_delay", 0.0)

    @property
    def _gave_up(self):
        return _SessionFieldView(self, "gave_up", False)

    def _session(self, config_id: str, *, create: bool = True) -> PreviewSession | None:
        cid = str(config_id or "")
        with self._lock:
            session = self._sessions.get(cid)
            if session is None and create:
                session = PreviewSession()
                self._sessions[cid] = session
            return session

    def _clear_sessions(self) -> None:
        with self._lock:
            self._sessions.clear()

    # ---------------- 生命周期 ----------------
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="preview-stream", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)
        self._thread = None

    # ---------------- 取帧 ----------------
    @staticmethod
    def _capture_ex(config_id: str) -> tuple:
        """取一帧并返回原因：``(frame, seq, reason)``。

        reason:
        * ``not_running``：调度器未运行（启动中/已停止）——不是取帧失败，不应退避；
        * ``no_device``：调度器已运行但 device 还没建好——同样不应退避；
        * ``capture_failed``：真正截图失败（设备/连接异常）——才累计失败。
        """
        try:
            from backend.core.frame_hub import frame_hub
            from backend.services.scheduler_manager import get_scheduler_manager

            sched = get_scheduler_manager().peek(config_id)
            if sched is None or not getattr(sched, "running", False):
                return None, 0, "not_running"
            device = getattr(sched, "device", None)
            if device is None:
                return None, 0, "no_device"
            hit = frame_hub.take(config_id)
            if hit is not None:
                return hit.frame, hit.seq, ""
            frame = device.screen_cap(allow_reuse=False)
            if frame is None:
                return None, 0, "capture_failed"
            entry = frame_hub.latest(config_id, max_age=0.5)
            return frame, (entry.seq if entry is not None else 0), ""
        except Exception as e:
            logger.debug("实时画面取帧失败(%s): %s", config_id, e)
            return None, 0, "capture_failed"

    @staticmethod
    def _capture(config_id: str):
        """兼容旧调用：返回 ``(frame, seq)``。"""
        frame, seq, _reason = PreviewStream._capture_ex(config_id)
        return frame, seq

    def _lock_for(self, config_id: str) -> threading.Lock:
        with self._lock:
            return self._capture_locks.setdefault(config_id, threading.Lock())

    # ---------------- 主循环 ----------------
    def _loop(self) -> None:
        from backend.api.scheduler import _get_main_loop_or_none
        from backend.api.ws import manager

        while not self._stop.is_set():
            targets = manager.video_targets()
            if not targets:
                self._clear_sessions()
                self._stop.wait(0.2)
                continue
            now = time.time()
            for config_id, fps in targets.items():
                session = self._session(config_id)
                if now < session.retry_after:
                    continue
                fps = max(1, min(int(fps or 10), 20))
                interval = 1.0 / fps
                if now - session.last_sent < interval:
                    continue
                lock = self._lock_for(config_id)
                if not lock.acquire(blocking=False):
                    self.frames_skipped += 1
                    continue
                try:
                    frame, seq, reason = self._capture_ex(config_id)
                finally:
                    lock.release()
                if frame is None:
                    # not_running / no_device 是“状态未就绪”，不是取帧失败：
                    # 不累计 failures、不进入退避，等调度器状态/设备就绪后自然恢复。
                    if reason in ("not_running", "no_device"):
                        session.failures = 0
                        continue
                    session.failures += 1
                    if session.failures >= MAX_FAILURES:
                        self._give_up(config_id, manager, "取不到画面（模拟器未连接？）")
                    continue
                session.failures = 0
                if session.gave_up:
                    session.gave_up = False
                    session.retry_after = 0.0
                    session.retry_delay = 0.0
                    logger.info("实时画面恢复（%s）", config_id)
                if seq and seq <= session.last_seq:
                    self.frames_skipped += 1
                    continue
                width = DETAIL_WIDTH if fps >= 15 else CARD_WIDTH
                data = _jpeg(frame, width)
                if data is None:
                    continue
                session.last_sent = time.time()
                if seq:
                    session.last_seq = seq
                payload = {
                    "config_id": config_id,
                    "fps": fps,
                    "seq": seq,
                    "ts": int(session.last_sent * 1000),
                    "data": base64.b64encode(data).decode("ascii"),
                }
                loop = _get_main_loop_or_none()
                if loop is None:
                    continue
                try:
                    asyncio.run_coroutine_threadsafe(
                        manager.broadcast_video(config_id, payload), loop)
                except RuntimeError as e:
                    logger.debug("投递画面帧失败（事件循环已关闭）: %s", e)
                    return
                self.frames_sent += 1
            self._stop.wait(TICK)

    def _give_up(self, config_id: str, manager, reason: str) -> None:
        """连续失败：保留客户端订阅，进入退避重试（会话状态只改一个对象）。"""
        session = self._session(config_id)
        if not session.gave_up:
            logger.info("实时画面暂不可用（%s）：%s，保持订阅并退避重试",
                        config_id, reason)
            session.gave_up = True
        prev = float(session.retry_delay or 0.0)
        delay = (PREVIEW_RETRY_BASE if prev <= 0
                 else min(PREVIEW_RETRY_MAX, max(PREVIEW_RETRY_BASE, prev * 2)))
        session.retry_delay = delay
        session.retry_after = time.time() + delay
        session.failures = 0
        session.last_sent = 0.0
        # 调度器重启后 frame_hub 序号可能从头开始：清零避免单调保护永久丢帧
        session.last_seq = 0


#: 进程级单例
preview_stream = PreviewStream()


__all__ = ["PreviewStream", "preview_stream", "CARD_WIDTH", "DETAIL_WIDTH",
           "MAX_FAILURES", "PREVIEW_RETRY_BASE", "PREVIEW_RETRY_MAX"]
