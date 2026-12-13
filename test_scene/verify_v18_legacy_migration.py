# -*- coding: utf-8 -*-
"""V18 旧配置迁移 / 旧文件清理回归。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.runtime.legacy_migration import (  # noqa: E402
    find_legacy_root, migrate_legacy_data,
)
from backend.runtime.legacy_cleanup import cleanup_legacy  # noqa: E402


class LegacyMigrationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        (self.root / "config").mkdir()
        (self.root / "setting.ini").write_text(
            "[助手设置]\n自动更新 = 1\n每日截图上限 = 42\n", encoding="utf-8")
        (self.root / "src").mkdir()
        (self.root / "src" / "DefaultSetting.ini").write_text(
            "[助手设置]\n自动更新 = 0\n新键 = 默认\n", encoding="utf-8")
        cfg = {"配置文件版本": "V3", "用户名": "老用户", "串口": "emulator-5554",
               "任务执行顺序": ["任务A"], "任务": {"任务A": {"启用": True}}}
        (self.root / "config" / "Config_1.json").write_text(
            json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    def test_migrates_config_and_setting_but_not_database(self):
        (self.root / "src" / "database.db").write_bytes(b"old-db")
        result = migrate_legacy_data(self.root)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["config_files"], 1)
        new_cfg = self.root / "data" / "config" / "Config_1.json"
        self.assertTrue(new_cfg.is_file())
        data = json.loads(new_cfg.read_text(encoding="utf-8"))
        self.assertEqual(data["用户名"], "老用户")
        self.assertEqual(data["任务执行顺序"], ["任务A"])
        setting = (self.root / "data" / "setting.ini").read_text(encoding="utf-8")
        self.assertIn("每日截图上限 = 42", setting)
        self.assertIn("新键 = 默认", setting)
        self.assertFalse((self.root / "data" / "database.db").exists(),
                         "旧 database 不应迁移")
        self.assertTrue((self.root / "data" / "migration" / "v17"
                         / "config" / "Config_1.json").is_file())

    def test_invalid_config_keeps_old_files_and_fails(self):
        (self.root / "config" / "Config_1.json").write_text("{bad", encoding="utf-8")
        result = migrate_legacy_data(self.root)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "failed")
        self.assertTrue((self.root / "config" / "Config_1.json").is_file())
        self.assertFalse((self.root / "data" / "config" / "Config_1.json").exists())

    def test_bak_fallback(self):
        (self.root / "config" / "Config_1.json").write_text("{bad", encoding="utf-8")
        (self.root / "config" / "Config_1.json.bak").write_text(
            json.dumps({"配置文件版本": "V3", "用户名": "备份用户"},
                       ensure_ascii=False), encoding="utf-8")
        result = migrate_legacy_data(self.root)
        self.assertTrue(result["ok"], result)
        data = json.loads((self.root / "data" / "config" / "Config_1.json")
                          .read_text(encoding="utf-8"))
        self.assertEqual(data["用户名"], "备份用户")

    def test_idempotent(self):
        self.assertTrue(migrate_legacy_data(self.root)["ok"])
        self.assertTrue(migrate_legacy_data(self.root)["ok"])
        self.assertTrue((self.root / "data" / "config" / "Config_1.json").is_file())

    def test_uses_v18_app_default_setting(self):
        app_slot = "app-18.0.0"
        default = self.root / "app" / "versions" / app_slot / "src" / "DefaultSetting.ini"
        default.parent.mkdir(parents=True)
        default.write_text("[助手设置]\n新V18开关 = 1\n每日截图上限 = 1\n", encoding="utf-8")
        (self.root / "state").mkdir()
        (self.root / "state" / "install.json").write_text(json.dumps({
            "schema": 1, "active": {"app": app_slot}
        }), encoding="utf-8")
        result = migrate_legacy_data(self.root)
        self.assertTrue(result["ok"], result)
        setting = (self.root / "data" / "setting.ini").read_text(encoding="utf-8")
        self.assertIn("新v18开关 = 1", setting)
        self.assertIn("每日截图上限 = 42", setting, "旧用户值必须覆盖默认值")

    def test_find_legacy_root_explicit(self):
        self.assertEqual(find_legacy_root(self.root, self.root), self.root.resolve())


class LegacyCleanupTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.outside = self.root.parent / (self.root.name + "_outside.txt")
        self.outside.write_text("do not delete", encoding="utf-8")
        self.addCleanup(lambda: self.outside.unlink(missing_ok=True))
        for name in ("backend", "ui", "bin", "src", "config", "log"):
            (self.root / name).mkdir()
            (self.root / name / "old.txt").write_text("old", encoding="utf-8")
        (self.root / "setting.ini").write_text("x", encoding="utf-8")
        (self.root / "version.json").write_text("{}", encoding="utf-8")
        (self.root / "_internal").mkdir()
        (self.root / "_internal" / "venv").mkdir()
        (self.root / "_internal" / "bootloader.dll").write_text("new", encoding="utf-8")
        (self.root / "unknown-user-file.txt").write_text("keep", encoding="utf-8")
        (self.root / "data").mkdir()
        (self.root / "data" / "settings.txt").write_text("new", encoding="utf-8")
        (self.root / "state").mkdir()

    def test_cleanup_allowlist_and_boundary(self):
        result = cleanup_legacy(self.root, self.root)
        self.assertTrue(result["ok"], result)
        for name in ("backend", "ui", "bin", "src", "config", "log",
                     "setting.ini", "version.json"):
            self.assertFalse((self.root / name).exists(), name)
        self.assertFalse((self.root / "_internal" / "venv").exists())
        self.assertTrue((self.root / "_internal" / "bootloader.dll").is_file(),
                        "V18 bootstrap 的 _internal 不能被清掉")
        self.assertTrue((self.root / "data" / "settings.txt").is_file(),
                        "V18 data 不能被清掉")
        self.assertTrue((self.root / "state").is_dir())
        self.assertTrue((self.root / "unknown-user-file.txt").is_file())
        self.assertTrue(self.outside.is_file(), "安装根之外的文件绝不能删除")


if __name__ == "__main__":
    unittest.main(verbosity=2)
