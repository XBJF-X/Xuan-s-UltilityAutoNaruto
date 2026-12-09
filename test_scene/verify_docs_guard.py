# -*- coding: utf-8 -*-
"""批 3 回归：文档提到的守护测试必须存在 + Qt-only 文档不再漂移。"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class DocsGuardTest(unittest.TestCase):
    def test_referenced_verify_scripts_exist(self):
        missing = []
        # 只检查 ADR（当前维护文档）；历史计划文档允许引用已删除脚本
        docs = sorted((ROOT / "docs" / "adr").glob("*.md"))
        for doc in docs:
            text = doc.read_text(encoding="utf-8", errors="ignore")
            for name in set(re.findall(r"verify_[A-Za-z0-9_]+\.py", text)):
                if not (ROOT / "test_scene" / name).exists():
                    missing.append(f"{doc.name}: {name}")
        self.assertEqual(missing, [], "docs 引用的 verify_*.py 必须真实存在")

    def test_tech_context_is_qt_only(self):
        text = (ROOT / "memory-bank" / "techContext.md").read_text(encoding="utf-8")
        self.assertIn("PySide6", text)
        self.assertNotIn("pywebview（Windows 上为 WebView2", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
