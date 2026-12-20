# -*- coding: utf-8 -*-
"""中文配置名启停接口 Location 响应头回归。

现场：配置名含中文（如 Config_4_副本）时，POST /api/scheduler/start|stop
把未编码的 config_id 直接放进 Location 头，Starlette 用 latin-1 编码响应头失败
→ HTTP 500；而调度器实际已受理启动，客户端状态错位。
修复：Location 中的 config_id 使用 urllib.parse.quote(safe="")。
"""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.api import scheduler as api  # noqa: E402
from backend.services.scheduler_service import StartOutcome  # noqa: E402

_CN_ID = "Config_4_副本"
_CN_LOCATION = "/api/scheduler/status/Config_4_%E5%89%AF%E6%9C%AC"


class NonAsciiConfigIdLocationHeaderTest(unittest.TestCase):
    """用假 manager，不启动真实调度器/设备。"""

    def test_start_chinese_config_id_returns_encoded_location(self):
        with mock.patch.object(
                api.scheduler_manager, "start_scheduler",
                return_value=StartOutcome(ok=True)):
            resp = asyncio.run(api.start_scheduler(_CN_ID))
        self.assertEqual(resp.status_code, 202)
        location = resp.headers["location"]
        self.assertEqual(location, _CN_LOCATION,
                         "Location 必须 URL 编码，不能把中文直接写进 HTTP 头")
        location.encode("latin-1")  # 原实现会在这里抛 UnicodeEncodeError
        # 完整走一次 ASGI send，确保响应不会再因响应头编码在中间件里变 500
        sent = []

        async def _send(message):
            sent.append(message)

        async def _run():
            await resp({"type": "http"}, None, _send)

        asyncio.run(_run())
        self.assertEqual(sent[0]["type"], "http.response.start")
        self.assertEqual(sent[0]["status"], 202)
        raw_headers = {k.lower(): v for k, v in sent[0]["headers"]}
        self.assertIn(b"location", raw_headers)
        self.assertEqual(raw_headers[b"location"], _CN_LOCATION.encode("ascii"))

    def test_stop_chinese_config_id_returns_encoded_location(self):
        with mock.patch.object(api, "peek_scheduler", return_value=object()), \
                mock.patch.object(
                    api.scheduler_manager, "stop_scheduler",
                    return_value=StartOutcome(ok=True)):
            resp = asyncio.run(api.stop_scheduler(_CN_ID))
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.headers["location"], _CN_LOCATION)
        resp.headers["location"].encode("latin-1")

    def test_ascii_config_id_location_unchanged(self):
        with mock.patch.object(
                api.scheduler_manager, "start_scheduler",
                return_value=StartOutcome(ok=True)):
            resp = asyncio.run(api.start_scheduler("Config_1"))
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.headers["location"],
                         "/api/scheduler/status/Config_1",
                         "ASCII 配置名的 Location 不应被 quote 改变")


if __name__ == "__main__":
    unittest.main(verbosity=2)
