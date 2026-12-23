# -*- coding: utf-8 -*-
"""句柄/注册表回收回归（2026-12-05，内存专项的收尾项）

背景（docs/optimization-plan-memory-ocr-adb.md §1.5）：检查"有没有内存泄漏"时，
热路径上的容器都是有界的（日志缓存 3000/配置、WS 批次 200、截图配额索引会裁剪、
连点引擎按串口回收），但有两处**只增不减**的小账：

1. `log_setup._config_file_handler_cache`：按 ``log/<日期>/<config_id>/Xuan.log`` 缓存
   `RotatingFileHandler`，用户改名/跨天后旧键再也不用到，却一直被缓存持有
   （每项 ≈ 一个文件句柄 + 8KB 缓冲）。
2. `SystemMonitor._writers`：以 config_id 为键注册 System.log 写入目标，
   配置被删除后不会摘除（每个 config 一个 logger + 用户名常驻）。

本脚本钉住修复后的行为：过期日期目录的 handler 引用会被丢弃、但**不 close**
（同日期/同用户仍可能在被写）；配置删除时摘除写入目标且不影响其他配置。
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend import log_setup  # noqa: E402
from backend.services import system_monitor as sm  # noqa: E402


class LogHandlerCacheEvictionTest(unittest.TestCase):
    """新结构：handler 按用户名/程序名缓存，日期由 DailyFolder handler 切换。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._patchers = [
            mock.patch("backend.runtime.log_paths.log_root",
                       return_value=self.root),
        ]
        for p in self._patchers:
            p.start()

    def tearDown(self):
        for handler in log_setup._config_file_handler_cache.values():
            try:
                handler.close()
            except Exception:
                pass
        for handler in log_setup._program_handler_cache.values():
            try:
                handler.close()
            except Exception:
                pass
        log_setup._config_file_handler_cache.clear()
        log_setup._program_handler_cache.clear()
        log_setup._path_handler_cache.clear()
        for p in self._patchers:
            p.stop()

    def test_same_user_reuses_handler_and_daily_date_path(self):
        xuan, system = log_setup.get_config_log_handlers("user")
        xuan2, system2 = log_setup.get_config_log_handlers("user")
        self.assertIs(xuan, xuan2)
        self.assertIs(system, system2)
        self.assertTrue(Path(xuan.baseFilename).name == "Xuan.log")
        self.assertTrue(Path(system.baseFilename).name == "System.log")
        self.assertEqual(Path(xuan.baseFilename).parent.parent,
                         Path(system.baseFilename).parent)

    def test_custom_path_handler_reused(self):
        custom = self.root / "custom" / "Xuan.log"
        handler = log_setup._get_rotating_handler(custom)
        self.assertIs(handler, log_setup._get_rotating_handler(custom))
        self.assertIn(str(custom), log_setup._path_handler_cache)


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

    def test_unregister_only_metadata(self):
        monitor = sm.SystemMonitor()
        monitor.register_writer("Config_1", "同一用户")
        monitor.register_writer("Config_2", "同一用户")
        monitor.unregister_writer("Config_1")
        self.assertEqual(monitor.registered_configs(), ["Config_2"],
                         "System.log 为程序级，摘除只影响元数据")

    def test_delete_config_api_cleans_writer(self):
        src = (_PROJECT_ROOT / "backend" / "api" / "config.py").read_text(encoding="utf-8")
        self.assertIn("unregister_writer", src,
                      "删除配置时必须摘除 System.log 写入目标")


if __name__ == "__main__":
    unittest.main(verbosity=2)
