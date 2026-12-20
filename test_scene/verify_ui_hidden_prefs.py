# -*- coding: utf-8 -*-
"""隐藏 UI 状态设置回归（2026-12-21 用户决策）。

卡片大小 / 日志折叠 / 日志展开高度保存在 DefaultSetting.ini + setting.ini，
可通过设置 API 读写并持久化，但**不得出现在全局设置页面**（schema 不暴露）。
"""
import logging
import sys
import tempfile
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.core import config_schema as cs  # noqa: E402
from backend.core.setting_model import Setting  # noqa: E402
from backend.services.settings_service import SettingsService  # noqa: E402
from ui.views import settings_schema_generated as gen  # noqa: E402

_HIDDEN = ("卡片大小", "日志折叠", "日志高度")


class HiddenSettingSchemaTest(unittest.TestCase):
    def test_default_setting_has_hidden_ui_keys(self):
        text = (_PROJECT_ROOT / "src" / "DefaultSetting.ini").read_text(
            encoding="utf-8")
        for key in _HIDDEN:
            self.assertIn(f"{key} =", text, f"DefaultSetting.ini 缺 {key}")
        self.assertIn("卡片大小 = large", text)
        self.assertIn("日志折叠 = False", text)
        self.assertIn("日志高度 = 270", text)

    def test_hidden_fields_declared_but_not_visible(self):
        for key in _HIDDEN:
            field = cs.SETTING_SCHEMA[key]
            self.assertTrue(field.hidden, f"{key} 必须标记 hidden")
            self.assertEqual(field.section, cs.SECTION)
        visible_payload = [
            f["key"] for g in cs.schema_payload()["groups"] for f in g["fields"]]
        visible_generated = [
            f["key"] for sec in gen.SETTING_SECTIONS for f in sec["fields"]]
        for key in _HIDDEN:
            self.assertNotIn(key, visible_payload,
                             f"{key} 不应进入 /api/settings/schema")
            self.assertNotIn(key, visible_generated,
                             f"{key} 不应出现在 Qt 全局设置页生成数据")
            self.assertNotIn(key, gen.CHOICES)
            self.assertNotIn(key, gen.HINTS)

    def test_validation_accepts_hidden_values_and_rejects_invalid(self):
        self.assertEqual(cs.validate_setting("助手设置", "卡片大小", "medium")[0],
                         "medium")
        self.assertEqual(cs.validate_setting("助手设置", "日志折叠", "True")[0],
                         "True")
        self.assertEqual(cs.validate_setting("助手设置", "日志高度", "420")[0],
                         "420")
        # 既有整数设置统一“越界收敛到边界”（与连点间隔等一致），不直接报错
        self.assertEqual(cs.validate_setting("助手设置", "日志高度", "20")[0],
                         "100")
        self.assertEqual(cs.validate_setting("助手设置", "日志高度", "9999")[0],
                         "2000")
        for key, bad in (("卡片大小", "huge"), ("日志折叠", "maybe")):
            with self.assertRaises(ValueError, msg=f"{key}={bad} 应被拒绝"):
                cs.validate_setting("助手设置", key, bad)

    def test_qt_settings_page_has_no_hidden_rows(self):
        try:
            import PySide6  # noqa: F401
            from ui.views.settings import SECTIONS
        except ImportError:
            self.skipTest("未安装 PySide6")
        keys = [f.key for sec in SECTIONS for f in sec.fields]
        for key in _HIDDEN:
            self.assertNotIn(key, keys,
                             f"{key} 不应在全局设置页字段里出现")


class HiddenSettingPersistenceTest(unittest.TestCase):
    def _logger(self):
        logger = logging.getLogger("verify.ui_hidden_prefs")
        logger.propagate = False
        return logger

    def test_default_merge_and_persist_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "setting.ini"
            st = Setting(self._logger(), path)
            self.assertEqual(st.get("助手设置", "卡片大小"), "large")
            self.assertEqual(st.get("助手设置", "日志折叠"), "False")
            self.assertEqual(st.get("助手设置", "日志高度"), "270")
            svc = SettingsService(st)
            svc.set("助手设置", "卡片大小", "small")
            svc.set("助手设置", "日志折叠", "True")
            svc.set("助手设置", "日志高度", "420")
            data = svc.get_all()
            self.assertEqual(data["助手设置"]["卡片大小"], "small")
            self.assertEqual(data["助手设置"]["日志折叠"], "True")
            self.assertEqual(data["助手设置"]["日志高度"], "420")
            # 重新构造（模拟重启）：用户值优先于 DefaultSetting
            st2 = Setting(self._logger(), path)
            self.assertEqual(st2.get("助手设置", "卡片大小"), "small")
            self.assertEqual(st2.get("助手设置", "日志折叠"), "True")
            self.assertEqual(st2.get("助手设置", "日志高度"), "420")
            # 隐藏键写入的是临时 setting.ini，不碰项目根 setting.ini
            self.assertIn("卡片大小 = small", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
