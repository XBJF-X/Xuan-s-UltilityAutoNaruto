# -*- coding: utf-8 -*-
"""批 2A 回归：launcher 优雅关闭（2026-12 审阅 A5）。"""
from __future__ import annotations

import io
import os
import sys
import tempfile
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


class BackendTokenInjectionTest(unittest.TestCase):
    def test_start_backend_injects_shutdown_token_env(self):
        import launcher

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            with patch.object(launcher, "find_available_port", return_value=4199), \
                    patch.object(launcher.subprocess, "Popen") as popen, \
                    patch("builtins.open", return_value=io.StringIO()):
                launcher.start_backend(str(base), "python", "", str(base / "log"),
                                       shutdown_token="tok-123")
            env = popen.call_args.kwargs["env"]
            self.assertEqual(env.get("XUAN_SHUTDOWN_TOKEN"), "tok-123",
                             "token 没注入后端子进程，/api/admin/shutdown 必 403")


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

    def test_rejected_shutdown_still_falls_back_to_wait_and_terminate(self):
        import launcher

        class _Proc:
            def __init__(self):
                self.waited = 0
                self.terminated = False

            def poll(self):
                return None

            def wait(self, timeout=None):
                self.waited += 1
                if self.waited == 1:
                    raise launcher.subprocess.TimeoutExpired("proc", timeout)
                return 0

            def terminate(self):
                self.terminated = True

        class _Resp:
            status_code = 403
            text = '{"detail":"关闭令牌无效"}'

        proc = _Proc()
        with patch("requests.post", return_value=_Resp()):
            launcher._graceful_stop_backend(proc, 4199, "bad", io.StringIO(), timeout=0.1)
        self.assertTrue(proc.terminated)


if __name__ == "__main__":
    unittest.main(verbosity=2)
