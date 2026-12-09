# -*- coding: utf-8 -*-
"""验证 setting.ini 加载状态与备份恢复（批次 6）。

覆盖：损坏文件不写盘并标记 INVALID；有效 .bak 自动恢复；正常保存生成 .bak。
全部离线。
"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

from backend.core.setting_model import Setting, SettingLoadState  # noqa: E402


def _logger() -> logging.Logger:
    logger = logging.getLogger("verify_settings_load_safety")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    return logger


class SettingsLoadSafetyTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "setting.ini"

    def test_broken_setting_is_invalid_and_not_overwritten(self):
        self.path.write_text("[助手设置\n坏文件", encoding="utf-8")
        before = self.path.read_text(encoding="utf-8")
        setting = Setting(_logger(), self.path)
        self.assertIs(setting.load_state, SettingLoadState.INVALID)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before,
                         "INVALID 时不能把默认设置写回损坏文件")
        self.assertFalse(setting.save_to_file(), "INVALID 状态应拒绝写盘")

    def test_broken_setting_recovers_from_backup(self):
        self.path.write_text("[助手设置\n坏文件", encoding="utf-8")
        backup = self.path.with_name(self.path.name + ".bak")
        backup.write_text("[助手设置]\nOCR子进程 = off\n", encoding="utf-8")
        setting = Setting(_logger(), self.path)
        self.assertIs(setting.load_state, SettingLoadState.RECOVERED)
        self.assertEqual(setting.get("助手设置", "OCR子进程"), "off")
        self.assertTrue(backup.is_file(), "好备份不能被损坏主文件覆盖")
        # 恢复后主文件应可重新解析
        from backend.core.setting_model import Setting as _Setting
        again = _Setting(_logger(), self.path)
        self.assertIs(again.load_state, SettingLoadState.OK)

    def test_valid_setting_save_creates_backup(self):
        self.path.write_text("[助手设置]\nOCR子进程 = off\n", encoding="utf-8")
        setting = Setting(_logger(), self.path)
        self.assertIn(setting.load_state,
                      (SettingLoadState.OK, SettingLoadState.RECOVERED))
        setting.set("助手设置", "OCR子进程", "on")
        backup = self.path.with_name(self.path.name + ".bak")
        self.assertTrue(backup.is_file(), "正常保存前应保留上一份有效设置")
        self.assertIn("OCR子进程", backup.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
