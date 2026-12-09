# -*- coding: utf-8 -*-
"""批 1 回归：CI 与仓库形态同源（2026-12 架构审阅 A1）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class CiContractTest(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(
            encoding="utf-8")

    def test_frontend_job_and_npm_are_gone(self):
        self.assertNotIn("working-directory: frontend", self.text)
        self.assertNotIn("npm install", self.text)
        self.assertNotIn("\n  frontend:\n", self.text)

    def test_backend_job_covers_qt_and_ruff(self):
        self.assertIn("ruff check backend ui scripts", self.text)
        self.assertIn("verify_qt_widgets_smoke.py", self.text)
        self.assertIn("QT_QPA_PLATFORM: offscreen", self.text)

    def test_weekly_schedule_exists(self):
        self.assertIn("schedule:", self.text)
        self.assertIn("cron:", self.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
