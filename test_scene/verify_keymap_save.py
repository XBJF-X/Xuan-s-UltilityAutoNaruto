# -*- coding: utf-8 -*-
"""键位保存链路回归（2026-12-21）：专用接口 / 服务校验 / 回滚 / 通用接口拒绝。"""
import asyncio
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from backend.core import config_schema as cs  # noqa: E402
from backend.core.enums import KEY_INDEX  # noqa: E402
from backend.services.config_service import ConfigService  # noqa: E402


def points(offset=0):
    return [[100 + offset + i * 10, 200 + offset + i * 10] for i in range(10)]


class KeymapSchemaTest(unittest.TestCase):
    def test_constants_match_ui_and_default(self):
        try:
            from ui.dialogs.keymap import KEY_COUNT, REF_H, REF_W
        except ImportError as e:
            self.skipTest(f"未安装 PySide6，跳过 UI 常量对齐: {e}")
        default = json.loads((_ROOT / "src" / "DefaultConfig.json").read_text(
            encoding="utf-8"))
        self.assertEqual(cs.KEYMAP_POINT_COUNT, KEY_COUNT)
        self.assertEqual(cs.KEYMAP_POINT_COUNT, len(KEY_INDEX))
        self.assertEqual((cs.KEYMAP_REF_WIDTH, cs.KEYMAP_REF_HEIGHT),
                         (REF_W, REF_H))
        normalized = cs.validate_keymap(default["键位"])
        self.assertEqual(len(normalized), 10)
        self.assertTrue(all(isinstance(p[0], int) and isinstance(p[1], int)
                            for p in normalized))

    def test_accepts_ten_points_and_normalizes_tuples(self):
        raw = [(0, 0), (1600, 900)] + [[i, i + 1] for i in range(8)]
        result = cs.validate_keymap(raw)
        self.assertEqual(result[0], [0, 0])
        self.assertEqual(result[1], [1600, 900])
        self.assertEqual(len(result), 10)

    def test_rejects_invalid_keymaps(self):
        valid = points()
        bad_cases = {
            "none": None,
            "dict": {"0": [1, 2]},
            "empty": [],
            "nine": valid[:9],
            "eleven": valid + [[1, 1]],
            "not_pair": valid[:9] + [[1, 2, 3]],
            "string_pair": valid[:9] + [["1", "2"]],
            "float_pair": valid[:9] + [[1.5, 2]],
            "bool_pair": valid[:9] + [[True, 2]],
            "negative": valid[:9] + [[-1, 2]],
            "x_too_large": valid[:9] + [[1601, 2]],
            "y_too_large": valid[:9] + [[2, 901]],
        }
        for name, value in bad_cases.items():
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    cs.validate_keymap(value)

    def test_generic_setting_still_rejects_keymap_with_clear_message(self):
        self.assertFalse(cs.CONFIG_SCHEMA["键位"].writable)
        with self.assertRaises(ValueError) as ctx:
            cs.validate_config_setting("键位", points())
        self.assertIn("专用 /keymap", str(ctx.exception))


class KeymapServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="xuan_keymap_save_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.svc = ConfigService(config_dir=str(Path(self.tmp) / "config"))
        self.cid = self.svc.create_config("键位测试", "持久")
        self.cfg = self.svc.get_config(self.cid)

    def _disk(self):
        return json.loads(Path(self.cfg.config_path).read_text(encoding="utf-8"))

    def test_set_keymap_writes_memory_and_disk(self):
        new_points = points(300)
        old_username = self.cfg.get_config("用户名")
        saved = self.svc.set_keymap(self.cid, new_points)
        self.assertEqual(saved, new_points)
        self.assertEqual(self.cfg.get_config("键位"), new_points)
        disk = self._disk()
        self.assertEqual(disk["键位"], new_points)
        self.assertEqual(disk["用户名"], old_username)
        self.assertEqual(self.svc.get_config_full(self.cid)["setting_dics"]["键位"],
                         new_points)

    def test_invalid_rejected_without_memory_or_disk_change(self):
        before_mem = self.cfg.get_config("键位")
        before_disk = self._disk()
        for bad in (points()[:9], "x", [[0, 0]] * 9 + [[1601, 0]]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.svc.set_keymap(self.cid, bad)
                self.assertEqual(self.cfg.get_config("键位"), before_mem)
                self.assertEqual(self._disk(), before_disk)

    def test_generic_set_config_value_rejects_keymap(self):
        self.assertFalse(self.svc.set_config_value(self.cid, "键位", points()))
        self.assertFalse(self.svc.set_config_value(
            self.cid, "键位", points(300)))
        self.assertNotEqual(self.cfg.get_config("键位"), points(300))

    def test_missing_config_returns_none(self):
        self.assertIsNone(self.svc.set_keymap("Config_不存在", points()))

    def test_save_failure_rolls_back_existing_key(self):
        before = self.cfg.get_config("键位")
        with mock.patch.object(self.cfg, "save_config_to_file", return_value=False):
            self.assertIsNone(self.svc.set_keymap(self.cid, points(500)))
        self.assertEqual(self.cfg.get_config("键位"), before)
        self.assertEqual(self._disk()["键位"], before)

    def test_save_failure_rolls_back_removed_key(self):
        self.cfg.setting_dics.pop("键位", None)
        with mock.patch.object(self.cfg, "save_config_to_file", return_value=False):
            self.assertIsNone(self.svc.set_keymap(self.cid, points(500)))
        self.assertNotIn("键位", self.cfg.setting_dics)


class KeymapApiTest(unittest.TestCase):
    def setUp(self):
        from backend.api import config as config_api
        self.api = config_api
        self.tmp = tempfile.mkdtemp(prefix="xuan_keymap_api_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.svc = ConfigService(config_dir=str(Path(self.tmp) / "config"))
        self._old_service = config_api.config_service
        config_api.config_service = self.svc
        self.addCleanup(setattr, config_api, "config_service", self._old_service)
        self.cid = self.svc.create_config("键位API", "持久")
        self.path = Path(self.svc.get_config(self.cid).config_path)

    def test_put_keymap_success(self):
        new_points = points(50)
        resp = asyncio.run(self.api.update_keymap(
            self.cid, self.api.UpdateKeymapRequest(keymap=new_points)))
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["config_id"], self.cid)
        self.assertEqual(resp["keymap"], new_points)
        self.assertEqual(resp["count"], 10)
        disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(disk["键位"], new_points)

    def test_put_keymap_invalid_returns_400(self):
        from fastapi import HTTPException
        before = json.loads(self.path.read_text(encoding="utf-8"))["键位"]
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.api.update_keymap(
                self.cid, self.api.UpdateKeymapRequest(keymap=points()[:9])))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("10 个坐标", ctx.exception.detail)
        disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(disk["键位"], before)

    def test_put_keymap_missing_config_returns_404(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.api.update_keymap(
                "Config_不存在", self.api.UpdateKeymapRequest(keymap=points())))
        self.assertEqual(ctx.exception.status_code, 404)

    def test_put_keymap_write_failure_returns_500_and_rolls_back(self):
        from fastapi import HTTPException
        cfg = self.svc.get_config(self.cid)
        before = cfg.get_config("键位")
        with mock.patch.object(cfg, "save_config_to_file", return_value=False):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(self.api.update_keymap(
                    self.cid, self.api.UpdateKeymapRequest(keymap=points(99))))
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(cfg.get_config("键位"), before)

    def test_generic_setting_endpoint_still_rejects_keymap(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.api.update_setting(
                self.cid,
                self.api.UpdateConfigRequest(key="键位", value=points(77))))
        self.assertEqual(ctx.exception.status_code, 400)
        disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertNotEqual(disk["键位"], points(77))


if __name__ == "__main__":
    unittest.main(verbosity=2)
