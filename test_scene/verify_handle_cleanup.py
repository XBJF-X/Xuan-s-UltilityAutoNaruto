# -*- coding: utf-8 -*-
"""句柄/注册表回收回归（2026-12-05，内存专项的收尾项）

背景（docs/optimization-plan-memory-ocr-adb.md §1.5）：检查"有没有内存泄漏"时，
热路径上的容器都是有界的（日志缓存 3000/配置、WS 批次 200、截图配额索引会裁剪、
连点引擎按串口回收），但有两处**只增不减**的小账：

1. `log_setup._config_file_handler_cache`：按 ``log/<用户名>/<日期>/Xuan.log`` 缓存
   `RotatingFileHandler`，用户改名/跨天后旧键再也不用到，却一直被缓存持有
   （每项 ≈ 一个文件句柄 + 8KB 缓冲）。
2. `SystemMonitor._writers`：以 config_id 为键注册 System.log 写入目标，
   配置被删除后不会摘除（每个 config 一个 logger + 用户名常驻）。

本脚本钉住修复后的行为：过期日期目录的 handler 引用会被丢弃、但**不 close**
（同日期/同用户仍可能在被写）；配置删除时摘除写入目标且不影响其他配置。
"""
import logging
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend import log_setup  # noqa: E402
from backend.services import system_monitor as sm  # noqa: E402


class LogHandlerCacheEvictionTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._saved = dict(log_setup._config_file_handler_cache)
        log_setup._config_file_handler_cache.clear()
        self.addCleanup(self._restore)

    def _restore(self):
        for handler in log_setup._config_file_handler_cache.values():
            try:
                handler.close()
            except Exception:
                pass
        log_setup._config_file_handler_cache.clear()
        log_setup._config_file_handler_cache.update(self._saved)
        self._tmp.cleanup()

    def test_stale_date_dir_dropped_from_cache(self):
        old_dir = self.root / "user" / "2020-01-01"
        old_dir.mkdir(parents=True)
        old_handler = log_setup._get_rotating_handler(old_dir / "Xuan.log")
        self.assertIn(str(old_dir / "Xuan.log"), log_setup._config_file_handler_cache)

        today_dir = self.root / "user" / time.strftime("%Y-%m-%d")
        today_dir.mkdir(parents=True)
        log_setup._get_rotating_handler(today_dir / "Xuan.log")  # 触发一次清理

        keys = log_setup._config_file_handler_cache
        self.assertNotIn(str(old_dir / "Xuan.log"), keys,
                         "过期日期目录的 handler 引用必须被丢掉（否则句柄只增不减）")
        self.assertIn(str(today_dir / "Xuan.log"), keys,
                      "当天的 handler 不能被误清")
        # 只丢引用、不 close：handler 可能仍挂在某个在跑的 logger 上
        self.assertFalse(old_handler.stream.closed,
                         "清理只丢缓存引用，不得 close（可能仍挂在 logger 上）")
        old_handler.close()

    def test_recent_date_dir_kept(self):
        yesterday_dir = self.root / "user" / time.strftime("%Y-%m-%d")
        yesterday_dir.mkdir(parents=True)
        log_setup._get_rotating_handler(yesterday_dir / "Xuan.log")
        log_setup._get_rotating_handler(yesterday_dir / "System.log")
        self.assertEqual(len(log_setup._config_file_handler_cache), 2)
        self.assertGreaterEqual(log_setup._CONFIG_HANDLER_KEEP_DAYS, 3,
                                "保留窗口不应小于日志目录的 3 天保留策略")

    def test_non_date_dir_untouched(self):
        custom = self.root / "custom" / "Xuan.log"
        custom.parent.mkdir(parents=True)
        log_setup._get_rotating_handler(custom)
        log_setup._drop_stale_handler_refs_locked()
        self.assertIn(str(custom), log_setup._config_file_handler_cache,
                      "非日期目录（自定义路径/测试）不能被当成过期项清掉")


class SystemMonitorUnregisterTest(unittest.TestCase):

    def test_register_unregister(self):
        monitor = sm.SystemMonitor()
        monitor.register_writer("Config_1", "用户A")
        monitor.register_writer("Config_2", "用户B")
        self.assertEqual(monitor.registered_configs(), ["Config_1", "Config_2"])

        monitor.unregister_writer("Config_1")
        self.assertEqual(monitor.registered_configs(), ["Config_2"])

        # 幂等：重复摘除/摘除不存在的配置不抛异常
        monitor.unregister_writer("Config_1")
        monitor.unregister_writer("")
        self.assertEqual(monitor.registered_configs(), ["Config_2"])

    def test_unregister_keeps_other_configs_handlers(self):
        monitor = sm.SystemMonitor()
        monitor.register_writer("Config_1", "同一用户")
        monitor.register_writer("Config_2", "同一用户")
        logger_a = logging.getLogger("SystemMonitor.Config_1")
        logger_b = logging.getLogger("SystemMonitor.Config_2")
        handler = logging.StreamHandler()
        logger_a.addHandler(handler)
        logger_b.addHandler(handler)  # 同一用户的另一个配置共用同一 handler

        monitor.unregister_writer("Config_1")
        self.assertNotIn(handler, logger_a.handlers)
        self.assertIn(handler, logger_b.handlers,
                      "摘除一个配置不能影响共用同一 handler 的其他配置")
        self.assertFalse(handler.stream is None)
        logger_b.removeHandler(handler)
        handler.close()

    def test_delete_config_api_cleans_writer(self):
        src = (_PROJECT_ROOT / "backend" / "api" / "config.py").read_text(encoding="utf-8")
        self.assertIn("unregister_writer", src,
                      "删除配置时必须摘除 System.log 写入目标")


if __name__ == "__main__":
    unittest.main(verbosity=2)
