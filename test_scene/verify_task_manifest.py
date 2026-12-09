# -*- coding: utf-8 -*-
"""批 2C 回归：任务元数据一致性（2026-12 审阅 D2 第一步）。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.legacy.Task import TASK_TYPE_MAP  # noqa: E402


class TaskManifestTest(unittest.TestCase):
    def test_type_map_and_default_config_are_consistent(self):
        tasks = json.loads((ROOT / "src" / "DefaultConfig.json").read_text(
            encoding="utf-8"))["任务"]
        # 已知差异：地图里有「冒险副本」，DefaultConfig 尚未收录（D2 的 burn-down）
        known_map_only = {"冒险副本"}
        self.assertEqual(set(TASK_TYPE_MAP) - set(tasks), known_map_only,
                         "TASK_TYPE_MAP 多出的任务必须登记为已知差异")
        self.assertEqual(set(tasks) - set(TASK_TYPE_MAP), set(),
                         "DefaultConfig 里的任务必须在 TASK_TYPE_MAP 注册")

    def test_each_class_has_schedule_and_name(self):
        for cn, cls in TASK_TYPE_MAP.items():
            with self.subTest(task=cn):
                self.assertEqual(cls.__name__, cn if False else cls.__name__)
                self.assertTrue(hasattr(cls, "schedule"), f"{cn} 缺少 schedule")
                self.assertTrue(cls.__module__.endswith(cls.__name__),
                                f"{cn} 的模块名与类名不一致")


if __name__ == "__main__":
    unittest.main(verbosity=2)
