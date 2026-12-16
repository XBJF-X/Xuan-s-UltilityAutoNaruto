# -*- coding: utf-8 -*-
"""任务队列排序回归：状态 → 下次执行时间 → 优先级 → 创建时间 → 名称。"""
from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ui.widgets.task_list import TaskRow, sort_task_rows  # noqa: E402

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _row(name, status="waiting", *, next_at=None, priority=0, created=None,
         enabled=True, group="活动"):
    return TaskRow(name=name, group=group, priority=priority, status=status,
                   next_run="—", enabled=enabled,
                   next_execute_at=next_at, create_time_at=created)


class SortTaskRowsTest(unittest.TestCase):
    def test_status_order(self):
        rows = [
            _row("禁用", "disabled", enabled=False),
            _row("失败", "failed"),
            _row("等待", "waiting"),
            _row("就绪", "ready"),
            _row("执行", "running"),
        ]
        self.assertEqual([r.name for r in sort_task_rows(rows)],
                         ["执行", "就绪", "等待", "失败", "禁用"])

    def test_same_status_by_next_time(self):
        base = datetime(2026, 1, 1, 10, 0, 0)
        rows = [
            _row("晚", next_at=base + timedelta(minutes=10)),
            _row("早", next_at=base),
            _row("中", next_at=base + timedelta(minutes=5)),
        ]
        self.assertEqual([r.name for r in sort_task_rows(rows)], ["早", "中", "晚"])

    def test_missing_next_time_last(self):
        base = datetime(2026, 1, 1, 10, 0, 0)
        rows = [_row("无排期"), _row("有排期", next_at=base)]
        self.assertEqual([r.name for r in sort_task_rows(rows)], ["有排期", "无排期"])

    def test_same_time_by_priority_then_create_then_name(self):
        t = datetime(2026, 1, 1, 10, 0, 0)
        rows = [
            _row("B", next_at=t, priority=2, created=t),
            _row("A", next_at=t, priority=2, created=t),
            _row("低优先", next_at=t, priority=9, created=t),
            _row("早创建", next_at=t, priority=2, created=t - timedelta(days=1)),
        ]
        ordered = [r.name for r in sort_task_rows(rows)]
        # 先创建早；同创建时间按 Unicode 字典序 A < B；最后优先级大的
        self.assertEqual(ordered, ["早创建", "A", "B", "低优先"])

    def test_disabled_with_old_next_time_still_last(self):
        old = datetime(2020, 1, 1)
        rows = [
            _row("禁用但旧时间", "waiting", next_at=old, enabled=False),
            _row("等待", "waiting", next_at=datetime(2030, 1, 1)),
        ]
        self.assertEqual([r.name for r in sort_task_rows(rows)],
                         ["等待", "禁用但旧时间"])

    def test_unknown_status_falls_back_to_waiting_rank(self):
        rows = [_row("未知", "mystery"), _row("就绪", "ready")]
        self.assertEqual([r.name for r in sort_task_rows(rows)], ["就绪", "未知"])


class DetailQueueSortTest(unittest.TestCase):
    def test_detail_page_loads_sorted_queue(self):
        try:
            from PySide6.QtWidgets import QApplication
            from ui.views.detail import DetailPage
            from ui.resources import theme
        except Exception:
            self.skipTest("未安装 PySide6")

        app = QApplication.instance() or QApplication([])
        theme.set_palette("light")
        page = DetailPage()
        try:
            t = datetime(2026, 1, 1, 10, 0, 0)
            rows = [
                _row("等待后", "waiting", next_at=t + timedelta(hours=1)),
                _row("执行", "running", next_at=t),
                _row("等待先", "waiting", next_at=t),
                _row("禁用", "disabled", enabled=False),
            ]
            page.load_tasks(rows)
            ordered = [page.task_model.row_at(i).name
                       for i in range(page.task_model.rowCount())]
            # 任务树/队列分工：队列只列启用任务；禁用任务仍在任务树中可见
            self.assertEqual(ordered, ["执行", "等待先", "等待后"])
            self.assertFalse(hasattr(page, "show_disabled"))
        finally:
            page.deleteLater()
            app.processEvents()


class TreeRefreshTest(unittest.TestCase):
    def _page(self):
        try:
            from PySide6.QtWidgets import QApplication
            from ui.views.detail import DetailPage
            from ui.resources import theme
        except Exception:
            self.skipTest("未安装 PySide6")
        app = QApplication.instance() or QApplication([])
        theme.set_palette("light")
        return app, DetailPage()

    def _rows(self, status="waiting"):
        return [
            _row("任务A", status, priority=1),
            _row("任务B", "waiting", priority=2),
            _row("任务C", "waiting", priority=3),
        ]

    def test_status_only_update_does_not_rebuild_tree(self):
        app, page = self._page()
        try:
            page.load_tasks(self._rows())
            item = page.tree.topLevelItem(0)
            changed = self._rows()
            changed[0].status = "running"
            page.update_tasks(changed)
            self.assertIs(page.tree.topLevelItem(0), item,
                          "只有状态变化时不得 clear 重建任务树")
        finally:
            page.deleteLater()
            app.processEvents()

    def test_enabled_change_rebuilds_tree(self):
        app, page = self._page()
        try:
            page.load_tasks(self._rows())
            item = page.tree.topLevelItem(0)
            changed = self._rows()
            changed[1].enabled = False
            changed[1].status = "disabled"
            page.update_tasks(changed)
            self.assertIsNot(page.tree.topLevelItem(0), item,
                             "启用状态变化需要重建树")
        finally:
            page.deleteLater()
            app.processEvents()

    def test_queue_selection_preserved_on_status_update(self):
        app, page = self._page()
        try:
            page.load_tasks(self._rows())
            page.task_list.setCurrentIndex(page.task_model.index(1, 0))
            selected = page.current_task_name()
            self.assertIsNotNone(selected)
            changed = self._rows()
            changed[0].status = "running"
            page.update_tasks(changed)
            self.assertEqual(page.current_task_name(), selected,
                             "快照状态更新不能丢失任务队列当前选中项")
        finally:
            page.deleteLater()
            app.processEvents()


if __name__ == "__main__":
    unittest.main(verbosity=2)
