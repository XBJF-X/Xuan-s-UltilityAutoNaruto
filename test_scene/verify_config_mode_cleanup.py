# -*- coding: utf-8 -*-
"""回归：移除 WindowCapture + 其他（手动串口）禁用 LD/MuMu 截图模式。"""
from __future__ import annotations

import json
import logging
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _logger() -> logging.Logger:
    log = logging.getLogger("verify.config_mode_cleanup")
    log.propagate = False
    return log


class ScreenModeCleanupTest(unittest.TestCase):
    def test_window_capture_module_and_enum_removed(self):
        from backend.core.legacy.Screen import ScreenMode

        self.assertFalse(hasattr(ScreenMode, "WindowCapture"))
        self.assertEqual([m.name for m in ScreenMode],
                         ["DroidCastRaw", "U2", "MuMu", "LD"])
        with self.assertRaises(ValueError):
            ScreenMode(1)
        self.assertFalse(
            (ROOT / "backend/core/legacy/Screen/WindowCapture.py").exists(),
            "WindowCapture 源码应已移除")

    def test_old_windowcapture_config_normalizes_and_persists(self):
        from backend.core.config_model import Config

        with tempfile.TemporaryDirectory(prefix="xuan_cfg_mode_") as tmp:
            path = Path(tmp) / "Config_1.json"
            path.write_text(json.dumps({
                "配置文件版本": "V3", "用户名": "旧配置",
                "模拟器类型": 0, "截图模式": 1,
            }, ensure_ascii=False), encoding="utf-8")
            cfg = Config(parent_logger=_logger(), config_path=path)
            self.assertEqual(cfg.get_config("截图模式"), 0)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["截图模式"], 0)

    def test_other_manual_type_legacy_ld_or_mumu_mode_falls_back(self):
        from backend.core.config_model import Config

        for old_mode in (3, 4):
            with self.subTest(old_mode=old_mode), \
                    tempfile.TemporaryDirectory(prefix="xuan_cfg_mode_") as tmp:
                path = Path(tmp) / "Config_1.json"
                path.write_text(json.dumps({
                    "配置文件版本": "V3", "用户名": "旧配置",
                    "模拟器类型": 3, "截图模式": old_mode, "串口": "127.0.0.1:5555",
                }, ensure_ascii=False), encoding="utf-8")
                cfg = Config(parent_logger=_logger(), config_path=path)
                self.assertEqual(cfg.get_config("截图模式"), 0)
                saved = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(saved["截图模式"], 0)
                self.assertEqual(saved["串口"], "127.0.0.1:5555")

    def test_other_manual_type_has_no_ld_mumu_screenshot_even_via_api(self):
        from fastapi import HTTPException
        from backend.api import config as config_api
        from backend.services.scheduler_service import _SCREEN_MODE_NAMES

        self.assertNotIn(1, _SCREEN_MODE_NAMES)
        self.assertEqual(_SCREEN_MODE_NAMES,
                         {0: "DroidCastRaw", 2: "U2", 3: "MuMu", 4: "LD"})

        class _Cfg:
            def get_config(self, key, default=None):
                return {"模拟器类型": 3}.get(key, default)

        req = config_api.UpdateConfigRequest(key="截图模式", value=4)
        with mock.patch.object(config_api, "_writable_config_or_error",
                               lambda _cid: None), \
                mock.patch.object(config_api.config_service, "get_config",
                                  return_value=_Cfg()):
            with self.assertRaises(HTTPException) as caught:
                asyncio.run(config_api.update_setting("Config_1", req))
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("不允许选择 LD/MuMu", caught.exception.detail)

    def test_switching_type_to_other_atomically_resets_screenshot_mode(self):
        from backend.services.config_service import ConfigService
        from _factories import bare_new

        class _Cfg:
            def __init__(self):
                self.data = {"模拟器类型": 1, "截图模式": 4}

            def mutate(self, fn):
                fn(self.data)
                return True

        cfg = _Cfg()
        svc = bare_new(ConfigService)
        svc.get_config = lambda _cid: cfg
        self.assertTrue(svc.set_config_value("Config_1", "模拟器类型", 3))
        self.assertEqual(cfg.data["模拟器类型"], 3)
        self.assertEqual(cfg.data["截图模式"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
