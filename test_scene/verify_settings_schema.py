# -*- coding: utf-8 -*-
"""批次 D 回归：设置 schema 单一来源 + 校验/归一化。"""
from __future__ import annotations

import configparser
import logging
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core import config_schema as cs  # noqa: E402
from backend.core.setting_model import Setting  # noqa: E402


class SchemaContractTest(unittest.TestCase):
    def test_schema_matches_default_setting_keys(self):
        parser = configparser.ConfigParser()
        parser.optionxform = str
        parser.read(ROOT / "src" / "DefaultSetting.ini", encoding="utf-8")
        defaults = {key: parser.get("助手设置", key)
                    for key in parser.options("助手设置")}
        self.assertEqual(set(defaults), set(cs.SETTING_SCHEMA),
                         "DefaultSetting.ini 与 schema 键集合必须一致")
        for key, raw in defaults.items():
            self.assertEqual(cs.normalize_value(cs.SETTING_SCHEMA[key], raw),
                             raw, f"默认值 {key} 必须已归一化")

    def test_groups_cover_all_visible_fields_once(self):
        keys = [key for _title, group_keys in cs.SETTING_GROUPS
                for key in group_keys]
        self.assertEqual(len(keys), len(set(keys)), "分组不能重复声明字段")
        visible = {f.key for f in cs.SETTING_FIELDS if not f.hidden}
        hidden = {f.key for f in cs.SETTING_FIELDS if f.hidden}
        self.assertEqual(set(keys), visible,
                         "设置页分组只应覆盖非隐藏字段")
        self.assertTrue(hidden, "应存在内部 UI 状态隐藏字段")
        self.assertFalse(set(keys) & hidden, "隐藏字段不得出现在设置分组")

    def test_schema_payload_shape(self):
        payload = cs.schema_payload()
        self.assertEqual(payload["section"], "助手设置")
        self.assertTrue(payload["groups"])
        fields = [f for group in payload["groups"] for f in group["fields"]]
        visible = [f for f in cs.SETTING_FIELDS if not f.hidden]
        self.assertEqual(len(fields), len(visible),
                         "schema_payload 只暴露可见设置项")
        self.assertEqual({f["key"] for f in fields}, {f.key for f in visible})
        self.assertFalse({f["key"] for f in fields}
                         & {f.key for f in cs.SETTING_FIELDS if f.hidden})
        for field in fields:
            self.assertIn("kind", field)
            self.assertIn("default", field)
            self.assertIn("label", field)


class NormalizeTest(unittest.TestCase):
    def test_bool_aliases_and_reject(self):
        field = cs.SETTING_SCHEMA["任务通知"]
        for raw in ("true", "1", "YES", "on"):
            self.assertEqual(cs.normalize_value(field, raw), "True")
        for raw in ("false", "0", "no", "off"):
            self.assertEqual(cs.normalize_value(field, raw), "False")
        with self.assertRaises(ValueError):
            cs.normalize_value(field, "maybe")

    def test_int_clamps_range(self):
        field = cs.SETTING_SCHEMA["连点间隔"]
        self.assertEqual(cs.normalize_value(field, "10"), "20")
        self.assertEqual(cs.normalize_value(field, "99999"), "2000")
        with self.assertRaises(ValueError):
            cs.normalize_value(field, "abc")

    def test_choice_rejects_unknown(self):
        field = cs.SETTING_SCHEMA["结束后执行"]
        self.assertEqual(cs.normalize_value(field, "close_program"),
                         "close_program")
        with self.assertRaises(ValueError):
            cs.normalize_value(field, "close_emulator")

    def test_unknown_key_rejected(self):
        with self.assertRaises(ValueError):
            cs.validate_setting("助手设置", "不存在", "x")
        with self.assertRaises(ValueError):
            cs.validate_setting("其它节", "任务通知", "True")


class GeneratedUiSchemaTest(unittest.TestCase):
    def test_generated_ui_schema_matches_backend(self):
        from ui.views import settings_schema_generated as ui_schema
        visible = {k: f for k, f in cs.SETTING_SCHEMA.items() if not f.hidden}
        self.assertEqual(
            {f["key"] for sec in ui_schema.SETTING_SECTIONS for f in sec["fields"]},
            set(visible), "生成的设置页 schema 只包含非隐藏字段")
        self.assertEqual(set(ui_schema.HINTS), {k for k, f in visible.items() if f.hint})
        self.assertEqual(ui_schema.CHOICES,
                         {k: list(f.choices) for k, f in visible.items() if f.choices})
        self.assertFalse({k for k in cs.SETTING_SCHEMA if cs.SETTING_SCHEMA[k].hidden}
                         & {f["key"] for sec in ui_schema.SETTING_SECTIONS for f in sec["fields"]})

    def test_generated_ui_schema_has_all_groups(self):
        from ui.views import settings_schema_generated as ui_schema
        titles = [sec["title"] for sec in ui_schema.SETTING_SECTIONS]
        self.assertEqual(titles, [title for title, _keys in cs.SETTING_GROUPS])


class SettingWriteTest(unittest.TestCase):
    def test_set_normalizes_and_rejects_unknown(self):
        with tempfile.TemporaryDirectory(prefix="xuan_schema_") as tmp:
            path = Path(tmp) / "setting.ini"
            path.write_text("[助手设置]\r\n", encoding="utf-8")
            setting = Setting(logging.getLogger("schema"), path)
            setting.set("助手设置", "连点间隔", 5)
            self.assertEqual(setting.get("助手设置", "连点间隔"), "20")
            setting.set("助手设置", "结束后执行", "shutdown")
            self.assertEqual(setting.get("助手设置", "结束后执行"), "shutdown")
            with self.assertRaises(ValueError):
                setting.set("助手设置", "不存在", "x")
            with self.assertRaises(ValueError):
                setting.set("助手设置", "结束后执行", "close_emulator")


if __name__ == "__main__":
    unittest.main(verbosity=2)
