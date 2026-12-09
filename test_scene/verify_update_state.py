# -*- coding: utf-8 -*-
"""更新/回滚单一状态回归（v0.19 状态一致性重构）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.update_state import (  # noqa: E402
    STATUS_LOCK, UPDATE_STATUS, update_state,
)


class UpdateStateTest(unittest.TestCase):
    def setUp(self):
        update_state.reset()

    def tearDown(self):
        update_state.reset()

    def test_view_is_backed_by_single_state(self):
        self.assertIs(UPDATE_STATUS._state, update_state)
        with STATUS_LOCK:
            UPDATE_STATUS.update({"running": True, "phase": "downloading",
                                  "percent": 42})
        self.assertTrue(update_state.get("running"))
        self.assertEqual(update_state.snapshot()["phase"], "downloading")
        self.assertEqual(dict(UPDATE_STATUS)["percent"], 42)

    def test_rollback_and_update_share_state(self):
        from backend.services import rollback_service, update_service

        rollback_service._set_status(running=True, mode="rollback",
                                     phase="extracting", percent=5)
        snap = update_service.update_status_snapshot()
        self.assertTrue(snap["running"])
        self.assertEqual(snap["mode"], "rollback")
        self.assertTrue(rollback_service._is_running())
        self.assertEqual(rollback_service.status_snapshot()["phase"], "extracting")

    def test_unknown_field_ignored(self):
        update_state.update(no_such_field=1, percent=3)
        self.assertNotIn("no_such_field", update_state.snapshot())


if __name__ == "__main__":
    unittest.main(verbosity=2)
