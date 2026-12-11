# -*- coding: utf-8 -*-
"""批 2D 回归：ConfigStore 纯状态仓（2026-12 审阅 B1）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ui.state.config_store import ConfigStore  # noqa: E402


class _Card:
    def __init__(self, cid):
        self.id = cid


class ConfigStoreTest(unittest.TestCase):
    def test_state_roundtrip(self):
        store = ConfigStore([_Card("C1")])
        self.assertIs(store.card("C1"), store.cards[0])
        store.set_snapshot({"config_id": "C1", "running": True})
        self.assertTrue(store.snapshots["C1"]["running"])
        store.set_config_tasks("C1", {"任务A": {}})
        self.assertIn("任务A", store.tasks_for("C1"))
        store.set_config_detail("C1", {"id": "C1"})
        self.assertEqual(store.detail_for("C1")["id"], "C1")

    def test_set_cards_replaces(self):
        store = ConfigStore()
        store.set_cards([_Card("C1"), _Card("C2")])
        self.assertEqual([c.id for c in store.cards], ["C1", "C2"])

    def test_ui_state_direct_fields(self):
        store = ConfigStore([_Card("C1")])
        state = store.ui_state("C1")
        state.launch_phase = "running"
        self.assertEqual(store.ui_state("C1", create=False).launch_phase, "running")
        state.was_running = True
        self.assertTrue(store.ui_state("C1").was_running)
        state.runtime_state = {"emulator": True, "game": True}
        self.assertTrue(store.ui_state("C1").runtime_state["game"])
        state.lifecycle_polls = 0
        self.assertEqual(store.ui_state("C1").lifecycle_polls, 0)


class ConfigFieldViewGuardTest(unittest.TestCase):
    def test_field_views_removed(self):
        root = Path(__file__).resolve().parent.parent
        for rel in ("ui/state/config_ui_state.py", "ui/state/config_store.py",
                    "ui/app.py"):
            src = (root / rel).read_text(encoding="utf-8")
            self.assertNotIn("ConfigFieldView", src, rel)
            self.assertNotIn("field_view(", src, rel)


class MainWindowStoreTest(unittest.TestCase):
    def test_mainwindow_uses_store_for_four_caches(self):
        try:
            from PySide6.QtWidgets import QApplication  # noqa: F401
        except Exception:
            self.skipTest("未安装 PySide6")
        from ui.app import MainWindow, build_app

        build_app(["test"])
        win = MainWindow(demo=True)
        try:
            self.assertIs(win._all_cards, win._store.cards)
            self.assertIs(win._snapshots, win._store.snapshots)
            self.assertIs(win._config_tasks, win._store.config_tasks)
            self.assertIs(win._config_detail, win._store.config_detail)
            # v0.19：每配置 UI 瞬态状态统一进 ConfigStore.ui_states
            card = win._all_cards[0]
            ui_state = win._store.ui_state(card.id)
            ui_state.launch_phase = "running"
            ui_state.runtime_state = {"emulator": True}
            ui_state.was_running = True
            ui_state.limit_shown = True
            self.assertEqual(win._store.ui_state(card.id).launch_phase, "running")
            self.assertEqual(win._store.ui_state(card.id).runtime_state["emulator"], True)
            self.assertTrue(win._store.ui_state(card.id).was_running)
            self.assertTrue(win._store.ui_state(card.id).limit_shown)
        finally:
            win.close()
            win.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
