# -*- coding: utf-8 -*-
"""批 2A 回归：热更新失败自动还原（2026-12 审阅 A6）。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services.update_service import restore_hot_update_backup  # noqa: E402


class AutoRestoreTest(unittest.TestCase):
    def test_restores_overwritten_and_removes_new_backend_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backup = root / ".update_backup"
            (root / "backend").mkdir()
            (backup / "backend").mkdir(parents=True)
            (backup / "backend" / "a.py").write_text("OLD", encoding="utf-8")
            (root / "backend" / "a.py").write_text("NEW", encoding="utf-8")
            (root / "backend" / "new.py").write_text("NEWFILE", encoding="utf-8")

            restored, failed = restore_hot_update_backup(
                root, backup, ["backend/a.py", "backend/new.py"])
            self.assertEqual(failed, [])
            self.assertEqual(restored, 2)
            self.assertEqual((root / "backend" / "a.py").read_text(encoding="utf-8"), "OLD")
            self.assertFalse((root / "backend" / "new.py").exists())

    def test_database_bak_is_restored_only_when_planned(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backup = root / ".update_backup"
            backup.mkdir()
            (root / "src").mkdir()
            (root / "src" / "database.db").write_text("NEW", encoding="utf-8")
            (root / "src" / "database.db.bak").write_text("OLD", encoding="utf-8")
            restored, failed = restore_hot_update_backup(
                root, backup, ["src/database.db"])
            self.assertEqual(failed, [])
            self.assertGreaterEqual(restored, 1)
            self.assertEqual((root / "src" / "database.db").read_text(encoding="utf-8"), "OLD")

    def test_no_backup_reports_failure(self):
        restored, failed = restore_hot_update_backup(Path("."), None, [])
        self.assertEqual(restored, 0)
        self.assertTrue(failed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
