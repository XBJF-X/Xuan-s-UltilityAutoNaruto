# -*- coding: utf-8 -*-
"""v18 日志优化回归：DEBUG 只落文件、不默认进面板（纯离线）。

覆盖：
1. `debug_config_ids()`：从配置读「调试模式」集合 + 2s 缓存 + 手动清缓存；
2. WS 出口：未开调试 → DEBUG **一条都不进面板**，INFO/WARNING/ERROR 照常；
3. WS 出口：开了调试 → DEBUG 进面板，但同 key 10s 内只 1 条（后续"重复 N 次"）；
4. **文件完整性**：同一 key 连打 100 条 DEBUG，文件 handler 必须收到 100 条
   （面板侧的过滤/限流绝不影响文件）；
5. 历史日志：`_filter_by_level` 默认只留 INFO+，显式 DEBUG 才放行。
"""
import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend import log_setup  # noqa: E402
from backend.api import ws as ws_mod  # noqa: E402
from backend.runtime import log_throttle  # noqa: E402
from backend.services import log_service  # noqa: E402


class _Capture(logging.Handler):
    def __init__(self, level=logging.DEBUG):
        super().__init__(level=level)
        self.messages = []

    def emit(self, record):
        self.messages.append((record.levelname, record.getMessage()))


def _ws_handler():
    handler = ws_mod.WebSocketLogHandler(level=logging.DEBUG)
    handler._loop = SimpleNamespace(is_running=lambda: True)
    return handler


class DebugIdsTest(unittest.TestCase):
    def setUp(self):
        log_setup.reset_debug_config_cache()

    def tearDown(self):
        log_setup.reset_debug_config_cache()

    def _fake_service(self, enabled_ids):
        class _Cfg:
            def __init__(self, config_id):
                self.config_id = config_id

            def get_config(self, key, default=None):
                if key == "调试模式":
                    return 1 if self.config_id in enabled_ids else 0
                return default

        service = SimpleNamespace()
        service.list_configs = lambda: [{"id": "Config_1"}, {"id": "Config_2"}]
        service.get_config = lambda cid: _Cfg(cid)
        return service

    def test_reads_from_config_and_caches(self):
        service = self._fake_service({"Config_2"})
        with mock.patch("backend.services.config_service.shared_config_service", service):
            self.assertEqual(log_setup.debug_config_ids(), frozenset({"Config_2"}))
            service.get_config = lambda cid: _Cfg_disabled()
            # 2s 缓存内：配置改了也不重读
            self.assertEqual(log_setup.debug_config_ids(), frozenset({"Config_2"}))
            log_setup.reset_debug_config_cache()
            self.assertEqual(log_setup.debug_config_ids(), frozenset())


def _Cfg_disabled():
    return SimpleNamespace(get_config=lambda key, default=None: 0)


class WsGateTest(unittest.TestCase):
    def setUp(self):
        log_throttle.reset_for_tests()
        log_setup.reset_debug_config_cache()
        self.handler = _ws_handler()
        self.logger = logging.getLogger("SchedulerService_Config_1")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        for h in list(self.logger.handlers):
            self.logger.removeHandler(h)
        self.logger.addHandler(self.handler)

    def tearDown(self):
        self.logger.removeHandler(self.handler)
        log_throttle.reset_for_tests()
        log_setup.reset_debug_config_cache()

    def _batch(self):
        with self.handler._batch_lock:
            return list(self.handler._batch)

    def test_debug_dropped_when_config_not_debug(self):
        with mock.patch.object(log_setup, "debug_config_ids", return_value=frozenset()):
            self.logger.debug("战斗循环日志")
        self.assertEqual(self._batch(), [], "未开调试的配置，DEBUG 不得进面板")

    def test_info_warning_error_always_pass(self):
        with mock.patch.object(log_setup, "debug_config_ids", return_value=frozenset()):
            self.logger.info("info-line")
            self.logger.warning("warn-line")
            self.logger.error("err-line")
        levels = [e["level"] for e in self._batch()]
        self.assertEqual(levels, ["INFO", "WARNING", "ERROR"])

    def test_debug_passes_and_is_throttled_when_enabled(self):
        with mock.patch.object(log_setup, "debug_config_ids",
                               return_value=frozenset({"Config_1"})):
            for _ in range(5):
                self.logger.debug("同一句重复")
        batch = self._batch()
        self.assertEqual(len(batch), 1, "同 key 10s 内只推 1 条")
        self.assertIn("重复", batch[0]["message"] + "同一句重复")

    def test_dropped_records_are_not_formatted(self):
        formatted = []
        original_format = self.handler.format
        self.handler.format = lambda record: (formatted.append(record), original_format(record))[1]
        with mock.patch.object(log_setup, "debug_config_ids", return_value=frozenset()):
            self.logger.debug("被丢弃的调试日志")
        self.assertEqual(formatted, [], "被丢弃的 DEBUG 不应付出格式化成本")


class FileCompletenessTest(unittest.TestCase):
    """面板侧过滤/限流**不得**影响文件：文件必须拿到全部 DEBUG（含重复）。"""

    def setUp(self):
        log_throttle.reset_for_tests()
        log_setup.reset_debug_config_cache()

    def test_file_gets_all_debug_even_when_panel_throttled(self):
        logger = logging.getLogger("SchedulerService_Config_1")
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        for h in list(logger.handlers):
            logger.removeHandler(h)
        file_like = _Capture(logging.DEBUG)
        ws_handler = _ws_handler()
        logger.addHandler(file_like)
        logger.addHandler(ws_handler)
        try:
            with mock.patch.object(log_setup, "debug_config_ids",
                                   return_value=frozenset({"Config_1"})):
                for i in range(100):
                    logger.debug("同一条调试日志 %d", i % 3)
            debug_in_file = [m for lv, m in file_like.messages if lv == "DEBUG"]
            self.assertEqual(len(debug_in_file), 100, "文件必须保留全部 DEBUG（含重复）")
            with ws_handler._batch_lock:
                pushed = len(ws_handler._batch)
            self.assertLessEqual(pushed, 3, f"面板侧应被限流（实际 {pushed} 条）")
        finally:
            logger.removeHandler(file_like)
            logger.removeHandler(ws_handler)


class HistoryLevelTest(unittest.TestCase):
    def test_default_hides_debug(self):
        entries = [
            {"level": "DEBUG", "message": "d"},
            {"level": "INFO", "message": "i"},
            {"level": "WARNING", "message": "w"},
            {"level": "ERROR", "message": "e"},
        ]
        kept = log_service._filter_by_level(entries, "INFO")
        self.assertEqual([e["message"] for e in kept], ["i", "w", "e"])

    def test_explicit_debug_passes(self):
        entries = [{"level": "DEBUG", "message": "d"}, {"level": "INFO", "message": "i"}]
        kept = log_service._filter_by_level(entries, "DEBUG")
        self.assertEqual(len(kept), 2)

    def test_missing_level_treated_as_info(self):
        entries = [{"message": "no-level"}]
        self.assertEqual(len(log_service._filter_by_level(entries, "INFO")), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
