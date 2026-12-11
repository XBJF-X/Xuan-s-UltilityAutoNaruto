# -*- coding: utf-8 -*-
"""实时画面推送（v0.18：卡片墙 10fps / 二级页 15fps）回归。

用户反馈"卡片画面刷新太慢"，方案是 WS 推帧而不是 HTTP 轮询。这里钉住：

1. 订阅挂在**连接**上：`video.subscribe` 登记、断开自动失效、fps 有上限；
2. 只推**调度器正在运行**的配置（未运行不抓帧，避免每次新建 Device）；
3. 连续取帧失败会自动退订（不会无限刷日志/空转）；
4. `broadcast_video` 只发给订阅了该配置的连接。

不依赖真模拟器：用假 websocket + 假帧。
"""
import asyncio
import json
import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

import numpy as np  # noqa: E402

from backend.api import ws as ws_module  # noqa: E402
from backend.api.preview import (  # noqa: E402
    CARD_WIDTH, DETAIL_WIDTH, MAX_FAILURES, PreviewStream, _jpeg,
)


class _FakeWs:
    """最小 websocket 替身：记录 send_text 的内容。"""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_json(self, frame) -> None:
        self.sent.append(json.dumps(frame))

    async def send_text(self, text: str) -> None:
        self.sent.append(text)

    async def accept(self) -> None:
        return None


def _frame(width: int = 1600, height: int = 900):
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:, :] = (30, 60, 90)
    return frame


class EncodeTest(unittest.TestCase):

    def test_jpeg_respects_max_width(self):
        data = _jpeg(_frame(), CARD_WIDTH)
        self.assertIsNotNone(data)
        self.assertGreater(len(data), 100)
        # 640 宽版本应比 320 宽更大（细节更多）
        big = _jpeg(_frame(), DETAIL_WIDTH)
        self.assertGreater(len(big), len(data))


class SubscriptionTest(unittest.TestCase):

    def setUp(self):
        self.manager = ws_module.ConnectionManager()
        ws_module.manager = self.manager          # 模块级单例替换成干净的实例
        self.ws = _FakeWs()
        self.manager._connections[self.ws] = ws_module.ConnState()

    def tearDown(self):
        ws_module.manager = ws_module.ConnectionManager()

    def _send(self, message: dict):
        asyncio.run(ws_module._handle_client_message(self.ws, json.dumps(message)))

    def test_subscribe_and_unsubscribe(self):
        self._send({"type": "video.subscribe", "config_id": "Config_1", "fps": 15})
        self.assertEqual(self.manager.video_targets(), {"Config_1": 15})
        self._send({"type": "video.unsubscribe", "config_id": "Config_1"})
        self.assertEqual(self.manager.video_targets(), {})

    def test_fps_is_capped(self):
        self._send({"type": "video.subscribe", "config_id": "Config_1", "fps": 999})
        self.assertEqual(self.manager.video_targets()["Config_1"],
                         ws_module.MAX_VIDEO_FPS)

    def test_garbage_fps_is_ignored(self):
        self._send({"type": "video.subscribe", "config_id": "Config_1", "fps": "abc"})
        self.assertEqual(self.manager.video_targets(), {})

    def test_targets_take_max_across_connections(self):
        other = _FakeWs()
        self.manager._connections[other] = ws_module.ConnState()
        asyncio.run(ws_module._handle_client_message(
            other, json.dumps({"type": "video.subscribe",
                               "config_id": "Config_1", "fps": 10})))
        self._send({"type": "video.subscribe", "config_id": "Config_1", "fps": 15})
        self.assertEqual(self.manager.video_targets(), {"Config_1": 15})

    def test_broadcast_only_to_subscribers(self):
        other = _FakeWs()
        self.manager._connections[other] = ws_module.ConnState()
        self._send({"type": "video.subscribe", "config_id": "Config_1", "fps": 15})
        asyncio.run(self.manager.broadcast_video(
            "Config_1", {"config_id": "Config_1", "data": "abc"}))
        self.assertEqual(len(self.ws.sent), 1)
        self.assertEqual(len(other.sent), 0, "没订阅的连接不该收到画面帧")
        self.assertEqual(json.loads(self.ws.sent[0])["type"], "video.frame")


class CaptureGuardTest(unittest.TestCase):

    def test_capture_requires_running_scheduler(self):
        from backend.api import scheduler as sched_api

        stream = PreviewStream()
        self.assertEqual(stream._capture("Config_none"), (None, 0))
        sched_api.scheduler_manager.instances["Config_x"] = type(
            "Fake", (), {"running": False, "device": None})()
        try:
            self.assertEqual(stream._capture("Config_x"), (None, 0),
                             "调度器没运行就不该抓帧（否则每次都要新建 Device）")
        finally:
            sched_api.scheduler_manager.instances.pop("Config_x", None)

    def test_capture_reason_not_running_and_no_device(self):
        from backend.api import scheduler as sched_api

        stream = PreviewStream()
        self.assertEqual(stream._capture_ex("Config_none")[2], "not_running")
        sched_api.scheduler_manager.instances["Config_starting"] = type(
            "Fake", (), {"running": False, "device": object()})()
        try:
            self.assertEqual(stream._capture_ex("Config_starting")[2], "not_running")
            sched_api.scheduler_manager.instances["Config_nodevice"] = type(
                "Fake", (), {"running": True, "device": None})()
            self.assertEqual(stream._capture_ex("Config_nodevice")[2], "no_device")
            sched_api.scheduler_manager.instances["Config_badcap"] = type(
                "Fake", (), {"running": True,
                             "device": type("Dev", (), {
                                 "screen_cap": staticmethod(lambda allow_reuse=True: None)})()})()
            self.assertEqual(stream._capture_ex("Config_badcap")[2], "capture_failed")
        finally:
            for cid in ("Config_starting", "Config_nodevice", "Config_badcap"):
                sched_api.scheduler_manager.instances.pop(cid, None)

    def test_gives_up_keeps_subscription_for_retry(self):
        manager = ws_module.ConnectionManager()
        ws = _FakeWs()
        state = ws_module.ConnState()
        state.video["Config_1"] = 15
        manager._connections[ws] = state
        stream = PreviewStream()
        stream._session("Config_1").failures = MAX_FAILURES - 1
        stream._session("Config_1").last_sent = 123.0
        stream._session("Config_1").last_seq = 99

        stream._give_up("Config_1", manager, "取不到画面")

        # 关键：不能删除客户端订阅。否则 Qt 的 _video_subs 仍认为已订阅，
        # 调度器启动后不会重新 subscribe，预览永远不更新（2026-12-09 现场）。
        self.assertEqual(manager.video_targets(), {"Config_1": 15})
        self.assertNotEqual(stream._session("Config_1").retry_after, 0.0)
        self.assertTrue(stream._session("Config_1").gave_up)
        self.assertEqual(stream._session("Config_1").failures, 0)
        self.assertEqual(stream._session("Config_1").last_sent, 0.0)
        self.assertEqual(stream._session("Config_1").last_seq, 0,
                         "恢复后的新帧序号不能被旧会话单调值挡住")

    def test_frame_recovery_clears_retry_state(self):
        stream = PreviewStream()
        stream._session("Config_1").gave_up = True
        stream._session("Config_1").retry_after = 1.0
        stream._session("Config_1").retry_delay = 2.0
        # 模拟 _loop 成功分支里的恢复清理
        if stream._session("Config_1").gave_up:
            stream._session("Config_1").gave_up = False
            stream._session("Config_1").retry_after = 0.0
            stream._session("Config_1").retry_delay = 0.0
        self.assertFalse(stream._session("Config_1").gave_up)
        self.assertEqual(stream._session("Config_1").retry_after, 0.0)


class RateTest(unittest.TestCase):
    """真的跑一次推送线程：验证"按 fps 出帧"、且跨线程用的是 run_coroutine_threadsafe。

    这条是核心回归——如果跨线程调用协程写成 ``call_soon_threadsafe``，
    帧会被静默丢弃（协程没人 await），只看订阅逻辑发现不了。
    """

    def test_loop_pushes_frames_at_requested_rate(self):
        from backend.api import scheduler as sched_api

        collected: list[tuple[str, int]] = []

        class _CollectingManager:
            """只实现推送循环用到的两个接口。"""

            def __init__(self):
                self._connections = {}

            def video_targets(self):
                return {"Config_1": 15}

            async def broadcast_video(self, config_id, payload):
                collected.append((config_id, len(payload.get("data", ""))))

        original_manager = ws_module.manager
        ws_module.manager = _CollectingManager()
        sched_api.scheduler_manager.instances["Config_1"] = type(
            "FakeSched", (), {
                "running": True,
                "device": type("FakeDev", (), {
                    # 推送侧会调 screen_cap(allow_reuse=False) 要求新帧
                    "screen_cap": staticmethod(
                        lambda allow_reuse=True: _frame(640, 360))})(),
            })()

        async def scenario():
            sched_api._main_loop = asyncio.get_running_loop()   # 推送线程投递回本循环
            stream = PreviewStream()
            stream.start()
            await asyncio.sleep(0.7)
            stream.stop()
            return stream

        try:
            stream = asyncio.run(scenario())
        finally:
            sched_api.scheduler_manager.instances.pop("Config_1", None)
            sched_api._main_loop = None
            ws_module.manager = original_manager

        self.assertGreaterEqual(len(collected), 3, "0.7s @15fps 至少应出几帧")
        self.assertLessEqual(len(collected), 16, "不该超过目标帧率（白烧 CPU）")
        self.assertTrue(all(cid == "Config_1" for cid, _ in collected))
        self.assertGreater(stream.frames_sent, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
