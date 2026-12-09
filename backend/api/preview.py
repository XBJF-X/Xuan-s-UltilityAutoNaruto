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


class PreviewStream:
    """按订阅推送实时画面（进程级单例）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._capture_locks: dict[str, threading.Lock] = {}
        self._failures: dict[str, int] = {}
        self._last_sent: dict[str, float] = {}
        #: 每个配置"已经推出去的帧序号"，用于单调保护（绝不推更旧的帧）
        self._last_seq: dict[str, int] = {}
        #: 暂时取不到帧的配置：退避到期时间 / 当前退避间隔 / 已打过日志
        self._retry_after: dict[str, float] = {}
        self._retry_delay: dict[str, float] = {}
        self._gave_up: set[str] = set()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        #: 统计（运维/测试用）
        self.frames_sent = 0
        self.frames_skipped = 0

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
    def _capture(config_id: str):
        """取一帧：优先用帧中枢里**刚截过**的那一帧（识别线程刚截完就是同一帧），
        否则自己截一次（``allow_reuse=False``：推送必须是新画面，不复用旧帧）。

        返回 ``(frame, seq)``；拿不到返回 ``(None, 0)``。
        """
        try:
            from backend.api.scheduler import peek_scheduler
            from backend.core.frame_hub import frame_hub

            sched = peek_scheduler(config_id)
            if sched is None or not getattr(sched, "running", False):
                return None, 0
            device = getattr(sched, "device", None)
            if device is None:
                return None, 0
            # 1) 帧中枢兜底：30ms 内别人刚截过 → 直接用，seq 也一致
            hit = frame_hub.take(config_id)
            if hit is not None:
                return hit.frame, hit.seq
            # 2) 自己截（必须新帧，否则画面会停在同一个 seq 上）
            frame = device.screen_cap(allow_reuse=False)
            entry = frame_hub.latest(config_id, max_age=0.5)
            return frame, (entry.seq if entry is not None else 0)
        except Exception as e:
            logger.debug("实时画面取帧失败(%s): %s", config_id, e)
            return None, 0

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
                # 没人看：清掉失败/退避状态，睡眠打拍（不抓帧 = 零开销）
                self._failures.clear()
                self._retry_after.clear()
                self._retry_delay.clear()
                self._gave_up.clear()
                self._stop.wait(0.2)
                continue
            now = time.time()
            for config_id, fps in targets.items():
                # 暂时取不到帧（调度器启动中/设备重连）：保持订阅，退避后继续试。
                if now < self._retry_after.get(config_id, 0.0):
                    continue
                fps = max(1, min(int(fps or 10), 20))
                interval = 1.0 / fps
                if now - self._last_sent.get(config_id, 0.0) < interval:
                    continue
                lock = self._lock_for(config_id)
                if not lock.acquire(blocking=False):
                    self.frames_skipped += 1        # 上一帧还没取完，跳过
                    continue
                try:
                    frame, seq = self._capture(config_id)
                finally:
                    lock.release()
                if frame is None:
                    failures = self._failures.get(config_id, 0) + 1
                    self._failures[config_id] = failures
                    if failures >= MAX_FAILURES:
                        self._give_up(config_id, manager, "取不到画面（模拟器未连接？）")
                    continue
                self._failures[config_id] = 0
                # 从退避/放弃状态恢复：帧序号归零防止新会话 seq 被旧单调值拒绝
                if config_id in self._gave_up:
                    self._gave_up.discard(config_id)
                    self._retry_after.pop(config_id, None)
                    self._retry_delay.pop(config_id, None)
                    logger.info("实时画面恢复（%s）", config_id)
                # 单调保护：绝不把比已发过的更旧的帧推出去（否则 UI 会"闪回一帧"）
                if seq and seq <= self._last_seq.get(config_id, 0):
                    self.frames_skipped += 1
                    continue
                width = DETAIL_WIDTH if fps >= 15 else CARD_WIDTH
                data = _jpeg(frame, width)
                if data is None:
                    continue
                self._last_sent[config_id] = time.time()
                if seq:
                    self._last_seq[config_id] = seq
                payload = {
                    "config_id": config_id,
                    "fps": fps,
                    "seq": seq,
                    "ts": int(self._last_sent[config_id] * 1000),
                    "data": base64.b64encode(data).decode("ascii"),
                }
                loop = _get_main_loop_or_none()
                if loop is None:
                    continue
                try:
                    # 必须 run_coroutine_threadsafe：manager.broadcast_video 是协程，
                    # call_soon_threadsafe 只会造出一个没人 await 的 coroutine。
                    asyncio.run_coroutine_threadsafe(
                        manager.broadcast_video(config_id, payload), loop)
                except RuntimeError as e:
                    logger.debug("投递画面帧失败（事件循环已关闭）: %s", e)
                    return
                self.frames_sent += 1
            self._stop.wait(TICK)

    def _give_up(self, config_id: str, manager, reason: str) -> None:
        """连续失败：保留客户端订阅，进入退避重试。

        2026-12-09 现场：调度器启动期间取不到画面，旧实现把 ``state.video`` 删除；
        但 Qt 客户端 ``_video_subs`` 仍认为已订阅，状态变 running 后不会重新发
        ``video.subscribe``，于是「调度器已在跑任务但预览永远不更新」。
        现在只退避、不删订阅；新会话帧序号归零，避免旧单调值把恢复后的帧全部丢弃。
        """
        if config_id not in self._gave_up:
            logger.info("实时画面暂不可用（%s）：%s，保持订阅并退避重试",
                        config_id, reason)
            self._gave_up.add(config_id)
        prev = float(self._retry_delay.get(config_id, 0.0) or 0.0)
        delay = (PREVIEW_RETRY_BASE if prev <= 0
                 else min(PREVIEW_RETRY_MAX, max(PREVIEW_RETRY_BASE, prev * 2)))
        self._retry_delay[config_id] = delay
        self._retry_after[config_id] = time.time() + delay
        self._failures.pop(config_id, None)
        self._last_sent.pop(config_id, None)
        # 调度器重启后 frame_hub 序号可能从头开始：清零避免单调保护永久丢帧
        self._last_seq[config_id] = 0


#: 进程级单例
preview_stream = PreviewStream()


__all__ = ["PreviewStream", "preview_stream", "CARD_WIDTH", "DETAIL_WIDTH",
           "MAX_FAILURES", "PREVIEW_RETRY_BASE", "PREVIEW_RETRY_MAX"]
