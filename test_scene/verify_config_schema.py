# -*- coding: utf-8 -*-
"""批次 D2 回归：DefaultConfig 顶层键 schema + 归一化。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core import config_schema as cs  # noqa: E402


class ConfigSchemaContractTest(unittest.TestCase):
    def test_schema_matches_default_config_keys(self):
        data = json.loads((ROOT / "src" / "DefaultConfig.json").read_text(
            encoding="utf-8"))
        self.assertEqual(set(data), set(cs.CONFIG_SCHEMA),
                         "DefaultConfig.json 与 config schema 键集合必须一致")
        for key, field in cs.CONFIG_SCHEMA.items():
            if not field.writable:
                continue
            value = data[key]
            normalized = cs.normalize_config_value(key, value)
            self.assertEqual(normalized, value, f"{key} 默认值应已归一化")

    def test_normalize_types_and_ranges(self):
        self.assertNotIn("扫描间隔", cs.CONFIG_SCHEMA,
                         "旧「扫描间隔」配置项应已移除（扫描循环固定 1000ms）")
        with self.assertRaises(ValueError):
            cs.normalize_config_value("扫描间隔", 1000)
        self.assertEqual(cs.normalize_config_value("配置类型", "临时"), "临时")
        with self.assertRaises(ValueError):
            cs.normalize_config_value("配置类型", "动态")
        with self.assertRaises(ValueError):
            cs.normalize_config_value("截图模式", "x")
        for mode in (0, 2, 3, 4):
            self.assertEqual(cs.normalize_config_value("截图模式", mode), mode)
        with self.assertRaises(ValueError):
            cs.normalize_config_value("截图模式", 1)
        with self.assertRaises(ValueError):
            cs.normalize_config_value("截图模式", 99)
        self.assertEqual(cs.normalize_config_value("串口", 123), "123")

    def test_secret_and_unknown(self):
        self.assertEqual(cs.normalize_config_value("二级密码", "123456"), "123456")
        with self.assertRaises(ValueError):
            cs.normalize_config_value("二级密码", "123")
        with self.assertRaises(ValueError):
            cs.normalize_config_value("不存在", 1)

    def test_read_only_keys_rejected_by_generic_setter(self):
        for key in ("任务", "键位", "任务预设队列", "配置文件版本", "预约启动",
                    "任务错误记录"):
            with self.assertRaises(ValueError):
                cs.normalize_config_value(key, [] if key != "任务" else {})
        with self.assertRaises(ValueError):
            cs.validate_config_setting("任务预设队列", ["任务A"])
        with self.assertRaises(ValueError):
            cs.validate_config_setting("任务错误记录", [])
        self.assertNotIn("任务执行顺序", cs.CONFIG_SCHEMA,
                         "旧任务执行顺序已移除，只保留任务预设队列")

    def test_failure_records_field_schema(self):
        """任务错误记录：DefaultConfig 空列表 + schema 只读列表（专用持久化层写）。"""
        data = json.loads((ROOT / "src" / "DefaultConfig.json").read_text(
            encoding="utf-8"))
        self.assertEqual(data.get("任务错误记录"), [])
        field = cs.CONFIG_SCHEMA["任务错误记录"]
        self.assertEqual(field.kind, cs.KIND_LIST)
        self.assertFalse(field.writable, "只能由错误条幅持久化层写入")

    def test_schedule_field_schema(self):
        """预约启动：DefaultConfig 默认空列表 + schema 只读列表字段（专用服务写）。"""
        data = json.loads((ROOT / "src" / "DefaultConfig.json").read_text(
            encoding="utf-8"))
        self.assertEqual(data.get("预约启动"), [])
        field = cs.CONFIG_SCHEMA["预约启动"]
        self.assertEqual(field.kind, cs.KIND_LIST)
        self.assertFalse(field.writable, "只能由预约服务写入，禁止通用 setting 接口")
        # 条目 schema 显式列出，供读取/校验/文档对齐
        self.assertEqual(tuple(cs.SCHEDULE_ENTRY_FIELDS),
                         ("id", "mode", "at", "start_scheduler", "created_at"))
        self.assertEqual(cs.SCHEDULE_ENTRY_SCHEMA["mode"]["choices"],
                         ("once", "daily"))
        self.assertTrue(cs.SCHEDULE_ENTRY_SCHEMA["id"]["required"])
        self.assertTrue(cs.SCHEDULE_ENTRY_SCHEMA["at"]["required"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
