# -*- coding: utf-8 -*-
"""P2 回归：配置/设置事务写、INVALID 重置、一次性迁移状态、config_id 日志/截图隔离。"""
from __future__ import annotations

import asyncio
import configparser
import json
import logging
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=4), encoding="utf-8")


class _IsolatedCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        self.log_root = self.root / "log"
        self.shots_root = self.root / "screenshots"
        self.state_dir = self.root / "state"
        self.cache_dir = self.root / "cache"
        for path in (self.log_root, self.shots_root, self.state_dir, self.cache_dir):
            path.mkdir()
        self._env_patch = mock.patch.dict(os.environ, {
            "XUAN_LOG_ROOT": str(self.log_root),
            "XUAN_SCREENSHOTS_ROOT": str(self.shots_root),
            "XUAN_STATE_DIR": str(self.state_dir),
            "XUAN_CACHE_DIR": str(self.cache_dir),
            "XUAN_TEST_ISOLATION": "1",
            "QT_QPA_PLATFORM": "offscreen",
        }, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.addCleanup(self._tmp.cleanup)

    def close_log_handlers(self):
        from backend import log_setup
        from backend.core import settings_store
        handlers = set()
        for cache_name in ("_config_file_handler_cache", "_program_handler_cache",
                           "_path_handler_cache"):
            cache = getattr(log_setup, cache_name, {})
            for handler in list(cache.values()):
                handlers.add(handler)
            cache.clear()
        for obj in list(logging.root.manager.loggerDict.values()):
            if isinstance(obj, logging.Logger):
                for handler in list(obj.handlers):
                    if handler in handlers:
                        obj.removeHandler(handler)
        for handler in handlers:
            try:
                handler.close()
            except Exception:
                pass
        settings_store.reset_settings_cache()

    def tearDown(self):
        self.close_log_handlers()


_VALID_CFG = {
    "配置文件版本": "V3", "用户名": "Alice", "配置类型": "持久",
    "任务": {
        "购买体力": {
            "是否启用": True,
            "执行进度": {"已购买体力次数": 1},
            "执行参数": {"购买体力次数": {"当前值": "3"}},
        },
    },
}


class ConfigTransactionTest(_IsolatedCase):
    def _make_cfg(self, name="Config_1", data=None):
        from backend.core.config_model import Config
        path = self.config_dir / f"{name}.json"
        _write_json(path, data or _VALID_CFG)
        cfg = Config(parent_logger=logging.getLogger("verify.p2"), config_path=path)
        self.addCleanup(lambda n=name: __import__("backend.log_setup", fromlist=["close_config_log_handler"]).close_config_log_handler(n))
        return cfg

    def tearDown(self):
        self.close_log_handlers()

    def test_config_write_failure_rolls_back_memory_and_disk(self):
        cfg = self._make_cfg()
        disk_before = (self.config_dir / "Config_1.json").read_bytes()
        with mock.patch("backend.core.config_model.os.replace",
                        side_effect=OSError("disk full")):
            self.assertFalse(cfg.set_config("用户名", "Bob"))
            self.assertEqual(cfg.setting_dics["用户名"], "Alice")
            self.assertFalse(cfg.set_task_base_config("购买体力", "是否启用", False))
            self.assertTrue(cfg.tasks["购买体力"]["是否启用"])
            self.assertFalse(cfg.set_task_exe_prog("购买体力", "已购买体力次数", 99))
            with self.assertRaises(RuntimeError):
                cfg.mutate(lambda data: (_ for _ in ()).throw(RuntimeError("boom")))
            self.assertEqual(cfg.setting_dics["用户名"], "Alice")
        self.assertEqual((self.config_dir / "Config_1.json").read_bytes(), disk_before)
        self.assertTrue(cfg.set_config("用户名", "Bob"))
        self.assertEqual(json.loads((self.config_dir / "Config_1.json")
                                    .read_text(encoding="utf-8"))["用户名"], "Bob")
        self.assertTrue((self.config_dir / "Config_1.json.bak").is_file())

    def test_path_key_propagates_setting_failure(self):
        cfg = self._make_cfg()
        before = (self.config_dir / "Config_1.json").read_bytes()
        with mock.patch("backend.core.settings_store.SettingsService.set",
                        return_value=False):
            self.assertFalse(cfg.set_config("MuMu安装路径", "D:/MuMu"))
        self.assertEqual((self.config_dir / "Config_1.json").read_bytes(), before)

    def test_invalid_config_refuses_every_write(self):
        from backend.core.config_model import Config, ConfigLoadState
        path = self.config_dir / "Config_2.json"
        raw = b"{broken-json"
        path.write_bytes(raw)
        cfg = Config(parent_logger=logging.getLogger("verify.p2"), config_path=path)
        self.addCleanup(lambda: __import__("backend.log_setup", fromlist=["close_config_log_handler"]).close_config_log_handler("Config_2"))
        self.assertIs(cfg.load_state, ConfigLoadState.INVALID)
        self.assertFalse(cfg.set_config("用户名", "Overwrite"))
        self.assertFalse(cfg.set_task_base_config("购买体力", "是否启用", True))
        self.assertFalse(cfg.set_task_exe_prog("购买体力", "已购买体力次数", 2))
        self.assertFalse(cfg.save_config_to_file())
        self.assertEqual(path.read_bytes(), raw)

    def test_settings_set_failure_rolls_back(self):
        from backend.core.setting_model import Setting
        path = self.root / "setting.ini"
        shutil.copy2(ROOT / "src" / "DefaultSetting.ini", path)
        setting = Setting(logging.getLogger("verify.p2"), path)
        before_bytes = path.read_bytes()
        old = setting.get("助手设置", "每日截图上限")
        with mock.patch("backend.core.setting_model.os.replace",
                        side_effect=OSError("disk full")):
            self.assertFalse(setting.set("助手设置", "每日截图上限", "321"))
        self.assertEqual(path.read_bytes(), before_bytes)
        self.assertEqual(setting.get("助手设置", "每日截图上限"), old)
        self.assertTrue(setting.set("助手设置", "每日截图上限", "321"))
        self.assertEqual(setting.get("助手设置", "每日截图上限"), "321")
        self.assertEqual(path.read_text(encoding="utf-8").count("321"), 1)

    def test_reset_invalid_backs_up_original_and_writes_default(self):
        from backend.services.config_service import ConfigService
        corrupt = self.config_dir / "Config_1.json"
        raw = b"{not valid\xff\xfe"
        corrupt.write_bytes(raw)
        _write_json(self.config_dir / "Config_2.json", _VALID_CFG)
        svc = ConfigService(config_dir=str(self.config_dir))
        cfg = svc.get_config("Config_1")
        self.assertEqual(cfg.load_state.value, "invalid")
        self.assertFalse(svc.set_config_value("Config_1", "用户名", "X"))
        self.assertEqual(corrupt.read_bytes(), raw)
        self.assertTrue(svc.reset_invalid_config("Config_1"))
        backup = self.config_dir / "Config_1.json.corrupt.bak"
        self.assertEqual(backup.read_bytes(), raw)
        fresh = svc.get_config("Config_1")
        self.assertEqual(fresh.load_state.value, "ok")
        self.assertIsNot(fresh, cfg)
        self.assertTrue(json.loads(corrupt.read_text(encoding="utf-8")))
        self.assertFalse(svc.reset_invalid_config("Config_1"),
                         "非 INVALID 不得被重置")
        self.assertFalse(svc.reset_invalid_config("Config_2"))
        # 再次损坏：不覆盖第一份 .corrupt.bak，使用带时间戳备份名
        corrupt.write_bytes(b"{again-broken")
        svc3 = ConfigService(config_dir=str(self.config_dir))
        self.assertTrue(svc3.reset_invalid_config("Config_1"))
        self.assertEqual(backup.read_bytes(), raw)
        backups = sorted(self.config_dir.glob("Config_1.json.corrupt*.bak"))
        self.assertGreaterEqual(len(backups), 2)

    def test_reset_failure_keeps_invalid_file(self):
        from backend.services.config_service import ConfigService
        corrupt = self.config_dir / "Config_3.json"
        raw = b"{broken-config"
        corrupt.write_bytes(raw)
        svc = ConfigService(config_dir=str(self.config_dir))
        self.assertEqual(svc.get_config("Config_3").load_state.value, "invalid")
        with mock.patch("backend.services.config_service.os.replace",
                        side_effect=OSError("backup denied")):
            self.assertFalse(svc.reset_invalid_config("Config_3"))
        self.assertEqual(corrupt.read_bytes(), raw)
        self.assertEqual(svc.get_config("Config_3").load_state.value, "invalid")
        with mock.patch("backend.services.config_service.write_config_data_atomic",
                        return_value=False):
            self.assertFalse(svc.reset_invalid_config("Config_3"))
        self.assertEqual(corrupt.read_bytes(), raw)
        self.assertEqual(svc.get_config("Config_3").load_state.value, "invalid")

    def test_api_maps_invalid_and_save_failure_status(self):
        from fastapi import HTTPException
        from backend.api import config as api
        from backend.services.config_service import ConfigService
        _write_json(self.config_dir / "Config_1.json", _VALID_CFG)
        (self.config_dir / "Config_3.json").write_text("{broken", encoding="utf-8")
        svc = ConfigService(config_dir=str(self.config_dir))
        with mock.patch.object(api, "config_service", svc):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(api.update_setting(
                    "Config_3", api.UpdateConfigRequest(key="用户名", value="X")))
            self.assertEqual(ctx.exception.status_code, 409)
            with self.assertRaises(HTTPException) as ctx2:
                asyncio.run(api.reset_corrupt_config("Config_3", api.ResetCorruptRequest()))
            self.assertEqual(ctx2.exception.status_code, 400)
            with self.assertRaises(HTTPException) as ctx3:
                asyncio.run(api.reset_corrupt_config("Config_1", api.ResetCorruptRequest(confirm=True)))
            self.assertEqual(ctx3.exception.status_code, 409)
            res = asyncio.run(api.reset_corrupt_config(
                "Config_3", api.ResetCorruptRequest(confirm=True)))
            self.assertTrue(res["ok"])
            self.assertEqual(res["load_state"], "ok")
            cfg = svc.get_config("Config_1")
            with mock.patch.object(cfg, "set_config", return_value=False):
                with self.assertRaises(HTTPException) as ctx4:
                    asyncio.run(api.update_setting(
                        "Config_1", api.UpdateConfigRequest(key="用户名", value="Y")))
            self.assertEqual(ctx4.exception.status_code, 500)


class ConfigMigrationStateTest(_IsolatedCase):
    def test_per_config_versioned_migration_and_legacy_marker_bridge(self):
        from backend.services.config_service import ConfigService
        from backend.runtime.legacy_migration import load_config_migrations
        _write_json(self.config_dir / "Config_1.json",
                    {"配置文件版本": "V3", "用户名": "A", "调试模式": 1,
                     "模拟器类型": 2, "截图模式": 3, "串口": "emulator-5556", "任务": {}})
        _write_json(self.config_dir / "Config_2.json",
                    {"配置文件版本": "V3", "用户名": "B", "调试模式": 0,
                     "模拟器类型": 1, "截图模式": 4, "串口": "emulator-5560", "任务": {}})
        bad = self.config_dir / "Config_bad.json"
        bad.write_text("{bad-json", encoding="utf-8")
        svc = ConfigService(config_dir=str(self.config_dir))
        one = json.loads((self.config_dir / "Config_1.json").read_text(encoding="utf-8"))
        self.assertEqual(one["调试模式"], 0)
        self.assertEqual(one["串口"], "")
        two = json.loads((self.config_dir / "Config_2.json").read_text(encoding="utf-8"))
        self.assertEqual(two["串口"], "emulator-5560")
        state_file = self.state_dir / "migration.json"
        self.assertTrue(state_file.is_file())
        records = load_config_migrations(self.config_dir)
        self.assertIn("Config_1", records[ConfigService._MIGRATION_DEBUG_KEY]["configs"])
        self.assertIn("Config_1", records[ConfigService._MIGRATION_MUMU_KEY]["configs"])
        self.assertNotIn("Config_bad", records[ConfigService._MIGRATION_DEBUG_KEY]["configs"])
        self.assertFalse((self.log_root / ".v18_debug_default_off").exists())
        self.assertFalse((self.log_root / ".v18_mumu_serial_auto").exists())
        # 修复损坏配置后下次启动补做未标记迁移
        _write_json(bad, {"配置文件版本": "V3", "用户名": "Bad", "调试模式": 1,
                          "模拟器类型": 2, "截图模式": 3, "串口": "emulator-5558", "任务": {}})
        ConfigService(config_dir=str(self.config_dir))
        fixed = json.loads(bad.read_text(encoding="utf-8"))
        self.assertEqual(fixed["调试模式"], 0)
        self.assertEqual(fixed["串口"], "")
        # 升级后新建配置登记基线：后续手动开启调试/填写 MuMu 串口不被清理
        new_id = svc.create_config("NewUser", "持久")
        self.assertTrue(new_id)
        new_path = self.config_dir / f"{new_id}.json"
        data = json.loads(new_path.read_text(encoding="utf-8"))
        data.update({"调试模式": 1, "模拟器类型": 2, "截图模式": 3, "串口": "emulator-7777"})
        _write_json(new_path, data)
        ConfigService(config_dir=str(self.config_dir))
        after = json.loads(new_path.read_text(encoding="utf-8"))
        self.assertEqual(after["调试模式"], 1)
        self.assertEqual(after["串口"], "emulator-7777")

    def test_legacy_log_markers_are_readonly_bridge(self):
        from backend.services.config_service import ConfigService
        from backend.runtime.legacy_migration import load_config_migrations
        (self.log_root / ".v18_debug_default_off").write_text("old", encoding="utf-8")
        (self.log_root / ".v18_mumu_serial_auto").write_text("old", encoding="utf-8")
        _write_json(self.config_dir / "Config_1.json",
                    {"配置文件版本": "V3", "用户名": "A", "调试模式": 1,
                     "模拟器类型": 2, "截图模式": 3, "串口": "emulator-5556", "任务": {}})
        ConfigService(config_dir=str(self.config_dir))
        data = json.loads((self.config_dir / "Config_1.json").read_text(encoding="utf-8"))
        self.assertEqual(data["调试模式"], 1, "旧 marker 表示已完成，不得重跑迁移")
        self.assertEqual(data["串口"], "emulator-5556")
        records = load_config_migrations(self.config_dir)
        self.assertIn("Config_1", records[ConfigService._MIGRATION_DEBUG_KEY]["configs"])
        self.assertIn("Config_1", records[ConfigService._MIGRATION_MUMU_KEY]["configs"])


class LegacySettingMergeTest(unittest.TestCase):
    def test_target_existing_keys_win_and_backup_created(self):
        from backend.runtime.legacy_migration import _merge_setting
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old = root / "old.ini"
            target = root / "target.ini"
            default = root / "default.ini"
            old.write_text("[助手设置]\n自动更新 = 1\n每日截图上限 = 42\n", encoding="utf-8")
            target.write_text("[助手设置]\n自动更新 = 0\n新增 = 用户值\n", encoding="utf-8")
            default.write_text("[助手设置]\n自动更新 = 0\n每日截图上限 = 100\n新键 = 默认\n",
                               encoding="utf-8")
            target_before = target.read_text(encoding="utf-8")
            _merge_setting(old, default, target)
            parser = configparser.ConfigParser()
            parser.optionxform = str
            parser.read(target, encoding="utf-8")
            self.assertEqual(parser.get("助手设置", "自动更新"), "0", "目标已有值必须优先（含用户后来修改）")
            self.assertEqual(parser.get("助手设置", "新增"), "用户值")
            self.assertEqual(parser.get("助手设置", "每日截图上限"), "42", "缺失键用旧文件补")
            self.assertEqual(parser.get("助手设置", "新键"), "默认")
            self.assertEqual((root / "target.ini.bak").read_text(encoding="utf-8"),
                             target_before)


class StorageIdentityTest(_IsolatedCase):
    def tearDown(self):
        self.close_log_handlers()

    def test_paths_by_config_id_and_delete_archive_prevents_id_inheritance(self):
        from backend.services.config_service import ConfigService
        from backend.runtime import log_paths
        # 日志 handler 按真实当前日期翻转日期目录；贴近午夜运行不能写死昨日日期
        date = datetime.now().strftime("%Y-%m-%d")
        svc = ConfigService(config_dir=str(self.config_dir))
        cid = svc.create_config("Alice")
        self.assertEqual(cid, "Config_1")
        self.assertEqual(log_paths.user_log_path(cid, date),
                         self.log_root / date / "Config_1" / "Xuan.log")
        shot = log_paths.task_screenshot_dir(cid, "任务A", date)
        self.assertEqual(
            shot, self.log_root / date / "Config_1" / "screenshot" / "任务A")
        cfg = svc.get_config(cid)
        # 真实写入日志确认 handler 按 config_id 落盘
        from backend.log_setup import close_config_log_handler
        close_config_log_handler(cid)
        cfg._attach_config_log_handler()
        cfg.logger.info("hello-config-id")
        shot.mkdir(parents=True, exist_ok=True)
        (shot / "a.png").write_bytes(b"png")
        log_dir = log_paths.config_log_dir(cid, date)
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "extra.log").write_text("x", encoding="utf-8")
        self.assertFalse((self.log_root / date / "Alice").exists())
        # 旧 v0.18–v0.20 独立 screenshots 目录里的历史文件仍随配置删除归档
        legacy_shot = self.shots_root / date / "Config_1" / "旧任务"
        legacy_shot.mkdir(parents=True, exist_ok=True)
        (legacy_shot / "old.png").write_bytes(b"old")
        # 重命名只改展示名，不移动/重命名日志或截图目录
        self.assertTrue(svc.rename_config(cid, "Bob"))
        self.assertTrue((log_paths.config_log_dir(cid, date)).is_dir())
        self.assertTrue((shot / "a.png").is_file())
        self.assertFalse((self.log_root / date / "Bob").exists())
        self.assertFalse((self.shots_root / date / "Bob").exists())
        # 删除归档所有日期目录并释放 id；新配置不得继承旧文件
        from backend.services.screenshot_quota import get_shared_quota
        quota_root = str(log_paths.screenshot_root(cid, date))
        q_before = get_shared_quota(quota_root)
        self.assertTrue(svc.delete_config(cid))
        self.assertIsNot(get_shared_quota(quota_root), q_before,
                         "删除配置后共享截图配额索引必须失效")
        self.assertFalse((self.log_root / date / "Config_1").exists())
        self.assertFalse((self.shots_root / date / "Config_1").exists())
        archived = list((self.log_root / date / "_deleted").glob("Config_1__*"))
        archived_shots = list((self.shots_root / date / "_deleted").glob("Config_1__*"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(len(archived_shots), 1)
        self.assertTrue((archived[0] / "Xuan.log").is_file())
        self.assertTrue((archived[0] / "extra.log").is_file())
        self.assertTrue((archived[0] / "screenshot" / "任务A" / "a.png").is_file())
        self.assertTrue((archived_shots[0] / "旧任务" / "old.png").is_file())
        new_id = svc.create_config("Carol")
        self.assertEqual(new_id, "Config_1", "最小空闲 id 可复用但旧目录已归档")
        new_cfg = svc.get_config(new_id)
        self.assertEqual(new_cfg.get_config("用户名"), "Carol")
        new_log_dir = log_paths.config_log_dir(new_id, date)
        # 新配置可以因自身初始化产生新的 Xuan.log，但绝不能出现旧配置内容
        if (new_log_dir / "Xuan.log").exists():
            self.assertNotIn("hello-config-id",
                             (new_log_dir / "Xuan.log").read_text(encoding="utf-8"))
        self.assertFalse((new_log_dir / "extra.log").exists())

    def test_delete_config_does_not_archive_power_shot(self):
        from backend.services.config_service import ConfigService
        from backend.core.legacy.Task import power_shot

        app_slot = self.root / "app_slot"
        power_dir = app_slot / "screen_shot" / "Alice" / "战力截图"
        power_dir.mkdir(parents=True)
        shot = power_dir / "2026-12-23_12-00-00.png"
        shot.write_bytes(b"power")
        svc = ConfigService(config_dir=str(self.config_dir))
        cid = svc.create_config("Alice")
        self.close_log_handlers()
        with mock.patch("backend.runtime.app_paths.app_root", return_value=app_slot):
            self.assertEqual(power_shot.power_shot_root(), app_slot / "screen_shot")
            self.assertTrue(svc.delete_config(cid))
        self.assertTrue(shot.is_file(), "删除配置不得归档/删除 screen_shot/<用户名>/战力截图")

    def test_archive_failure_keeps_config_and_does_not_release_id(self):
        from backend.services.config_service import ConfigService
        svc = ConfigService(config_dir=str(self.config_dir))
        cid = svc.create_config("Alice")
        log_dir = self.log_root / "2026-12-22" / cid
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "Xuan.log").write_text("x", encoding="utf-8")
        with mock.patch("backend.runtime.log_paths.shutil.move",
                        side_effect=OSError("file locked")):
            self.assertFalse(svc.delete_config(cid))
        self.assertTrue((self.config_dir / f"{cid}.json").is_file())
        self.assertTrue((log_dir / "Xuan.log").is_file())
        self.assertIsNotNone(svc.get_config(cid))
        self.assertEqual(svc.create_config("Second"), "Config_2",
                         "归档失败时 Config_1 未被删除，不能被复用")

    def test_legacy_username_dirs_readonly_only_when_unique(self):
        from backend.runtime.log_paths import readonly_config_dir, legacy_username_dir
        date = "2026-12-22"
        _write_json(self.config_dir / "Config_1.json", {**_VALID_CFG, "用户名": "Alice"})
        _write_json(self.config_dir / "Config_2.json", {**_VALID_CFG, "用户名": "Bob"})
        alice_old = self.log_root / date / "Alice"
        bob_old = self.log_root / date / "Bob"
        alice_old.mkdir(parents=True)
        bob_old.mkdir(parents=True)
        (alice_old / "Xuan.log").write_text("old alice", encoding="utf-8")
        self.assertEqual(
            legacy_username_dir("Config_1", date, root=self.log_root,
                                config_dir=self.config_dir), alice_old)
        self.assertEqual(
            readonly_config_dir("Config_2", date, root=self.log_root,
                                config_dir=self.config_dir), bob_old)
        # 加入同名配置后归属歧义：不再映射旧目录，也不触碰任何文件
        _write_json(self.config_dir / "Config_3.json", {**_VALID_CFG, "用户名": "Alice"})
        self.assertIsNone(legacy_username_dir("Config_1", date, root=self.log_root,
                                              config_dir=self.config_dir))
        self.assertIsNone(readonly_config_dir("Config_3", date, root=self.log_root,
                                              config_dir=self.config_dir))
        self.assertTrue((alice_old / "Xuan.log").is_file())
        # 新 config_id 目录存在时永远优先于旧用户名目录
        primary = self.log_root / date / "Config_2"
        primary.mkdir()
        (primary / "Xuan.log").write_text("new", encoding="utf-8")
        self.assertEqual(readonly_config_dir("Config_2", date, root=self.log_root,
                                             config_dir=self.config_dir), primary)

    def test_cleanup_preserves_deleted_archives(self):
        import backend.main as main_module
        old_day = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
        day = self.log_root / old_day
        archive = day / "_deleted" / "Config_1__20260101_000000"
        archive.mkdir(parents=True)
        (archive / "Xuan.log").write_text("keep archived", encoding="utf-8")
        normal = day / "Config_1"
        (normal / "screenshot" / "任务A").mkdir(parents=True)
        (normal / "Xuan.log").write_text("expired", encoding="utf-8")
        (normal / "screenshot" / "任务A" / "a.png").write_bytes(b"expired-shot")
        main_module._clean_old_logs()
        self.assertTrue((archive / "Xuan.log").is_file(),
                        "_deleted 归档不能被日志过期清理删除")
        self.assertFalse(normal.exists())
        self.assertFalse((day / "Config_1" / "screenshot").exists(),
                         "第一类截图应随 log 日期目录一并清理")


if __name__ == "__main__":
    unittest.main(verbosity=2)
