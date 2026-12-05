# -*- coding: utf-8 -*-
"""v0.18.2 日志限流回归（纯离线）。

覆盖：
1. 首条立即输出，窗口内重复被压住；
2. 窗口到期后输出一条带"重复 N 次"的补记，并重新计时；
3. 不同 key 互不影响；
4. 线程安全 + key 表有上限（不会自己变成泄漏）；
5. 真实场景：模拟"战斗循环每秒 5 条"→ 60s 内从 300 条降到 ~6 条。
"""
import logging
import sys
import threading
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.runtime import log_throttle as lt  # noqa: E402


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def _logger(name):
    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for h in list(logger.handlers):
        logger.removeHandler(h)
    capture = _Capture()
    logger.addHandler(capture)
    return logger, capture


class ThrottleTest(unittest.TestCase):
    def setUp(self):
        lt.reset_for_tests()

    def test_first_emitted_then_suppressed(self):
        logger, cap = _logger("t.throttle.basic")
        self.assertTrue(lt.log_throttled(logger, logging.DEBUG, "k", "msg", window=60))
        for _ in range(50):
            self.assertFalse(lt.log_throttled(logger, logging.DEBUG, "k", "msg", window=60))
        self.assertEqual(len(cap.messages), 1, "窗口内只应输出 1 条")

    def test_window_expiry_emits_summary_with_count(self):
        logger, cap = _logger("t.throttle.summary")
        lt.log_throttled(logger, logging.DEBUG, "k2", "msg", window=0.05)
        for _ in range(9):
            lt.log_throttled(logger, logging.DEBUG, "k2", "msg", window=0.05)
        import time
        time.sleep(0.08)
        self.assertTrue(lt.log_throttled(logger, logging.DEBUG, "k2", "msg", window=0.05))
        self.assertEqual(len(cap.messages), 2)
        self.assertIn("重复 9 次", cap.messages[-1])

    def test_keys_are_independent(self):
        logger, cap = _logger("t.throttle.keys")
        self.assertTrue(lt.log_throttled(logger, logging.DEBUG, "a", "A", window=60))
        self.assertTrue(lt.log_throttled(logger, logging.DEBUG, "b", "B", window=60))
        self.assertFalse(lt.log_throttled(logger, logging.DEBUG, "a", "A", window=60))
        self.assertEqual(cap.messages, ["A", "B"])

    def test_key_table_bounded(self):
        logger, _cap = _logger("t.throttle.cap")
        for i in range(lt.MAX_KEYS + 200):
            lt.log_throttled(logger, logging.DEBUG, "k%d" % i, "m", window=60)
        self.assertLessEqual(lt.active_keys(), lt.MAX_KEYS, "key 表必须有上限（否则自己成为泄漏）")

    def test_thread_safe_smoke(self):
        logger, cap = _logger("t.throttle.threads")

        def worker():
            for _ in range(200):
                lt.log_throttled(logger, logging.DEBUG, "same", "m", window=60)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(cap.messages), 1, "并发下也只应输出 1 条")

    def test_battle_loop_volume_drops(self):
        """模拟战斗循环：每秒 5 条、跑 60 秒 → 应只剩个位数条数。"""
        logger, cap = _logger("t.throttle.battle")
        keys = ["transition:X", "scene:决斗场-战斗中", "clicker:already-running",
                "clicker:stopped", "scene:决斗场-匹配中"]
        for _second in range(60):
            for key in keys:
                lt.log_throttled(logger, logging.DEBUG, key, "line " + key, window=10)
        self.assertLessEqual(len(cap.messages), 5 * 7 + 5,
                             f"60s×5 条应压到个位数级别，实际 {len(cap.messages)}")
        self.assertGreaterEqual(len(cap.messages), 5, "每个 key 至少保留一条")


if __name__ == "__main__":
    unittest.main(verbosity=2)
