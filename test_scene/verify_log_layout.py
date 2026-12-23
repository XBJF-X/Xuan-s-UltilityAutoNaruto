# -*- coding: utf-8 -*-
"""日志新结构回归（v0.20）：日期根目录 + 程序级日志 + config_id 目录 + 旧结构清理。

覆盖：
1. log/<日期>/Main|System|launcher|backend + log/<日期>/<config_id>/Xuan.log 与
   screenshot/<任务>|用户截图（第一类截图）；
2. System.log 程序级唯一（不再按配置创建）；
3. [MEM] 写程序级 System.log；
4. 旧结构不读取，并在清理时删除；过期日期目录中的 screenshot 随 log 一并清理；
5. 反馈选项每个日期带 tasks（当天截图任务可勾选），打包路径正确。
"""
from __future__ import annotations

import logging
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import log_setup  # noqa: E402
from backend.runtime import log_paths  # noqa: E402
from backend.runtime import memory_probe as mp  # noqa: E402
from backend.services import feedback_service as fs  # noqa: E402
from backend.services import system_monitor as sm  # noqa: E402

DATE = "2026-10-22"


class _CaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record.getMessage())


class LogPathsTest(unittest.TestCase):
    def test_paths_match_new_layout(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(log_paths, "log_root",
                                  return_value=Path(td) / "log"):
            self.assertEqual(log_paths.program_log_path("Main.log", DATE),
                             Path(td) / "log" / DATE / "Main.log")
            self.assertEqual(log_paths.user_log_path("Config_1", DATE),
                             Path(td) / "log" / DATE / "Config_1" / "Xuan.log")
            self.assertEqual(log_paths.task_screenshot_dir("Config_1", "任务A", DATE),
                             Path(td) / "log" / DATE / "Config_1" / "screenshot" / "任务A")
            self.assertEqual(log_paths.user_screenshot_dir("Config_1", DATE),
                             Path(td) / "log" / DATE / "Config_1" / "screenshot" / "用户截图")


class ProgramLogHandlerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def tearDown(self):
        for handler in log_setup._config_file_handler_cache.values():
            handler.close()
        for handler in log_setup._program_handler_cache.values():
            handler.close()
        log_setup._config_file_handler_cache.clear()
        log_setup._program_handler_cache.clear()

    def test_xuan_user_file_and_program_system_file_are_separate(self):
        with mock.patch.object(log_paths, "log_root",
                               return_value=Path(self._tmp.name) / "log"):
            xuan, system = log_setup.get_config_log_handlers("验证用户")
            xuan_log = logging.getLogger("verify.layout.xuan")
            xuan_log.setLevel(logging.DEBUG)
            xuan_log.propagate = False
            xuan_log.addHandler(xuan)
            try:
                xuan_log.info("hello")
            finally:
                xuan_log.removeHandler(xuan)
            system_log = logging.getLogger("verify.layout.system")
            system_log.setLevel(logging.DEBUG)
            system_log.propagate = False
            system_log.addHandler(system)
            try:
                system_log.info("system")
            finally:
                system_log.removeHandler(system)
            xuan_path = Path(xuan.baseFilename)
            system_path = Path(system.baseFilename)
            self.assertEqual(xuan_path.name, "Xuan.log")
            self.assertRegex(xuan_path.parent.parent.name, r"^\d{4}-\d{2}-\d{2}$")
            self.assertEqual(system_path.name, "System.log")
            self.assertEqual(system_path.parent, xuan_path.parent.parent)
            self.assertTrue(xuan_path.exists())
            self.assertTrue(system_path.exists())


class SystemMonitorProgramLevelTest(unittest.TestCase):
    def test_emit_uses_one_program_handler(self):
        monitor = sm.SystemMonitor()
        monitor.register_writer("Config_1", "user1")
        handler = _CaptureHandler()
        with mock.patch.object(sm, "get_program_file_handler",
                               return_value=handler):
            monitor._emit("tag=periodic hello")
        self.assertEqual(handler.records, ["tag=periodic hello"])
        self.assertIn(handler, monitor._system_logger.handlers)
        self.assertFalse(monitor._system_logger.propagate,
                         "程序级 System.log 不进入 Main.log/日志面板")

    def test_memory_phase_writes_program_system_log(self):
        handler = _CaptureHandler()
        with mock.patch("backend.log_setup.get_program_file_handler",
                        return_value=handler):
            mp.MemoryProbe().mark("test:phase",
                                  logger_=logging.getLogger("should-not-use"))
        self.assertTrue(any("[MEM] phase=test:phase" in m
                            for m in handler.records), handler.records)
        logger = logging.getLogger("SystemMonitor.Memory")
        logger.removeHandler(handler)


class LegacyCleanupTest(unittest.TestCase):
    def test_old_layout_is_deleted_and_new_kept(self):
        import backend.main as main_module

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "log"
            old_user = root / "旧用户" / "2024-01-01"
            (old_user / "screenshot" / "任务A").mkdir(parents=True)
            (old_user / "Xuan.log").write_text("old", encoding="utf-8")
            (old_user / "screenshot" / "任务A" / "a.png").write_bytes(b"png")
            old_day = root / "2024-01-02" / "Config_1"
            (old_day / "screenshot" / "任务A").mkdir(parents=True)
            (old_day / "Xuan.log").write_text("old-log", encoding="utf-8")
            (old_day / "screenshot" / "任务A" / "old.png").write_bytes(b"png")
            (root / "Main.log").write_text("old main", encoding="utf-8")
            (root / "launcher.log").write_text("old launcher", encoding="utf-8")
            (root / "backend.log").write_text("old backend", encoding="utf-8")

            today = log_paths.today_str()
            keep_dir = root / today / "Config_1"
            (keep_dir / "screenshot" / "任务A").mkdir(parents=True)
            (keep_dir / "Xuan.log").write_text("new", encoding="utf-8")
            (keep_dir / "screenshot" / "任务A" / "keep.png").write_bytes(b"png")
            (root / today / "Main.log").write_text("new main", encoding="utf-8")

            with mock.patch.object(log_paths, "log_root", return_value=root):
                main_module._clean_old_logs()

            self.assertFalse((root / "旧用户").exists())
            self.assertFalse((root / "2024-01-02").exists(),
                             "过期日期目录应连同第一类截图一起清理")
            self.assertFalse((root / "Main.log").exists())
            self.assertFalse((root / "launcher.log").exists())
            self.assertFalse((root / "backend.log").exists())
            self.assertTrue((root / today / "Main.log").exists())
            self.assertTrue((root / today / "Config_1" / "Xuan.log").exists())
            self.assertTrue(
                (root / today / "Config_1" / "screenshot" / "任务A" / "keep.png").exists())


class FeedbackNewLayoutTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.log_root = self.root / "log"
        date_root = self.log_root / DATE
        user = date_root / "Config_1"
        user.mkdir(parents=True)
        (user / "Xuan.log").write_text("xuan\n", encoding="utf-8")
        self.screens_root = self.root / "data" / "screenshots"
        self.screens_root.mkdir(parents=True)
        shot_user = user / "screenshot"
        (shot_user / "任务A").mkdir(parents=True)
        (shot_user / "任务A" / "a.png").write_bytes(b"png")
        (shot_user / "用户截图").mkdir()
        (shot_user / "用户截图" / "u.png").write_bytes(b"png")
        power_dir = self.root / "screen_shot" / "验证用户" / "战力截图"
        power_dir.mkdir(parents=True)
        (power_dir / "power.png").write_bytes(b"power")
        (date_root / "Main.log").write_text("main\n", encoding="utf-8")
        (date_root / "System.log").write_text("sys\n", encoding="utf-8")
        (date_root / "launcher.log").write_text("launcher\n", encoding="utf-8")
        (date_root / "backend.log").write_text("backend\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_collect_options_has_tasks_for_each_date(self):
        with mock.patch("backend.runtime.app_paths.log_root",
                        return_value=self.log_root), \
                mock.patch("backend.runtime.app_paths.screenshots_root",
                           return_value=self.screens_root), \
                mock.patch.object(fs, "_config_username", return_value="验证用户"), \
                mock.patch.object(fs, "_flush_logs", lambda: None):
            data = fs.collect_options("Config_1")
        self.assertTrue(data["ok"], data)
        self.assertEqual(len(data["dates"]), 1)
        item = data["dates"][0]
        self.assertEqual(item["date"], DATE)
        self.assertIn("任务A", item["tasks"],
                      "每个日期必须带 tasks，否则前端没有可勾选项")
        self.assertIn("任务A", data["screenshots"][DATE])
        self.assertEqual(data["tasks"] if "tasks" in data else item["tasks"],
                          ["任务A"], "用户截图不是任务，不应列为反馈任务选项")
        self.assertNotIn("战力截图", item["tasks"],
                         "每日分享战力截图不在反馈截图任务范围内")

    def test_package_uses_new_paths(self):
        save_dir = self.root / "out"
        with mock.patch("backend.runtime.app_paths.log_root",
                        return_value=self.log_root), \
                mock.patch("backend.runtime.app_paths.screenshots_root",
                           return_value=self.screens_root), \
                mock.patch.object(fs, "_config_username", return_value="验证用户"), \
                mock.patch.object(fs, "_flush_logs", lambda: None):
            fs.run_package("Config_1", DATE, ["任务A"], str(save_dir),
                           include_system_log=True)
        self.assertEqual(fs.FEEDBACK_STATUS.get("error"), "",
                         fs.FEEDBACK_STATUS)
        zip_path = save_dir / "XuanFeedBook_验证用户_20261022.zip"
        self.assertTrue(zip_path.exists(), fs.FEEDBACK_STATUS)
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
        self.assertIn("Main.log", names)
        self.assertIn("System.log", names)
        self.assertIn("Config_1/Xuan.log", names)
        self.assertIn("Config_1/screenshot/任务A/a.png", names)
        self.assertFalse(any("用户截图" in n for n in names),
                         "用户手动截图不参与反馈打包")
        self.assertFalse(any("战力截图" in n for n in names),
                         "每日分享战力截图不参与反馈打包")


class FeedbackLegacyScreenshotsTest(unittest.TestCase):
    """旧 v0.18–v0.20 screenshots/<date>/<config_id>/ 历史截图保持只读可打包。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.log_root = self.root / "log"
        date_root = self.log_root / DATE
        user = date_root / "Config_1"
        user.mkdir(parents=True)
        (user / "Xuan.log").write_text("xuan\n", encoding="utf-8")
        self.screens_root = self.root / "screenshots"
        old_task = self.screens_root / DATE / "Config_1" / "旧任务"
        old_task.mkdir(parents=True)
        (old_task / "old.png").write_bytes(b"old")

    def tearDown(self):
        self._tmp.cleanup()

    def test_legacy_screenshot_still_listed_and_packaged(self):
        save_dir = self.root / "out"
        with mock.patch("backend.runtime.app_paths.log_root",
                        return_value=self.log_root), \
                mock.patch("backend.runtime.app_paths.screenshots_root",
                           return_value=self.screens_root), \
                mock.patch.object(fs, "_config_username", return_value="验证用户"), \
                mock.patch.object(fs, "_flush_logs", lambda: None):
            opts = fs.collect_options("Config_1")
            self.assertIn("旧任务", opts["screenshots"][DATE])
            fs.run_package("Config_1", DATE, ["旧任务"], str(save_dir))
        zip_path = save_dir / "XuanFeedBook_验证用户_20261022.zip"
        self.assertTrue(zip_path.exists(), fs.FEEDBACK_STATUS)
        with zipfile.ZipFile(zip_path) as zf:
            self.assertIn("Config_1/screenshot/旧任务/old.png", zf.namelist())


if __name__ == "__main__":
    unittest.main(verbosity=2)
