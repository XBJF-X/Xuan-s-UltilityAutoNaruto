# -*- coding: utf-8 -*-
"""回归：日志面板「不省略 / 不折叠 / 多行完整显示」+ 开「调试模式」前的风险确认。

2026-12-08 用户反馈：
* 日志不再省略，超出长度也不再省略，自动多行全部显示，不再需要展开；
* 停止调度器时日志时间一直在变、顺序不连续；排查发现旧实现的 `LogRow.clock`
  对 ts=0 每次重绘都用 `time.time()` 造成假时间跳变；重复行折叠机制一并移除，
  现在源模型每行 ↔ 视图每行。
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

    def test_all_rows_visible_without_folding(self):
        view = self._view()
        for _ in range(5):
            view.append("INFO", "重复行", 0.0)
        view.append("INFO", "另一条", 0.0)
        for _ in range(3):
            view.append("WARNING", "重复行", 0.0)
        self.assertEqual(view.model.rowCount(), 9, "源模型保留全部日志")
        self.assertEqual(view.proxy.rowCount(), 9,
                         "不再折叠：视图行数必须等于源日志行数（用户要求全部显示）")

    def test_duplicate_rows_each_visible(self):
        view = self._view()
        for _ in range(4):
            view.append("INFO", "刷屏", 0.0)
        self.assertEqual(view.proxy.rowCount(), 4,
                         "连续重复日志也原样显示，不再 ×N 折叠")

    def test_long_message_is_multiline_not_elided(self):
        view = self._view()
        view.resize(420, 300)
        view.show()
        view.append("WARNING", "这是一条很长的日志，" * 20, 0.0)
        view.append("ERROR", "多行日志第一行\n第二行内容\n第三行内容", 0.0)
        from PySide6.QtWidgets import QApplication

        QApplication.processEvents()
        delegate = view.view.itemDelegate()
        index = view.proxy.index(0, 0)
        height = view.view.sizeHintForIndex(index).height()
        self.assertGreater(height, 32, "长日志应自动换行并增加行高，而不是省略")
        self.assertIsNotNone(delegate)
        # 多行文本至少 3 行高
        h2 = view.view.sizeHintForIndex(view.proxy.index(1, 0)).height()
        self.assertGreaterEqual(h2, 60)
        # 无空格长串也要能强制换行，不能横向裁掉
        view.append("INFO", "A" * 400, 0.0)
        view.show()
        from PySide6.QtWidgets import QApplication
        QApplication.processEvents()
        h3 = view.view.sizeHintForIndex(view.proxy.index(2, 0)).height()
        self.assertGreater(h3, 32, "无空格长日志也要自动换行显示完整（TextWrapAnywhere）")

    def test_clock_is_stable_when_ts_missing(self):
        from ui.widgets.log_view import LogRow

        row = LogRow("INFO", "无时间戳日志", 0.0)
        first = row.clock
        self.assertGreater(row.ts, 0, "ts=0 时应在创建时固定当前时间")
        import time as _time

        _time.sleep(0.01)
        self.assertEqual(row.clock, first, "同一条日志的时间不能每次显示都变化")

    def test_clock_carries_date_without_year(self):
        """日志面板时间带日期（不带年），便于区分今天/昨天日志。"""
        import time as _time

        from ui.widgets.log_view import LogRow

        ts = _time.mktime((2026, 12, 17, 5, 6, 21, 0, 0, -1))
        row = LogRow("INFO", "带日期", ts)
        self.assertEqual(row.clock, "12-17 05:06:21")
        self.assertNotIn("2026", row.clock, "时间戳不带年份")
        self.assertRegex(row.clock, r"^\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_time_column_wide_enough_for_dated_clock(self):
        from PySide6.QtGui import QFontMetrics
        from PySide6.QtWidgets import QStyleOptionViewItem

        from ui.widgets.log_view import CLOCK_WIDTH_SAMPLE, LogDelegate

        delegate = LogDelegate()
        option = QStyleOptionViewItem()
        self.assertGreaterEqual(
            delegate._time_width(option),
            QFontMetrics(delegate._time_font(option)).horizontalAdvance(
                CLOCK_WIDTH_SAMPLE),
            "时间列宽必须容纳 MM-DD HH:MM:SS，避免日期被裁切/压到正文")

    def test_filter_keeps_all_matching_rows(self):
        view = self._view()
        view.append("INFO", "重复", 0.0)
        view.append("INFO", "重复", 0.0)
        view.append("WARNING", "重复", 0.0)
        self.assertEqual(view.proxy.rowCount(), 3)
        view.search.setText("重复")
        self.assertEqual(view.proxy.rowCount(), 3)
        view.search.setText("不存在")
        self.assertEqual(view.proxy.rowCount(), 0)
        view.search.setText("")
        self.assertEqual(view.proxy.rowCount(), 3)

    def test_append_is_incremental_not_reset(self):
        view = self._view()
        view.append("INFO", "a", 0.0)
        resets = {"n": 0}
        view.proxy.modelReset.connect(lambda: resets.__setitem__("n", resets["n"] + 1))
        for _ in range(10):
            view.append("INFO", "a", 0.0)
        self.assertEqual(resets["n"], 0, "连续追加不该整表 reset")
        self.assertEqual(view.proxy.rowCount(), 11)

    def test_history_merge_orders_by_timestamp_and_dedupes(self):
        from ui.widgets.log_view import LogRow

        view = self._view()
        view.append("INFO", "实时最新", 300.0)
        view.merge_rows([
            LogRow("INFO", "历史一", 100.0),
            LogRow("INFO", "历史二", 200.0),
            LogRow("INFO", "历史一", 100.0),   # 重复历史（重连补发）
        ])
        messages = [row.message for row in view.model.rows()]
        self.assertEqual(messages, ["历史一", "历史二", "实时最新"],
                         "补历史后必须按时间归并，不能把旧日志追加到实时日志后面")
        self.assertEqual(len(messages), 3, "重复历史只保留一条")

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
        window.detail.logs.clear()
        window.main_logs.clear()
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
        texts = [r.message for r in window.detail.logs.model._rows]
        self.assertTrue(any("取消开启调试模式" in t for t in texts), texts)
        self.assertEqual(window.main_logs.model._rows, [],
                         "配置级日志不能进主程序日志")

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
