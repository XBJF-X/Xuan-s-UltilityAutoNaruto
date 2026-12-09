# -*- coding: utf-8 -*-
"""批 3 回归：项目元数据 / 死依赖审计（2026-12 审阅 F2）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class ProjectMetadataTest(unittest.TestCase):
    def test_pyproject_exists_with_dev_extras(self):
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("[project]", text)
        self.assertIn("pytest", text)
        self.assertIn("[project.optional-dependencies]", text)

    def test_dead_runtime_dependencies_removed(self):
        req = (ROOT / "backend" / "requirements.txt").read_text(encoding="utf-8")
        self.assertNotIn("pywebview", req)
        self.assertNotIn("pythonnet", req)


if __name__ == "__main__":
    unittest.main(verbosity=2)
