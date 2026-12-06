# -*- coding: utf-8 -*-
"""Qt UI 冒烟 + 主题 token + WS 协议解析（M2 交付物）。

三个层次各钉住一部分（全部离线，``QT_QPA_PLATFORM=offscreen``，不需要模拟器/后端）：

1. **主题不走样**：``theme.COLORS`` 的 token 与 docs/ui-qt-full-rewrite-plan.md 附录 A
   的记录一致（主色 #1677ff / 底 #fafafa / 边框 #e8e8e8 / 字号基准 15px）；
   改样式必须同时改文档，防止"实现和方案悄悄分叉"。
2. **壳能起来**：offscreen 构造主窗、双模式切换换卡片、卡片角标随状态变化、
   15 个图标资源齐备且能染色成 QIcon。
3. **协议解析正确**：``normalize_frame`` 对 v1 信封 / legacy 数组帧 / 单条 log /
   未知类型（必须忽略）四种输入的行为，以及历史日志去重键与 Vue 版一致。

CI 没有装 PySide6 时整文件 SKIP（CI 装依赖在 M8 之后，见方案 §6）。
"""
import os
import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    import PySide6  # noqa: F401
    _HAS_QT = True
except ImportError:  # pragma: no cover - CI 未装 PySide6 时整文件跳过
    _HAS_QT = False


class ThemeTokenTest(unittest.TestCase):
    """token 与方案文档附录 A 必须一致。"""

    def setUp(self):
        from ui.resources import theme
        self.theme = theme

    def test_primary_palette(self):
        c = self.theme.COLORS
        self.assertEqual(c["primary"], "#1677ff", "主色取自现有前端（出现 11 次）")
        self.assertEqual(c["page_bg"], "#fafafa")
        self.assertEqual(c["border"], "#e8e8e8")
        self.assertEqual(c["primary_bg"], "#e6f4ff")
        self.assertEqual(c["danger"], "#e53935")
        self.assertEqual(c["warning"], "#f0a020")
        self.assertEqual(c["success"], "#52c41a")

    def test_font_scale_matches_app_vue(self):
        # App.vue 的 themeOverrides：mini 12 / tiny 13 / small 14 / medium 15 / large 17 / huge 20
        self.assertEqual(
            self.theme.FONT_SIZE,
            {"mini": 12, "tiny": 13, "small": 14, "medium": 15, "large": 17, "huge": 20},
        )
        self.assertEqual(self.theme.FONT_FAMILY, "Microsoft YaHei UI")

    def test_qss_renders_with_tokens(self):
        qss = self.theme.qss()
        self.assertGreater(len(qss), 1500, "QSS 太短，可能模板没渲染")
        for token in ("#1677ff", "#fafafa", "#e8e8e8", "Microsoft YaHei UI", "15px"):
            self.assertIn(token, qss, f"QSS 缺少 token {token}")
        self.assertNotIn("%(", qss, "QSS 里残留未替换的占位符")


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 冒烟")
class WidgetSmokeTest(unittest.TestCase):
    """主窗、双模式、卡片状态、图标。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_window_and_cards(self):
        from ui.app import MainWindow
        win = MainWindow(demo=True)
        try:
            self.assertEqual(win.tabs.current, "account")
            self.assertEqual(win.home.model().rowCount(), 5, "账号配置模式应有 5 张卡")
            win.tabs.set_current("preset")
            self.assertEqual(win.tabs.current, "preset")
            self.assertEqual(win.home.model().rowCount(), 1, "任务预设模式应有 1 张卡")
            self.assertIn("新建任务预设", win.new_btn.text())
        finally:
            win.close()
            win.deleteLater()

    def test_card_badge_follows_state(self):
        """卡片角标文案 + 用自绘 delegate 逐状态实绘（不是 QWidget，没有 badge 控件）。"""
        from PySide6.QtGui import QPainter, QPixmap
        from ui.widgets.cards import (
            CARD_H, CARD_W, STATE_BADGE, CardData, draw_card,
        )
        for state, (text, tag) in STATE_BADGE.items():
            with self.subTest(state=state):
                self.assertTrue(text, "角标文案不能为空")
                self.assertIn(tag, ("success", "info", "warning", "error", "idle"))
                pm = QPixmap(CARD_W, CARD_H)
                pm.fill()
                painter = QPainter(pm)
                draw_card(painter, pm.rect(), CardData("Config_X", "测试", "account", state),
                          hovered=True)
                painter.end()
                self.assertFalse(pm.isNull())

    def test_no_fallback_glyphs_in_ui_strings(self):
        """禁止在界面文案里用 ● ○ ◐ ⏸ 这类字形。

        Microsoft YaHei UI 缺这些字形 → Qt 触发字体回退，实测一次性多占 ~100MB
        （docs/ui-qt-full-rewrite-plan.md §10.8）。状态点一律用 QPainter 画。
        """
        from ui.app import TopBar
        from ui.widgets.cards import STATE_BADGE

        banned = "●○◐⏸✓✔"
        for state, (text, _tag) in STATE_BADGE.items():
            for ch in banned:
                self.assertNotIn(ch, text, f"状态 {state} 的角标文案含回退字形")
        bar = TopBar()
        try:
            for ch in banned:
                self.assertNotIn(ch, bar.conn.text(), "连接状态文案含回退字形")
        finally:
            bar.deleteLater()

    def test_cover_16_by_9(self):
        from ui.widgets.cards import CARD_W, COVER_H

        self.assertAlmostEqual(COVER_H / (CARD_W - 2), 9 / 16, places=1,
                               msg="封面必须接近 16:9（对齐模拟器画面）")

    def test_icons_available_and_tinted(self):
        from ui.resources import icons
        from ui.resources.theme import COLORS
        names = ["RefreshOutlined", "CameraOutlined", "SettingsOutlined",
                 "SystemUpdateOutlined", "FolderOpenOutlined", "HubOutlined",
                 "HelpOutlineOutlined", "AddOutlined", "DeleteOutlined",
                 "PlayArrowOutlined"]
        for name in names:
            with self.subTest(icon=name):
                self.assertTrue(icons.available(name), f"缺少图标 {name}.svg")
                ico = icons.icon(name, COLORS["primary"], 20)
                self.assertFalse(ico.isNull(), f"图标 {name} 渲染失败")
                self.assertFalse(ico.pixmap(20, 20).isNull())

    def test_close_stops_nothing_in_demo(self):
        """demo 模式没有连后端，closeEvent 不能报错（回归：曾经的 None 分支）。"""
        from ui.app import MainWindow
        win = MainWindow(demo=True)
        win.close()
        win.deleteLater()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 冒烟")
class DetailPageTest(unittest.TestCase):
    """二级页：卡片进入、任务队列、日志流（现代 delegate 版）。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_detail_loads_card_and_tasks(self):
        from ui.views.detail import DetailPage, demo_logs, demo_tasks_for
        from ui.widgets.cards import CardData
        page = DetailPage()
        try:
            page.set_card(CardData("Config_1", "玄不救非", "account", "running"))
            self.assertIn("玄不救非", page.title.text())
            self.assertIn("运行中", page.status.text())
            self.assertTrue(page.btn_pause.isEnabled(), "运行中应可暂停")
            self.assertFalse(page.btn_start.isEnabled(), "运行中不能再点启动")

            page.load_tasks(demo_tasks_for("Config_1"))
            self.assertEqual(page.task_model.rowCount(), 9)
            self.assertEqual(page.task_count.text(), "(9)")
            page.filter_group("活动")
            self.assertEqual(page.task_model.rowCount(), 3)
            page.filter_group(None)
            self.assertEqual(page.task_model.rowCount(), 9)

            page.load_logs(demo_logs(26))
            self.assertEqual(page.logs.model.rowCount(), 26)
            self.assertTrue(page.logs.view.isVisibleTo(page))
        finally:
            page.deleteLater()

    def test_log_ring_buffer_and_filter(self):
        from ui.widgets.log_view import LogView
        view = LogView(max_rows=10)
        try:
            for i in range(30):
                view.append("INFO" if i % 2 else "ERROR", f"line {i}")
            self.assertEqual(view.model.rowCount(), 10, "环形缓冲应封顶到 10 条")
            self.assertEqual(view.proxy.rowCount(), 10)
            view._chips["ERROR"].setChecked(True)
            self.assertTrue(0 < view.proxy.rowCount() < 10, "级别过滤后应变少")
            view.search.setText("line 2")
            for row in range(view.proxy.rowCount()):
                msg = view.proxy.data(view.proxy.index(row, 0), 0x0103)
                self.assertIn("line 2", str(msg))
        finally:
            view.deleteLater()

    def test_delegate_paints_without_error(self):
        """把 delegate 画到一张 pixmap 上——覆盖 paint 分支，防止回归。"""
        from PySide6.QtGui import QPixmap
        from PySide6.QtWidgets import QStyleOptionViewItem
        from ui.widgets.cards import CardData
        from ui.widgets.task_list import TaskDelegate, TaskModel, demo_tasks
        from ui.widgets.log_view import LogDelegate, LogModel, LogRow

        for model, delegate in ((LogModel(10), LogDelegate()),
                                (TaskModel(demo_tasks()), TaskDelegate())):
            try:
                if isinstance(model, LogModel):
                    model.append(LogRow("ERROR", "任务失败: 忍界指引"))
                idx = model.index(0, 0)
                option = QStyleOptionViewItem()
                option.rect = option.rect.adjusted(0, 0, 300, 56)
                pm = QPixmap(320, 60)
                pm.fill()
                from PySide6.QtGui import QPainter

                painter = QPainter(pm)
                delegate.paint(painter, option, idx)
                painter.end()
                self.assertFalse(pm.isNull())
            finally:
                model.deleteLater()
                delegate.deleteLater()
        CardData("x", "y")  # 保持导入路径有效（防误删）


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 冒烟")
class ProtocolParseTest(unittest.TestCase):
    """WS 帧归一（与 frontend/src/api/ws/protocol.ts 同语义）。"""

    def setUp(self):
        from ui.api import client
        self.client = client

    def test_v1_log_batch(self):
        raw = {"v": 1, "type": "log.batch", "seq": 3, "config_id": "",
               "payload": {"entries": [{"level": "INFO", "message": "hi",
                                        "config_id": "Config_1", "ts": 1000}],
                           "dropped": 2}}
        frame = self.client.normalize_frame(raw)
        self.assertEqual(frame["kind"], "logs")
        self.assertEqual(frame["dropped"], 2)
        self.assertEqual(frame["entries"][0]["message"], "hi")

    def test_v1_snapshot_maps_to_legacy_type(self):
        raw = {"v": 1, "type": "scheduler.snapshot", "payload": {"config_id": "Config_1"}}
        frame = self.client.normalize_frame(raw)
        self.assertEqual(frame["kind"], "message")
        self.assertEqual(frame["message"]["type"], "scheduler_snapshot")
        self.assertEqual(frame["message"]["config_id"], "Config_1")

    def test_legacy_array_and_single_log(self):
        frame = self.client.normalize_frame(["log", [{"level": "DEBUG", "message": "a"}]])
        self.assertEqual(frame["kind"], "logs")
        self.assertEqual(len(frame["entries"]), 1)
        frame = self.client.normalize_frame({"type": "log", "level": "INFO",
                                             "message": "b"})
        self.assertEqual(frame["kind"], "logs")
        self.assertEqual(frame["entries"][0]["message"], "b")

    def test_unknown_type_ignored(self):
        frame = self.client.normalize_frame({"v": 1, "type": "brand.new.event",
                                             "payload": {}})
        self.assertEqual(frame["kind"], "unknown")

    def test_history_key_matches_vue(self):
        entry = {"ts": 1733500000000, "level": "INFO",
                 "logger_name": "Scheduler", "message": "hello"}
        key = self.client.history_key(entry)
        self.assertEqual(key, "1733500000:INFO:Scheduler:hello")
        # 毫秒不同但同秒 → 同键（日志文件精度是秒）
        entry2 = dict(entry, ts=1733500000999)
        self.assertEqual(self.client.history_key(entry2), key)

    def test_subscribe_frame(self):
        import json
        frame = json.loads(self.client.subscribe_frame(["Config_1"]))
        self.assertEqual(frame["type"], "subscribe")
        self.assertEqual(frame["protocol"], 1)
        self.assertEqual(frame["config_ids"], ["Config_1"])


def load_tests(loader, tests, pattern):  # noqa: ARG001
    suite = unittest.TestSuite()
    for case in (ThemeTokenTest, WidgetSmokeTest, DetailPageTest, ProtocolParseTest):
        suite.addTests(loader.loadTestsFromTestCase(case))
    return suite


if __name__ == "__main__":
    unittest.main(verbosity=2)
