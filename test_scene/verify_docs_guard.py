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
        # memory-bank/ 是本地记忆库（.gitignore 忽略），CI 干净检出没有；
        # 文档约束只在本地存在时校验，避免 CI 因缺失本地文件误红。
        path = ROOT / "memory-bank" / "techContext.md"
        if not path.is_file():
            self.skipTest("memory-bank/ 未跟踪（本地记忆库），跳过本地文档约束")
        text = path.read_text(encoding="utf-8")
        self.assertIn("PySide6", text)
        self.assertNotIn("pywebview（Windows 上为 WebView2", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
