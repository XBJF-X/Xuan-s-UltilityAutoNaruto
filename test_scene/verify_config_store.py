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
        finally:
            win.close()
            win.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
