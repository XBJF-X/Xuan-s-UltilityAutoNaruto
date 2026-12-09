# -*- coding: utf-8 -*-
"""批 2A 回归：launcher 优雅关闭（2026-12 审阅 A5）。"""
from __future__ import annotations

import io
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class ShutdownTokenTest(unittest.TestCase):
    def test_token_requires_env_and_match(self):
        from backend import main

        with patch.dict(os.environ, {"XUAN_SHUTDOWN_TOKEN": "abc"}, clear=False):
            self.assertTrue(main._shutdown_token_ok("abc"))
            self.assertFalse(main._shutdown_token_ok(""))
            self.assertFalse(main._shutdown_token_ok("xyz"))
        with patch.dict(os.environ, {"XUAN_SHUTDOWN_TOKEN": ""}, clear=False):
            self.assertFalse(main._shutdown_token_ok(""))

    def test_graceful_exit_uses_injected_callback(self):
        from backend import main

        calls = []
        old = getattr(main.app.state, "shutdown_callback", None)
        main.app.state.shutdown_callback = lambda: calls.append(1)
        try:
            main._request_graceful_exit()
            self.assertTrue(main.app.state.shutdown_requested)
            self.assertEqual(calls, [1])
        finally:
            main.app.state.shutdown_callback = old
            main.app.state.shutdown_requested = False


class LauncherGracefulStopTest(unittest.TestCase):
    def test_stop_requests_endpoint_then_waits(self):
        import launcher

        class _Proc:
            def __init__(self):
                self.waited = False

            def poll(self):
                return None

            def wait(self, timeout=None):
                self.waited = True
                return 0

        class _Log(io.StringIO):
            pass

        proc = _Proc()
        sent = []

        class _Resp:
            status_code = 200

        def fake_post(url, json=None, timeout=None):
            sent.append((url, json))
            return _Resp()

        with patch("requests.post", fake_post):
            launcher._graceful_stop_backend(proc, 4199, "tok", _Log(), timeout=1.0)
        self.assertEqual(sent[0][0], "http://127.0.0.1:4199/api/admin/shutdown")
        self.assertEqual(sent[0][1], {"token": "tok"})
        self.assertTrue(proc.waited)


if __name__ == "__main__":
    unittest.main(verbosity=2)
