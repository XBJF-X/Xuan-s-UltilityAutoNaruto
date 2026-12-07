# -*- coding: utf-8 -*-
"""回归：日志面板「连续重复行折叠」+ 开「调试模式」前的风险确认。

对应 `docs/v18-日志优化计划.md` 的 G2（风险确认）与 G4（重复折叠）——
Vue 版做过，Qt 重写后需要在新面板上补齐（统一待办 L1/L2）。

折叠是**纯展示层**：文件日志与缓存必须保持全量，所以这里同时断言
"源模型行数不变、只改渲染行数"。
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QApplication

    _HAS_QT = True
except Exception:                                   # pragma: no cover
    _HAS_QT = False


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class LogFoldTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _view(self, levels=None):
        from ui.widgets.log_view import LogView

        view = LogView(title="t")
        self.addCleanup(view.deleteLater)
        if levels:
            for level in levels:
                view._chips[level].setChecked(True)
        return view

    def test_consecutive_rows_fold_into_one(self):
        view = self._view()
        for _ in range(5):
            view.append("INFO", "重复行", 0.0)
        view.append("INFO", "另一条", 0.0)
        for _ in range(3):
            view.append("WARNING", "重复行", 0.0)

        self.assertEqual(view.model.rowCount(), 9, "源模型必须保留全部 9 行（文件/缓存不动）")
        self.assertEqual(view.proxy.rowCount(), 3, "视图只剩 3 行：5×重复 / 1 / 3×重复")
        from ui.widgets.log_view import FOLD_COUNT_ROLE

        counts = [view.proxy.data(view.proxy.index(r, 0), FOLD_COUNT_ROLE)
                  for r in range(view.proxy.rowCount())]
        self.assertEqual(counts, [5, 1, 3])

    def test_non_adjacent_identical_rows_do_not_merge(self):
        view = self._view()
        for level in ("INFO", "INFO", "WARNING", "INFO"):
            view.append(level, "同一句", 0.0)
        self.assertEqual(view.proxy.rowCount(), 3, "只合并**连续**相同行，时序不能乱")

    def test_expand_and_collapse(self):
        view = self._view()
        for _ in range(4):
            view.append("INFO", "刷屏", 0.0)
        self.assertEqual(view.proxy.rowCount(), 1)
        self.assertTrue(view.proxy.is_folded(0))

        self.assertTrue(view.proxy.toggle_expand(0))
        self.assertEqual(view.proxy.rowCount(), 4, "展开后能看到原始 4 行")
        self.assertFalse(view.proxy.is_folded(0))

        self.assertTrue(view.proxy.toggle_expand(0))
        self.assertEqual(view.proxy.rowCount(), 1, "再点收起")

    def test_original_lines_gives_verbatim_rows(self):
        view = self._view()
        for _ in range(3):
            view.append("INFO", "原文", 0.0)
        lines = view.proxy.original_lines(0)
        self.assertEqual(len(lines), 3)
        self.assertTrue(all("原文" in line for line in lines))

    def test_copy_selected_expands_folded_group(self):
        from PySide6.QtCore import QItemSelectionModel

        view = self._view()
        for _ in range(3):
            view.append("INFO", "重复原文", 0.0)
        view.append("INFO", "单独一条", 0.0)

        selection = view.view.selectionModel()
        selection.select(view.proxy.index(0, 0), QItemSelectionModel.SelectionFlag.Select)
        text = view.selected_text()
        self.assertEqual(len(text.splitlines()), 3, "复制折叠行要给展开后的 3 条原文")

    def test_filter_rebuilds_folds(self):
        view = self._view()
        view.append("INFO", "重复", 0.0)
        view.append("INFO", "重复", 0.0)
        view.append("WARNING", "重复", 0.0)
        view.append("WARNING", "重复", 0.0)
        self.assertEqual(view.proxy.rowCount(), 2)

        view.search.setText("重复")          # 不改变结果，但要走一遍过滤
        self.assertEqual(view.proxy.rowCount(), 2)

        view.search.setText("不存在的关键词")
        self.assertEqual(view.proxy.rowCount(), 0)
        view.search.setText("")
        self.assertEqual(view.proxy.rowCount(), 2)

    def test_append_is_incremental_not_reset(self):
        """追加只在折叠计数变化时发 dataChanged，不能整表 reset（会打断选中/滚动）。"""
        view = self._view()
        view.append("INFO", "a", 0.0)

        resets = {"n": 0}
        view.proxy.modelReset.connect(lambda: resets.__setitem__("n", resets["n"] + 1))
        for _ in range(10):
            view.append("INFO", "a", 0.0)
        self.assertEqual(resets["n"], 0, "连续追加 10 条不该触发 modelReset")
        self.assertEqual(view.proxy.rowCount(), 1)

    def test_clear_resets_both(self):
        view = self._view()
        for _ in range(4):
            view.append("INFO", "x", 0.0)
        view.clear()
        self.assertEqual(view.model.rowCount(), 0)
        self.assertEqual(view.proxy.rowCount(), 0)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class DebugModeConfirmTest(unittest.TestCase):
    """开调试模式必须先过风险确认（默认取消）。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _window(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        self.addCleanup(window.deleteLater)
        return window

    class _FakeHttp(QObject):
        json_ready = Signal(str, object)
        failed = Signal(str, str)

        def __init__(self):
            super().__init__()
            self.calls = []

        def put(self, path, payload=None, timeout=None):
            self.calls.append((path, payload))

        def get(self, path, timeout=None):
            self.calls.append((path, None))

    def _prepare(self, window):
        card = window._all_cards[0]
        window._detail_cid = card.id
        window._config_detail[card.id] = {"setting_dics": {"调试模式": 0, "保存截图": 0}}
        window._http = self._FakeHttp()
        return card

    def test_cancel_keeps_debug_off(self):
        from unittest.mock import patch

        window = self._window()
        self._prepare(window)
        with patch("ui.dialogs.confirm.confirm_debug_mode", return_value=False) as spy:
            window._on_detail_field_changed("调试模式", True)
        self.assertTrue(spy.called, "开调试模式必须弹风险确认")
        self.assertEqual(window._http.calls, [], "取消后不能写盘")
        self.assertEqual(window._config_detail[window._detail_cid]["setting_dics"]["调试模式"], 0)
        self.assertFalse(window.detail.debug_switch.isChecked(), "开关要拨回关闭")
        texts = [r.message for r in window.main_logs.model._rows]
        self.assertTrue(any("取消开启调试模式" in t for t in texts), texts)

    def test_confirm_writes_debug_on(self):
        from unittest.mock import patch

        window = self._window()
        self._prepare(window)
        with patch("ui.dialogs.confirm.confirm_debug_mode", return_value=True):
            window._on_detail_field_changed("调试模式", True)
        self.assertEqual(len(window._http.calls), 1)
        path, payload = window._http.calls[0]
        self.assertTrue(path.endswith("/setting"))
        self.assertEqual(payload, {"key": "调试模式", "value": 1})

    def test_turning_off_does_not_ask(self):
        from unittest.mock import patch

        window = self._window()
        card = self._prepare(window)
        window._config_detail[card.id]["setting_dics"]["调试模式"] = 1
        with patch("ui.dialogs.confirm.confirm_debug_mode", return_value=False) as spy:
            window._on_detail_field_changed("调试模式", False)
        self.assertFalse(spy.called, "关闭调试模式不需要确认")
        self.assertEqual(len(window._http.calls), 1)
        self.assertEqual(window._http.calls[0][1], {"key": "调试模式", "value": 0})

    def test_other_switch_does_not_ask(self):
        from unittest.mock import patch

        window = self._window()
        self._prepare(window)
        with patch("ui.dialogs.confirm.confirm_debug_mode", return_value=False) as spy:
            window._on_detail_field_changed("保存截图", True)
        self.assertFalse(spy.called, "只有调试模式需要风险确认")
        self.assertEqual(len(window._http.calls), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
