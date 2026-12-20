# -*- coding: utf-8 -*-
"""V18 旧配置迁移 / 旧文件清理回归。"""
from __future__ import annotations

import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.runtime.legacy_migration import (  # noqa: E402
    _merge_setting, find_legacy_root, migrate_legacy_data,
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
        self.assertIn("新V18开关 = 1", setting,
                      "迁移必须保留默认键名大小写（否则 V18 Setting 按大小写合并会丢弃）")
        self.assertIn("每日截图上限 = 42", setting, "旧用户值必须覆盖默认值")

    def test_find_legacy_root_explicit(self):
        self.assertEqual(find_legacy_root(self.root, self.root), self.root.resolve())


class MumuPathMigrationRegressionTest(unittest.TestCase):
    """2026-12-20 事故回归：V17→V18 迁移丢失 MuMu安装路径导致截图 TypeError。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.logger = logging.getLogger("verify_mumu_path_migration")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())
        self.logger.propagate = False

    def _write(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_merge_setting_preserves_case_and_normalizes_legacy_keys(self):
        """旧文件里小写 mumu安装路径/githubpat 必须写成 V18 规范键名。"""
        default = self._write(
            self.root / "DefaultSetting.ini",
            "[助手设置]\nMuMu安装路径 =\nGithubPAT =\n自动更新 = False\n")
        old = self._write(
            self.root / "old_setting.ini",
            "[助手设置]\nmumu安装路径 = D:\\MuMuPlayer-12.0\n"
            "githubpat = old-token\n自动更新 = True\n未知旧键 = keep\n")
        target = self.root / "data" / "setting.ini"
        _merge_setting(old, default, target)
        text = target.read_text(encoding="utf-8")
        self.assertIn("MuMu安装路径 = D:\\MuMuPlayer-12.0", text)
        self.assertIn("GithubPAT = old-token", text)
        self.assertNotIn("mumu安装路径 =", text)
        self.assertNotIn("githubpat =", text)
        self.assertIn("自动更新 = True", text)
        self.assertIn("未知旧键 = keep", text)
        from backend.core.setting_model import Setting
        setting = Setting(self.logger, target, readonly=True)
        self.assertEqual(setting.get("助手设置", "MuMu安装路径"),
                         "D:\\MuMuPlayer-12.0")
        self.assertEqual(setting.get("助手设置", "GithubPAT"), "old-token")
        self.assertTrue(setting.has_user_option("助手设置", "MuMu安装路径"))

    def test_merge_setting_canonical_key_wins_over_lowercase_alias(self):
        default = self._write(
            self.root / "DefaultSetting.ini",
            "[助手设置]\nMuMu安装路径 =\n")
        old = self._write(
            self.root / "old_setting.ini",
            "[助手设置]\nmumu安装路径 = D:\\legacy\n"
            "MuMu安装路径 = D:\\canonical\n")
        target = self.root / "data" / "setting.ini"
        _merge_setting(old, default, target)
        from backend.core.setting_model import Setting
        setting = Setting(self.logger, target, readonly=True)
        self.assertEqual(setting.get("助手设置", "MuMu安装路径"),
                         "D:\\canonical")

    def test_setting_recovers_lowercase_key_in_existing_v18_setting(self):
        """已升级 0.18.7 的用户 data/setting.ini 里可能残留 mumu安装路径。"""
        target = self._write(
            self.root / "data" / "setting.ini",
            "[助手设置]\nmumu安装路径 = D:\\already-upgraded\n")
        from backend.core.setting_model import Setting
        setting = Setting(self.logger, target, readonly=True)
        self.assertEqual(setting.get("助手设置", "MuMu安装路径"),
                         "D:\\already-upgraded")
        self.assertTrue(setting.has_user_option("助手设置", "MuMu安装路径"))

    def test_config_path_key_default_is_empty_string_not_dict(self):
        from backend.core.config_model import Config
        cfg_path = self._write(
            self.root / "Config_Test.json",
            json.dumps({"配置文件版本": "V3", "用户名": "测试",
                        "任务": {}}, ensure_ascii=False))
        with mock.patch("backend.core.settings_store.SettingsService.get",
                        return_value=""):
            cfg = Config(parent_logger=self.logger, config_path=cfg_path)
            value = cfg.get_config("MuMu安装路径")
            self.assertEqual(value, "")
            self.assertIsInstance(value, str,
                                  "空白路径必须返回 str，不能是默认 {}")

    def test_mumu_init_with_blank_or_dict_path_does_not_raise_typeerror(self):
        from backend.core.legacy.Screen.MuMu import MuMu

        class _Cfg:
            def __init__(self, value):
                self.value = value

            def get_config(self, key, default=None):
                if key == "MuMu安装路径":
                    return self.value
                if key == "MuMu实例索引":
                    return 0
                if key == "MuMu操作应用包名":
                    return "com.tencent.KiHan"
                return default

        for value in ("", None, {}):
            with self.subTest(value=value):
                screen = MuMu(_Cfg(value), self.logger)
                screen.init()
                self.assertFalse(screen.ready)
                self.assertFalse(screen.inited)
                screen.release()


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
