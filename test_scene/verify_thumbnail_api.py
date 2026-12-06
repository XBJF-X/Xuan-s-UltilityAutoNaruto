# -*- coding: utf-8 -*-
"""卡片墙后端能力回归：缩略图缓存 + 模拟器/游戏/一键启动（M3，全部离线）。

钉住四件事：

1. **缩略图不拖累识别**：无人看时 ``publish()`` 直接返回 None（零编码开销）；
   有人看时也按 ``min_interval`` 节流；帧被压到 ≤320 宽、JPEG 头正确。
2. **识别帧真的会喂进缓存**：``Device.screen_cap`` 里必须调用 ``frame_sink``，
   且调度器 ``_lazy_init`` 必须把 sink 挂到 ``frame_cache`` 上（源码级断言，防回退）。
3. **接口齐全**：thumbnail / emulator/start|stop / game/start / launch-chain(+status)
   都注册在 device 路由上。
4. **一键启动链的状态机**：正常路径 → ``phase=done, ok=True``；火影启动失败 →
   ``phase=error, ok=False`` 且带原因（后台线程不得吞异常）。
"""
import sys
import time
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

try:
    import numpy as np
    _HAS_NUMPY = True
except ImportError:  # pragma: no cover
    _HAS_NUMPY = False

try:
    import cv2  # noqa: F401
    _HAS_CV2 = True
except ImportError:  # pragma: no cover
    _HAS_CV2 = False


def _frame(width=1600, height=900):
    return np.zeros((height, width, 3), dtype=np.uint8)


@unittest.skipUnless(_HAS_NUMPY and _HAS_CV2, "缺少 numpy/cv2，跳过缩略图编码用例")
class FrameCacheTest(unittest.TestCase):

    def setUp(self):
        from backend.services.frame_cache import FrameCache

        self.cache = FrameCache(max_width=320, quality=60, max_age=5.0,
                                min_interval=10.0, demand_ttl=8.0)

    def test_publish_requires_demand(self):
        self.assertIsNone(self.cache.publish("Config_1", _frame()),
                          "没人看的时候必须直接跳过（否则识别循环白付编码成本）")

    def test_publish_encodes_small_jpeg(self):
        self.cache.request("Config_1")
        data = self.cache.publish("Config_1", _frame())
        self.assertIsNotNone(data)
        self.assertTrue(data.startswith(b"\xff\xd8"), "必须是 JPEG（FF D8 开头）")
        self.assertLess(len(data), 60 * 1024, "320 宽的 JPEG 应远小于 60KB")
        decoded = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertIsNotNone(decoded)
        self.assertLessEqual(decoded.shape[1], 320, "宽度应被压到 ≤320")
        self.assertAlmostEqual(decoded.shape[1] / decoded.shape[0], 16 / 9, places=1)

    def test_publish_throttled(self):
        self.cache.request("Config_1")
        first = self.cache.publish("Config_1", _frame())
        second = self.cache.publish("Config_1", _frame())
        self.assertIsNotNone(first)
        self.assertIsNone(second, "同一配置两次编码必须受 min_interval 节流")

    def test_encode_now_bypasses_throttle(self):
        self.cache.request("Config_1")
        self.assertIsNotNone(self.cache.publish("Config_1", _frame()))
        self.assertIsNotNone(self.cache.encode_now("Config_1", _frame()),
                             "接口兜底路径（encode_now）不受节流限制")

    def test_get_respects_max_age(self):
        self.cache.request("Config_1")
        self.cache.encode_now("Config_1", _frame())
        self.assertIsNotNone(self.cache.get("Config_1"))
        # time.time() 在同一微秒内可能返回相同值，先等一小段再判断过期
        time.sleep(0.02)
        self.assertIsNone(self.cache.get("Config_1", max_age=0.001),
                          "过期帧不该被当成实时画面")

    def test_clear_and_stats(self):
        self.cache.request("Config_1")
        self.cache.encode_now("Config_1", _frame())
        stats = self.cache.stats()
        self.assertGreaterEqual(stats["configs"], 1)
        self.assertGreater(stats["bytes"], 0)
        self.cache.clear("Config_1")
        self.assertIsNone(self.cache.get("Config_1"))
        self.assertEqual(self.cache.stats()["configs"], 0)


class WiringTest(unittest.TestCase):
    """源码级断言：识别帧 → 缓存的接线不能悄悄消失。"""

    def _read(self, rel: str) -> str:
        return (_PROJECT_ROOT / rel).read_text(encoding="utf-8")

    def test_device_screen_cap_calls_sink(self):
        src = self._read("backend/core/legacy/Device.py")
        self.assertIn("frame_sink", src)
        self.assertIn("sink(frame)", src,
                      "screen_cap 必须在截图成功后把帧交给 frame_sink")

    def test_scheduler_injects_sink(self):
        src = self._read("backend/services/scheduler_service.py")
        self.assertIn("frame_cache.publish", src,
                      "调度器必须把 frame_sink 挂到 frame_cache.publish 上")

    def test_thumbnail_route_registered(self):
        from backend.api import device as device_api

        paths = {getattr(r, "path", "") for r in device_api.router.routes}
        for path in ("/{config_id}/thumbnail",
                     "/{config_id}/emulator/start",
                     "/{config_id}/emulator/stop",
                     "/{config_id}/game/start",
                     "/{config_id}/launch-chain",
                     "/{config_id}/launch-chain/status"):
            with self.subTest(path=path):
                self.assertIn(path, paths, f"缺少路由 {path}")
        self.assertIn("image/jpeg", self._read("backend/api/device.py"),
                      "缩略图必须直接返回 JPEG（不要 base64 PNG）")


class LaunchChainTest(unittest.TestCase):
    """一键启动链状态机（不真起模拟器，全部打桩）。"""

    def setUp(self):
        from backend.api import device as device_api

        self.api = device_api
        self.api._LAUNCH_STATE.clear()
        self._orig = (device_api.get_adb_serials, device_api._with_device,
                      device_api._launch_game, device_api.config_service.get_config)

    def tearDown(self):
        (self.api.get_adb_serials, self.api._with_device,
         self.api._launch_game, self.api.config_service.get_config) = self._orig
        self.api._LAUNCH_STATE.clear()

    def _stub(self, serials, emulator_ok=True, game=(True, "ok")):
        class _Cfg:
            def get_config(self, key, default=None):
                return "127.0.0.1:5555" if key == "串口" else default

        self.api.get_adb_serials = lambda: list(serials)
        self.api._with_device = lambda cid, action: emulator_ok
        self.api._launch_game = lambda cfg: game
        self.api.config_service.get_config = lambda cid: _Cfg()

    def test_happy_path_skips_emulator_when_connected(self):
        self._stub(["127.0.0.1:5555"])
        self.api._run_launch_chain("Config_1")
        state = self.api._launch_snapshot("Config_1")
        self.assertEqual(state["phase"], "done")
        self.assertTrue(state["ok"])
        self.assertIn("火影", state["message"])

    def test_starts_emulator_when_disconnected(self):
        calls = {"emulator": 0}

        class _Cfg:
            def get_config(self, key, default=None):
                return "127.0.0.1:5555" if key == "串口" else default

        self.api.get_adb_serials = lambda: ["127.0.0.1:5555"]
        self.api._launch_game = lambda cfg: (True, "ok")
        self.api.config_service.get_config = lambda cid: _Cfg()

        def _with_device(cid, action):
            calls["emulator"] += 1
            return True

        self.api._with_device = _with_device
        # 第一次查询"无设备" → 触发启动模拟器；之后的轮询返回有设备
        seq = iter([[], ["127.0.0.1:5555"]] + [["127.0.0.1:5555"]] * 50)
        self.api.get_adb_serials = lambda: next(seq, ["127.0.0.1:5555"])
        self.api._run_launch_chain("Config_1")
        state = self.api._launch_snapshot("Config_1")
        self.assertEqual(state["phase"], "done")
        self.assertEqual(calls["emulator"], 1, "未连接时必须启动一次模拟器")

    def test_game_failure_reports_error(self):
        self._stub(["127.0.0.1:5555"], game=(False, "启动火影失败: 包名不存在"))
        self.api._run_launch_chain("Config_1")
        state = self.api._launch_snapshot("Config_1")
        self.assertEqual(state["phase"], "error")
        self.assertFalse(state["ok"])
        self.assertIn("包名不存在", state["message"])

    def test_emulator_failure_reports_error(self):
        self.api.get_adb_serials = lambda: []
        self.api._with_device = lambda cid, action: False
        self.api._launch_game = lambda cfg: (True, "ok")

        class _Cfg:
            def get_config(self, key, default=None):
                return "127.0.0.1:5555" if key == "串口" else default

        self.api.config_service.get_config = lambda cid: _Cfg()
        self.api._run_launch_chain("Config_1")
        state = self.api._launch_snapshot("Config_1")
        self.assertEqual(state["phase"], "error")
        self.assertIn("模拟器", state["message"])

    def test_status_defaults(self):
        state = self.api._launch_snapshot("Config_unknown")
        self.assertEqual(state["phase"], "idle")
        self.assertIsNone(state["ok"])


class ThrottleTimingTest(unittest.TestCase):
    def test_interval_respected_in_time(self):
        from backend.services.frame_cache import FrameCache

        cache = FrameCache(min_interval=0.3, demand_ttl=5.0)
        cache.request("C")
        self.assertIsNotNone(cache.publish("C", _frame(width=320, height=180)))
        self.assertIsNone(cache.publish("C", _frame(width=320, height=180)))
        time.sleep(0.35)
        self.assertIsNotNone(cache.publish("C", _frame(width=320, height=180)),
                             "过了节流间隔应能再次编码")


class SingleFlightTest(unittest.TestCase):
    """缩略图接口的 single-flight：慢截图时并发请求必须被挡掉。"""

    def test_single_flight(self):
        from backend.api.device import _SingleFlight

        guard = _SingleFlight()
        self.assertTrue(guard.acquire("C1"))
        self.assertFalse(guard.acquire("C1"), "同一配置不允许两个取画面在飞")
        self.assertTrue(guard.acquire("C2"), "不同配置互不影响")
        guard.release("C1")
        self.assertTrue(guard.acquire("C1"))
        self.assertEqual(guard.busy(), {"C1", "C2"})

    def test_route_uses_single_flight(self):
        src = (_PROJECT_ROOT / "backend/api/device.py").read_text(encoding="utf-8")
        self.assertIn("_thumb_flight.acquire", src)
        self.assertIn("正在取画面", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
