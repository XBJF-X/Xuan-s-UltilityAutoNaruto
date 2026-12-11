# -*- coding: utf-8 -*-
"""停止完成事件正式 API 回归（SchedulerService.wait_stop_done）。"""
from __future__ import annotations
from _factories import bare_new

import logging
import os
import sys
import threading
import unittest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

from backend.services.scheduler_service import SchedulerService  # noqa: E402


def _bare_service() -> SchedulerService:
    """绕过 __init__ 构造只带停止事件字段的最小实例。"""
    svc = bare_new(SchedulerService)
    svc._lock = threading.RLock()
    svc.logger = logging.getLogger("verify.stop_done")
    svc._framework_stop_reason = ""
    svc._stop_done_event = threading.Event()
    svc._stop_done_error = ""
    svc._reset_stop_done()
    return svc


class StopDoneEventTest(unittest.TestCase):
    def test_wait_blocks_until_stop_done_and_returns_true(self):
        svc = _bare_service()
        result = {}

        def waiter():
            result["ok"] = svc.wait_stop_done()

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        self.assertTrue(thread.is_alive(), "stop 未完成前 wait_stop_done 必须阻塞")
        svc._mark_stop_done("")
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertTrue(result.get("ok"))

    def test_stop_error_wakes_waiter_and_returns_false(self):
        svc = _bare_service()
        result = {}
        thread = threading.Thread(
            target=lambda: result.update(ok=svc.wait_stop_done()), daemon=True)
        thread.start()
        svc._mark_stop_done("release failed")
        thread.join(timeout=2)
        self.assertFalse(result.get("ok"))

    def test_request_stop_clears_previous_done_event(self):
        svc = _bare_service()
        svc._mark_stop_done("")
        self.assertTrue(svc._stop_done_event.is_set())
        svc.request_stop("测试停止")
        self.assertFalse(svc._stop_done_event.is_set(),
                         "新一轮停止请求必须清零完成事件")
        self.assertEqual(svc._framework_stop_reason, "测试停止")
        svc._mark_stop_done("")
        self.assertTrue(svc.wait_stop_done())

    def test_stop_marks_done_after_cleanup(self):
        """源码防回退：stop() 必须在收尾处 set 事件，不能只靠 request_stop。"""
        import inspect

        from backend.services.scheduler.stop_sequence import StopSequence
        src = inspect.getsource(StopSequence._finish)
        self.assertIn("_mark_stop_done", src)

    def test_no_event_fallback_uses_running_for_old_stub(self):
        svc = bare_new(SchedulerService)
        svc._running_compat = False
        self.assertTrue(svc.wait_stop_done())
        svc._running_compat = True
        self.assertFalse(svc.wait_stop_done())


if __name__ == "__main__":
    logging.basicConfig(level=logging.CRITICAL)
    unittest.main(verbosity=2)
