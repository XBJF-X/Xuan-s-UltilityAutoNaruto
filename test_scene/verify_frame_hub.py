# -*- coding: utf-8 -*-
"""帧中枢（FrameHub）回归：识别与实时画面共用同一次截图。

背景（用户第 1 条反馈）：实时画面偶尔"闪回一帧"。根因有两条：
1. 推送线程和识别线程各截一次图，两条流时序错开 → 旧帧盖新帧；
2. UI 侧还混着 1fps 的 HTTP 缩略图，迟到的旧帧会把 WS 新帧覆盖。

用户给的方案：30ms 内复用同一次截图。这里钉住该窗口、序号单调与跨配置隔离。
"""
from _factories import bare_new
import sys
import time
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.core.frame_hub import REUSE_WINDOW, FrameHub  # noqa: E402


class FrameHubTest(unittest.TestCase):

    def setUp(self):
        self.hub = FrameHub()

    def test_reuse_within_window(self):
        frame = object()
        entry = self.hub.publish("Config_1", frame)
        self.assertIsNotNone(entry)
        hit = self.hub.take("Config_1")
        self.assertIsNotNone(hit, "30ms 内必须能复用")
        self.assertIs(hit.frame, frame)
        self.assertEqual(hit.seq, entry.seq)

    def test_no_reuse_after_window(self):
        self.hub.publish("Config_1", object())
        time.sleep(REUSE_WINDOW + 0.02)
        self.assertIsNone(self.hub.take("Config_1"), "超过 30ms 就必须重新截图")

    def test_seq_is_monotonic(self):
        seqs = [self.hub.publish("Config_1", object()).seq for _ in range(5)]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(set(seqs)), 5, "同一配置 seq 必须严格递增")

    def test_configs_are_isolated(self):
        self.hub.publish("Config_1", "a")
        self.hub.publish("Config_2", "b")
        self.assertEqual(self.hub.take("Config_1").frame, "a")
        self.assertEqual(self.hub.take("Config_2").frame, "b")
        self.hub.clear("Config_1")
        self.assertIsNone(self.hub.latest("Config_1"))
        self.assertIsNotNone(self.hub.latest("Config_2"))

    def test_latest_respects_max_age(self):
        self.hub.publish("Config_1", object())
        self.assertIsNotNone(self.hub.latest("Config_1", max_age=1.0))
        time.sleep(0.05)
        self.assertIsNone(self.hub.latest("Config_1", max_age=0.01))

    def test_publish_rejects_empty(self):
        self.assertIsNone(self.hub.publish("", object()))
        self.assertIsNone(self.hub.publish("Config_1", None))


class DeviceReuseTest(unittest.TestCase):
    """`Device.screen_cap()` 在 30ms 内不得重复调用 screencap。"""

    def setUp(self):
        # 全局单例在用例间会串帧（上一个用例刚 publish 过），必须清掉
        from backend.core.frame_hub import frame_hub

        frame_hub.clear()

    def _device(self, calls: list):
        from backend.core.legacy.Device import Device

        class _Screen:
            ready = True

            def screencap(self):
                calls.append(1)
                return object()

        device = bare_new(Device)
        device.config_id = "Config_hub_test"
        device.screen_manager = _Screen()
        device.frame_sink = None
        import logging
        device.logger = logging.getLogger("verify_frame_hub")
        return device

    def test_second_call_reuses_frame(self):
        calls: list = []
        device = self._device(calls)
        first = device.screen_cap()
        second = device.screen_cap()
        self.assertEqual(len(calls), 1, "30ms 内第二次取帧不该再截图")
        self.assertIs(first, second)

    def test_allow_reuse_false_always_captures(self):
        calls: list = []
        device = self._device(calls)
        device.screen_cap()
        device.screen_cap(allow_reuse=False)
        self.assertEqual(len(calls), 2, "推送要新画面时必须真截")

    def test_no_screen_manager_returns_none(self):
        from backend.core.legacy.Device import Device

        device = bare_new(Device)
        device.config_id = "Config_x"
        device.screen_manager = None
        self.assertIsNone(device.screen_cap())


if __name__ == "__main__":
    unittest.main(verbosity=2)
