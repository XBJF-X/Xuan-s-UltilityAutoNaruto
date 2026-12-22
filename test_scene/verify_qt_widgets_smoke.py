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

os.environ.setdefault("XUAN_THEME_MODE", "light")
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
        theme.set_palette("light")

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
        # App.vue 的 themeOverrides 是基准值，这里再乘全局 SCALE（默认 1.5）
        base = {"mini": 12, "tiny": 13, "small": 14, "medium": 15,
                "large": 17, "huge": 20, "title": 23}
        for key, value in base.items():
            with self.subTest(key=key):
                self.assertEqual(self.theme.FONT_SIZE[key], self.theme.px(value))
        self.assertEqual(self.theme.FONT_FAMILY, "Microsoft YaHei UI")
        self.assertGreaterEqual(self.theme.SCALE, 1.0)
        self.assertEqual(self.theme.px(10), round(10 * self.theme.SCALE))

    def test_dark_palette_tokens(self):
        palette = self.theme.DARK_COLORS
        self.assertEqual(palette["page_bg"], "#101014")
        self.assertEqual(palette["card_bg"], "#18181c")
        self.assertEqual(palette["text"], "#e6e6e9")
        self.assertEqual(palette["primary"], self.theme.COLORS["primary"],
                         "暗色保持品牌主色")

    def test_qss_renders_with_tokens(self):
        qss = self.theme.qss()
        self.assertGreater(len(qss), 1500, "QSS 太短，可能模板没渲染")
        scaled_font = f"{self.theme.px(15)}px"
        for token in ("#1677ff", "#fafafa", "#e8e8e8", "Microsoft YaHei UI", scaled_font):
            self.assertIn(token, qss, f"QSS 缺少 token {token}")
        self.assertNotIn("%(", qss, "QSS 里残留未替换的占位符")
        # 基准 15px（正文）必须已经乘过 SCALE（不能原样出现）
        self.assertIn(f"font-size: {self.theme.px(15)}px", qss)
        self.assertIn("QWidget {", qss)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 冒烟")
class WidgetSmokeTest(unittest.TestCase):
    """主窗、双模式、卡片状态、图标。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_application_icon_is_set(self):
        """窗口/任务栏必须有 Xuan 图标，不能显示 Qt 默认空白图标。"""
        self.assertFalse(self.app.windowIcon().isNull(),
                         "build_app 未设置 QApplication.windowIcon")
        from ui.app import MainWindow
        win = MainWindow(demo=True)
        try:
            self.assertFalse(win.windowIcon().isNull())
        finally:
            win.close()
            win.deleteLater()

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
                 "PlayArrowOutlined", "GitHub", "QuestionAnswerOutlined",
                 "AccountTreeOutlined", "CloudDownloadOutlined"]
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
            # 第十轮口径：运行中但没有正在执行的任务 = "空闲"（不再有"已暂停"）
            self.assertIn("空闲", page.status.text())
            # 有当前任务时才是"执行中"，且与卡片角标同一来源
            running = CardData("Config_1", "玄不救非", "account", "running")
            running.current_task = "追击晓组织"
            page.set_card(running)
            self.assertIn("执行中", page.status.text())
            # 启动/暂停已合并成一个按钮：运行中显示"暂停"
            self.assertTrue(page.is_running())
            self.assertIn("暂停", page.btn_toggle.toolTip())
            page.set_card(CardData("Config_1", "玄不救非", "account", "idle"))
            self.assertFalse(page.is_running())
            self.assertIn("启动", page.btn_toggle.toolTip())
            # 2026-12-09：启动中就绪门禁最长 90s，必须允许取消启动
            start_card = CardData("Config_1", "玄不救非", "account", "starting")
            page.set_card(start_card)
            self.assertTrue(page.btn_toggle.isEnabled(), "启动中必须允许取消")
            self.assertIn("取消", page.btn_toggle.toolTip())
            page.set_card(CardData("Config_1", "玄不救非", "account", "stopping"))
            self.assertFalse(page.btn_toggle.isEnabled(), "停止中仍禁用避免连点")
            page.set_card(CardData("Config_1", "玄不救非", "account", "running"))

            page.load_tasks(demo_tasks_for("Config_1"))
            # 任务队列只显示"启用"的任务（demo 数据里每周胜场是禁用 → 8 条）
            self.assertEqual(page.task_model.rowCount(), 8)
            self.assertEqual(page.task_count.text(), "(8)")
            # 任务树始终显示全部任务（含禁用），不再有「显示禁用」开关
            self.assertFalse(hasattr(page, "show_disabled"))
            tree_children = []
            for i in range(page.tree.topLevelItemCount()):
                g = page.tree.topLevelItem(i)
                for j in range(g.childCount()):
                    tree_children.append(g.child(j).text(0))
            self.assertEqual(len(tree_children), 9,
                             "任务树直接显示全部任务（含禁用）")
            self.assertIn("每周胜场", tree_children)
            # 分组过滤：活动组 3 个且全部启用
            page.filter_group("活动")
            self.assertEqual(page.task_model.rowCount(), 3)
            page.filter_group(None)
            self.assertEqual(page.task_model.rowCount(), 8)
            # 任务树只放分组（用户要求去掉"全部任务"节点）
            tops = [page.tree.topLevelItem(i).text(0)
                    for i in range(page.tree.topLevelItemCount())]
            self.assertFalse(any("全部任务" in t for t in tops),
                             f"任务树不该再有「全部任务」节点：{tops}")
            self.assertEqual(tops[0].split(" ")[0], "每日", "分组顺序应为每日优先")

            page.load_logs(demo_logs(26))
            self.assertEqual(page.logs.model.rowCount(), 26)
            self.assertTrue(page.logs.view.isVisibleTo(page))
        finally:
            page.deleteLater()

    def test_tree_root_click_only_toggles_expand(self):
        """点根节点只展开/收起，**不再筛选任务队列**（用户反馈的预期外行为）。"""
        from PySide6.QtWidgets import QAbstractItemView

        from ui.views.detail import DetailPage, demo_tasks_for
        from ui.widgets.cards import CardData

        page = DetailPage()
        try:
            page.set_card(CardData("Config_1", "玄不救非", "account", "running"))
            page.load_tasks(demo_tasks_for("Config_1"))
            before = page.task_model.rowCount()
            self.assertGreater(before, 0)
            group_item = page.tree.topLevelItem(0)
            self.assertTrue(group_item.isExpanded())
            page._on_tree_click(group_item, 0)
            self.assertEqual(page.task_model.rowCount(), before,
                             "点根节点不该把队列筛成某个分组")
            self.assertFalse(group_item.isExpanded(), "根节点点击应该切换展开状态")
            # 树不允许选中 → 没有那条灰色选中背景
            self.assertEqual(page.tree.selectionMode(),
                             QAbstractItemView.SelectionMode.NoSelection)

            # 点子节点 → 打开任务配置
            emitted = []
            page.task_config_requested.connect(emitted.append)
            child = group_item.child(0)
            page._on_tree_click(child, 0)
            self.assertEqual(emitted, [child.text(0)])
        finally:
            page.deleteLater()

    def test_detail_config_page_overlay(self):
        """⚙ 打开的配置页叠加在"队列+日志"区域上，返回后回到工作区。"""
        from ui.views.detail import DetailPage
        from ui.widgets.cards import CardData

        page = DetailPage()
        try:
            page.set_card(CardData("Config_1", "玄不救非", "account", "running"))
            payload = {"username": "玄不救非", "config_type": "持久",
                       "setting_dics": {"串口": "emulator-5560", "截图模式": 4,
                                        "雷电实例索引": 3}}
            page.show_config_page(payload, None)
            self.assertIsNot(page.right_stack.currentWidget(), page.right_stack.widget(0))
            page.show_work_page()
            self.assertIs(page.right_stack.currentWidget(), page.right_stack.widget(0))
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
class M3WiringTest(unittest.TestCase):
    """M3 接线：配置→卡片、snapshot→卡片/任务队列、缩略图轮询器。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_cards_from_configs(self):
        from ui.widgets.card_view import cards_from_configs

        cards = cards_from_configs([
            {"id": "Config_1", "username": "玄不救非", "config_type": "持久"},
            {"id": "Preset_1", "username": "一条龙", "config_type": "临时"},
            {"username": "没有 id 的脏数据"},
        ])
        self.assertEqual([c.id for c in cards], ["Config_1", "Preset_1"])
        self.assertEqual(cards[0].kind, "account")
        self.assertEqual(cards[1].kind, "preset")
        self.assertEqual(cards[0].name, "玄不救非")
        self.assertEqual(cards[0].state, "idle", "初始状态必须是未启动")

    def test_apply_snapshot_updates_card_and_tasks(self):
        from ui.app import MainWindow
        from ui.widgets.card_view import cards_from_configs

        win = MainWindow(demo=True)
        try:
            win._all_cards = cards_from_configs(
                [{"id": "Config_1", "username": "甲", "config_type": "持久"}])
            win._refresh_cards()
            snap = {
                "config_id": "Config_1",
                "running": True,
                "tasks": [
                    {"name": "每日分享", "status": 0, "priority": 1, "activated": True,
                     "next_execute": "2026-12-07 05:01:00"},
                    {"name": "金币招财", "status": 2, "priority": 2, "activated": True},
                    {"name": "每周胜场", "status": 2, "priority": 3, "activated": False},
                ],
                "alerts": [{"scope": "task", "task_name": "金币招财", "message": "失败"}],
            }
            win._apply_snapshot(snap)
            card = win._all_cards[0]
            self.assertEqual(card.state, "running")
            self.assertEqual(card.progress, "1/3", "失败任务不计入已启用数")
            self.assertEqual(card.next_run, "05:01")

            rows = win._tasks_from_snapshot(snap)
            status = {r.name: r.status for r in rows}
            self.assertEqual(status["每日分享"], "running")
            self.assertEqual(status["金币招财"], "failed", "有 alert 的任务标失败")
            self.assertEqual(status["每周胜场"], "disabled", "未激活即禁用")
            self.assertEqual(rows[0].next_run, "12-07 05:01",
                             "任务队列列宽有限：只显示 MM-DD HH:MM（年份没有信息量）")
        finally:
            win.close()
            win.deleteLater()

    def test_apply_snapshot_not_running_marks_error_when_failed(self):
        from ui.app import MainWindow
        from ui.widgets.card_view import cards_from_configs

        win = MainWindow(demo=True)
        try:
            win._all_cards = cards_from_configs([{"id": "C", "username": "x"}])
            win._refresh_cards()
            win._apply_snapshot({"config_id": "C", "running": False, "tasks": [],
                                 "alerts": [{"scope": "task", "task_name": "T"}]})
            self.assertEqual(win._all_cards[0].state, "error")
            win._apply_snapshot({"config_id": "C", "running": False, "tasks": [],
                                 "alerts": []})
            self.assertEqual(win._all_cards[0].state, "idle")
        finally:
            win.close()
            win.deleteLater()

    def test_thumbnail_poller_tracks_ids_only(self):
        from ui.api.thumbs import ThumbnailPoller

        class _FakeClient:
            def __init__(self):
                self.calls = []
                self.bytes_ready = _FakeSignal()
                self.failed = _FakeSignal()

            def get_bytes(self, path, timeout=4.0):
                self.calls.append(path)

        client = _FakeClient()
        poller = ThumbnailPoller(client)
        poller.set_ids(["Config_1", "Config_2"])
        self.assertEqual(len(client.calls), 2, "每拍最多并发 2 个请求")
        self.assertTrue(all("/thumbnail" in c for c in client.calls))
        poller.set_ids([])
        self.assertEqual(poller.ids, [])

    def test_thumbnail_poller_releases_inflight_on_failure(self):
        from ui.api.thumbs import ThumbnailPoller

        class _FakeSignal:
            def connect(self, _fn):
                return None

        class _FakeClient:
            bytes_ready = _FakeSignal()
            failed = _FakeSignal()

            def get_bytes(self, path, timeout=4.0):
                return None

        poller = ThumbnailPoller(_FakeClient())
        self.assertEqual(poller._cid_from_path("/api/device/Config_9/thumbnail"), "Config_9")
        poller._inflight.add("Config_9")
        poller._on_failed("/api/device/Config_9/thumbnail", "boom")
        self.assertNotIn("Config_9", poller._inflight, "失败后必须释放 inflight")


def _make_fake_signal():
    """兼容旧命名（保留一版以便外部脚本引用）。"""
    return _FakeSignal()


# 给上面两个用例提供 _FakeSignal（在类定义前不可用，故在模块级注入）
class _FakeSignal:  # noqa: D101 - 测试替身
    def __init__(self):
        self._slots = []

    def connect(self, fn):
        self._slots.append(fn)

    def emit(self, *args):
        for fn in list(self._slots):
            fn(*args)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 冒烟")
class SettingsPageTest(unittest.TestCase):
    """设置页：手写固定字段（2026-12-09 反馈 9），只提交改动项。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    _SAMPLE = {
        "助手设置": {
            "自动更新": "False",
            "更新源": "auto",
            "MuMu安装路径": "",
            "雷电安装路径": "D:\\LDPlayer9",
            "GithubPAT": "abc123",
            "每日截图上限": "100",
            "OCR加速设备": "cpu",
            "OCR低内存模式": "true",
        }
    }

    def test_form_built_from_payload(self):
        from PySide6.QtWidgets import QComboBox, QLineEdit, QSpinBox
        from ui.views.settings import SettingsPage
        from ui.widgets.checkbox import CheckMark

        page = SettingsPage()
        try:
            page.set_values(self._SAMPLE)
            kinds = {row.key: row.kind for row in page._rows}
            self.assertEqual(kinds["自动更新"], "bool")
            self.assertEqual(kinds["MuMu安装路径"], "path")
            self.assertEqual(kinds["雷电安装路径"], "path")
            self.assertEqual(kinds["每日截图上限"], "int")
            self.assertEqual(kinds["OCR加速设备"], "choice")
            self.assertEqual(kinds["GithubPAT"], "text")
            self.assertEqual(kinds["OCR低内存模式"], "bool")
            self.assertEqual(len(page._rows), 14, "手写 spec 的固定字段数")

            widgets = {row.key: row.widget for row in page._rows}
            self.assertIsInstance(widgets["自动更新"], CheckMark)
            self.assertEqual(widgets["自动更新"].text(), "",
                             "布尔项不再附带开启/关闭文字")
            self.assertIsInstance(widgets["每日截图上限"], QSpinBox)
            self.assertIsInstance(widgets["OCR加速设备"], QComboBox)
            pat_edit = widgets["GithubPAT"]._edit
            self.assertEqual(pat_edit.echoMode(), QLineEdit.EchoMode.Password,
                             "Token 不能明文显示")
            self.assertEqual(page.pending_count(), 0)
        finally:
            page.deleteLater()

    def test_save_only_changed(self):
        from ui.views.settings import SettingsPage

        page = SettingsPage()
        captured = []
        page.save_requested.connect(lambda items: captured.append(items))
        try:
            page.set_values(self._SAMPLE)
            for row in page._rows:
                if row.key == "每日截图上限":
                    row.widget.setValue(300)
                if row.key == "自动更新":
                    row.widget.setChecked(True)
            self.assertEqual(page.pending_count(), 2)
            page._on_save()
            self.assertEqual(len(captured), 1)
            changes = {item["key"]: item["value"] for item in captured[0]}
            self.assertEqual(changes["每日截图上限"], "300")
            self.assertEqual(changes["自动更新"], "True")
            self.assertNotIn("雷电安装路径", changes, "没改的项不该提交")
        finally:
            page.deleteLater()

    def test_save_without_change_does_nothing(self):
        from ui.views.settings import SettingsPage

        page = SettingsPage()
        captured = []
        page.save_requested.connect(lambda items: captured.append(items))
        try:
            page.set_values(self._SAMPLE)
            page._on_save()
            self.assertEqual(captured, [])
            self.assertIn("没有改动", page.status.text())
        finally:
            page.deleteLater()

    def test_choice_fields_are_dropdowns(self):
        """枚举项必须是**下拉框**（用户反馈：不要可填的输入框）。"""
        from PySide6.QtWidgets import QComboBox
        from ui.views.settings import CHOICES, SettingsPage

        page = SettingsPage()
        try:
            page.set_values(self._SAMPLE)
            combos = {row.key: row.widget for row in page._rows
                      if isinstance(row.widget, QComboBox)}
            self.assertIn("更新源", combos)
            self.assertIn("OCR加速设备", combos)
            self.assertNotIn("OCR低内存模式", combos,
                             "布尔设置应该用复选框，不是下拉框")
            for key, combo in combos.items():
                with self.subTest(key=key):
                    self.assertFalse(combo.isEditable(), f"{key} 不应可手输")
                    items = [combo.itemText(i) for i in range(combo.count())]
                    self.assertTrue(items, f"{key} 下拉没有选项")
                    if key == "结束后执行":
                        self.assertEqual(
                            [combo.itemData(i) for i in range(combo.count())],
                            ["none", "close_program", "shutdown"])
                    elif key in CHOICES:
                        for choice in CHOICES[key]:
                            self.assertIn(choice, items, f"{key} 缺少候选 {choice}")
            # 当前值不在候选里时也要能显示（不丢用户已有配置）
            page.set_values({"助手设置": {"更新源": "custom-source"}})
            combo = next(r.widget for r in page._rows if r.key == "更新源")
            self.assertEqual(combo.currentText(), "custom-source")
        finally:
            page.deleteLater()

    def test_unknown_keys_are_ignored(self):
        from ui.views.settings import SettingsPage

        page = SettingsPage()
        try:
            page.set_values({"助手设置": {"未知设置": "x"}})
            self.assertNotIn("未知设置", {row.key for row in page._rows})
            self.assertEqual(page.title.text(), "助手设置")
        finally:
            page.deleteLater()

    def test_page_title_is_fixed(self):
        from ui.views.settings import SettingsPage

        page = SettingsPage()
        try:
            page.set_values({"助手设置": {"自动更新": "True"},
                             "其它设置": {"x": "1"}})
            self.assertEqual(page.title.text(), "助手设置")
        finally:
            page.deleteLater()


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


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 冒烟")
class Round8LayoutTest(unittest.TestCase):
    """第八轮反馈：队列行右列按钮、三栏无 splitter、日志自动滚动、开关带值、停止回默认图。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_queue_row_has_no_inline_execute_button(self):
        """用户 2026-12-08 要求：任务队列行内去掉「执行」按钮，只留右键菜单。"""
        from PySide6.QtCore import QRect
        from PySide6.QtGui import QFont

        from ui.widgets import task_list as tl

        rect = QRect(0, 0, tl.ROW_H * 8, tl.ROW_H)
        font = QFont()
        font.setPixelSize(15)
        pill_font = QFont()
        pill_font.setPixelSize(12)
        geo = tl.layout_row(rect, "天地战场", -5, "waiting", True, font, pill_font)
        self.assertNotIn("button_rect", geo, "行内不允许再画执行按钮")
        self.assertLessEqual(geo["pill_rect"].left(), tl.px(20), "状态 pill 在行首")
        self.assertGreater(geo["meta_rect"].width(), rect.width() * 0.8,
                           "去掉按钮后第二行应占满整行")
        self.assertGreaterEqual(geo["meta_rect"].top(), geo["name_rect"].bottom())

    def test_queue_execute_only_from_compact_context_menu(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QSignalSpy, QTest

        from ui.widgets.task_list import TaskList, TaskModel, demo_tasks

        view = TaskList()
        model = TaskModel(demo_tasks())
        view.setModel(model)
        view.resize(320, 400)
        view.show()
        self.addCleanup(view.deleteLater)
        QTest.qWait(10)

        spy = QSignalSpy(view.execute_requested)
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton,
                         pos=QPoint(40, 20))
        QTest.qWait(10)
        self.assertEqual(spy.count(), 0,
                         "左键点任务行不应执行任务（执行只保留右键菜单）")

        menu = view.build_menu(model.index(0, 0))
        self.assertEqual([a.text() for a in menu.actions()], ["执行"])
        self.assertIn("padding: 2px", menu.styleSheet(),
                      "右键菜单项高度要压低（用户反馈太胖）")
        menu.actions()[0].trigger()
        self.assertEqual(spy.count(), 1, "右键菜单「执行」仍可用")
        menu.deleteLater()

    def test_detail_has_no_splitter_and_pages_cover_log_only(self):
        from PySide6.QtWidgets import QSplitter

        from ui.views.detail import DetailPage

        page = DetailPage()
        try:
            self.assertEqual(page.findChildren(QSplitter), [],
                             "详情页不该再有可拖拽的 splitter（用户要求去掉灰条）")
            self.assertEqual(page.right_stack.count(), 1)
            first = page.right_stack.widget(0)
            self.assertIs(first, page.logs.parentWidget(),
                          "right_stack 第一页应该就是日志面板容器")
        finally:
            page.deleteLater()

    def test_log_autoscroll_default_and_survives_append(self):
        from ui.widgets.log_view import LogView, LogRow

        view = LogView(max_rows=50, title="t")
        try:
            from PySide6.QtWidgets import QApplication
            view.resize(500, 300)
            view.show()
            QApplication.processEvents()
            self.assertTrue(view.follow_btn.isChecked(), "默认应勾选自动滚动")
            for i in range(40):
                view.append("INFO", f"第 {i} 条", 0.0)
            self.assertTrue(view.follow_btn.isChecked(),
                            "程序追加日志不能把自动滚动关掉")
            view.append_many([LogRow("INFO", "批量", 0.0)])
            self.assertTrue(view.follow_btn.isChecked())
            # 拖动滚动条非底部才取消；拖回底部恢复
            bar = view.view.verticalScrollBar()
            self.assertGreater(bar.maximum(), 2, "需要足够日志产生滚动范围")
            bar.setValue(bar.maximum() // 2)
            bar.sliderMoved.emit(bar.value())
            self.assertFalse(view.follow_btn.isChecked())
            # 点击开关：关闭后追加日志不能自动滚到底，再次点击恢复
            view.follow_btn.click()
            self.assertTrue(view.follow_btn.isChecked())
            view.follow_btn.click()
            self.assertFalse(view.follow_btn.isChecked())
            view.append("INFO", "关闭后新增", 0.0)
            self.assertFalse(view.follow_btn.isChecked())
            view.follow_btn.click()
            self.assertTrue(view.follow_btn.isChecked())
            view.reset_follow()
            self.assertTrue(view.follow_btn.isChecked())
        finally:
            view.deleteLater()

    def test_card_refresh_does_not_reenable_log_autoscroll(self):
        """2026-12-17：关闭自动滚动后，新增日志/快照刷新不得重新启用并滚到底。"""
        import time

        from PySide6.QtWidgets import QApplication

        from ui.views.detail import DetailPage
        from ui.views.preset_detail import PresetDetailPage
        from ui.widgets.cards import CardData

        for page in (DetailPage(), PresetDetailPage()):
            self.addCleanup(page.deleteLater)
            kind = "preset" if isinstance(page, PresetDetailPage) else "account"
            page.resize(900, 600)
            page.show()
            page.set_card(CardData("Config_1", "用户", kind, "running"))
            for i in range(80):
                page.append_log("INFO", f"第 {i} 条 " + "x" * 40, time.time())
            QApplication.processEvents()

            if page.logs.follow_btn.isChecked():
                page.logs.follow_btn.click()        # 用户手动关闭自动滚动
            bar = page.logs.view.verticalScrollBar()
            self.assertGreater(bar.maximum(), 2, "需要足够日志产生滚动范围")
            bar.setValue(bar.maximum() // 2)
            QApplication.processEvents()
            before = bar.value()

            page.append_log("INFO", "关闭后新增日志", time.time())
            # 模拟调度器快照/状态刷新反复调用 set_card（原 bug 在此 reset_follow）
            page.set_card(CardData("Config_1", "用户", kind, "running",
                                   current_task="任务A"))
            QApplication.processEvents()

            self.assertFalse(page.logs.follow_btn.isChecked(),
                             "set_card 刷新不能重新启用自动滚动")
            self.assertEqual(bar.value(), before,
                             "快照刷新不能改变观看位置/滚到底部")
            self.assertLess(bar.value(), bar.maximum())

    def test_entering_detail_restores_autoscroll_default(self):
        from PySide6.QtWidgets import QApplication

        from ui.app import MainWindow

        window = MainWindow(demo=True)
        self.addCleanup(window.deleteLater)
        card = window._all_cards[0]
        window.open_detail(card.id)
        page = window.detail
        page.logs.follow_btn.setChecked(False)
        QApplication.processEvents()
        window.open_detail(card.id)
        self.assertTrue(page.logs.follow_btn.isChecked(),
                        "重新进入二级页应恢复默认自动滚动")

    def test_log_resize_anchors_bottom_and_preserves_bottom_distance(self):
        """高度调整以底部为基准：自动滚动开启贴底；关闭则保持距底部距离。"""
        import time

        from PySide6.QtWidgets import QApplication

        from ui.widgets.log_view import LogView

        view = LogView(max_rows=500, title="t")
        try:
            view.resize(600, 300)
            view.show()
            for i in range(80):
                view.append("INFO", f"第 {i} 条 " + "x" * 40, time.time())
            QApplication.processEvents()
            bar = view.view.verticalScrollBar()
            self.assertGreater(bar.maximum(), 0, "需要足够日志产生滚动范围")
            self.assertTrue(view.follow_btn.isChecked())
            self.assertEqual(bar.value(), bar.maximum(), "默认自动滚动应贴底")

            view.resize(600, 520)
            QApplication.processEvents()
            QApplication.processEvents()
            self.assertTrue(view.follow_btn.isChecked())
            self.assertEqual(bar.value(), bar.maximum(), "放大面板后应保持贴底")

            view.resize(600, 250)
            QApplication.processEvents()
            QApplication.processEvents()
            self.assertTrue(view.follow_btn.isChecked())
            self.assertEqual(bar.value(), bar.maximum(),
                             "缩小面板后不能停在旧位置，最新日志应仍在底部")

            # 关闭自动滚动：以底部为基准保持距底部距离（而非顶部偏移）
            view.follow_btn.click()
            bar.setValue(bar.maximum() // 2)
            QApplication.processEvents()
            before_distance = bar.maximum() - bar.value()
            self.assertGreater(before_distance, 0)
            view.resize(600, 520)
            QApplication.processEvents()
            QApplication.processEvents()
            self.assertFalse(view.follow_btn.isChecked())
            self.assertEqual(bar.maximum() - bar.value(), before_distance,
                             "关闭自动滚动放大面板后应保持距底部距离")
            view.resize(600, 260)
            QApplication.processEvents()
            QApplication.processEvents()
            self.assertEqual(bar.maximum() - bar.value(), before_distance,
                             "关闭自动滚动缩小面板后也应保持距底部距离")
        finally:
            view.deleteLater()

    def test_main_splitter_and_detail_height_resize_keep_log_bottom(self):
        """主界面拖动分隔条 / 详情页高度变化：日志面板保持底部可见。"""
        import time

        from PySide6.QtWidgets import QApplication

        from ui.app import MainWindow
        from ui.views.detail import DetailPage
        from ui.widgets.cards import CardData

        window = MainWindow(demo=True)
        self.addCleanup(window.deleteLater)
        window.resize(1280, 800)
        window.show()
        QApplication.processEvents()
        for i in range(80):
            window.main_logs.append("INFO", f"主日志 {i} " + "x" * 40, time.time())
        QApplication.processEvents()
        bar = window.main_logs.view.verticalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        sizes = window.split.sizes()
        self.assertGreaterEqual(len(sizes), 2)
        window.split.setSizes([sizes[0] + 90, max(150, sizes[1] - 90)])
        QApplication.processEvents()
        QApplication.processEvents()
        self.assertTrue(window.main_logs.follow_btn.isChecked())
        self.assertEqual(bar.value(), bar.maximum(),
                         "主界面缩小日志面板后应保持贴底")
        window.split.setSizes([sizes[0], sizes[1]])
        QApplication.processEvents()
        QApplication.processEvents()
        self.assertEqual(bar.value(), bar.maximum(),
                         "主界面恢复日志面板高度后应保持贴底")

        page = DetailPage()
        self.addCleanup(page.deleteLater)
        page.resize(1200, 760)
        page.show()
        page.set_card(CardData("Config_1", "用户", "account", "running"))
        for i in range(80):
            page.append_log("INFO", f"详情日志 {i} " + "x" * 40, time.time())
        QApplication.processEvents()
        pbar = page.logs.view.verticalScrollBar()
        self.assertGreater(pbar.maximum(), 0)
        self.assertEqual(pbar.value(), pbar.maximum())
        page.resize(1200, 520)
        QApplication.processEvents()
        QApplication.processEvents()
        self.assertTrue(page.logs.follow_btn.isChecked())
        self.assertEqual(pbar.value(), pbar.maximum(),
                         "详情界面高度缩小后日志应保持贴底")

    def test_toggle_signal_carries_value(self):
        from ui.views.detail import DetailPage
        from ui.widgets.cards import CardData

        page = DetailPage()
        captured = []
        page.field_changed.connect(lambda key, value: captured.append((key, value)))
        try:
            page.set_card(CardData("Config_1", "玄不救非", "account", "running"))
            page.debug_switch.setChecked(True)
            page.shot_switch.setChecked(True)
            page.debug_switch.setChecked(False)
            self.assertEqual(captured, [("调试模式", 1), ("保存截图", 1), ("调试模式", 0)],
                             "每次开关变化都要带上自己的值（不能串线）")
            # set_toggles 不能反向触发写回
            captured.clear()
            page.set_toggles(True, True)
            self.assertEqual(captured, [], "程序同步开关时不应发信号")
        finally:
            page.deleteLater()

    def test_stopping_badge_exists(self):
        from ui.widgets.cards import STATE_BADGE

        self.assertIn("stopping", STATE_BADGE)
        self.assertEqual(STATE_BADGE["stopping"][0], "停止中")
        self.assertEqual(STATE_BADGE["starting"][0], "启动中")

    def test_stopped_card_drops_cover(self):
        from PySide6.QtGui import QColor, QPixmap

        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            card = window._all_cards[0]
            pix = QPixmap(40, 20)
            pix.fill(QColor("#ff0000"))
            card.cover = pix
            card.state = "running"
            window._snapshots[card.id] = {}
            window._apply_snapshot({"config_id": card.id, "running": False,
                                    "starting": False, "stopping": False})
            self.assertIsNone(card.cover, "停止后卡片要回默认封面")
            self.assertIn(card.state, ("paused", "idle", "error"))
        finally:
            window.deleteLater()

    def test_snapshot_marks_stopping_state(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            card = window._all_cards[0]
            window._snapshots[card.id] = {}
            window._detail_cid = card.id          # 二级页正在看该配置
            window.detail.logs.clear()
            window.main_logs.clear()
            window._apply_snapshot({"config_id": card.id, "running": False,
                                    "starting": False, "stopping": True,
                                    "stop_message": "正在释放设备…"})
            self.assertEqual(card.state, "stopping")
            # 2026-12-08 用户要求配置级生命周期日志只进该配置日志，不进主程序日志
            texts = [r.message for r in window.detail.logs.model._rows]
            self.assertTrue(any("正在释放设备" in t for t in texts), texts)
            self.assertEqual(window.main_logs.model._rows, [],
                             "配置级停止状态不能进主程序日志")
        finally:
            window.deleteLater()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 冒烟")
class Round9FeedbackTest(unittest.TestCase):
    """第九轮反馈：任务参数不生效 / 卡片显示正在执行 / 15fps 订阅 / 配置级 toast。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_task_page_unwraps_nested_current_value(self):
        """`tasks[任务]["执行参数"][参数]` 是 {"当前值": ...} 字典，不是标量。

        旧实现直接把它当标量：INT 转 int(dict) 抛错 → 一律显示 0，于是"改完再点回去
        又变回原来的"（用户第 8 条）。
        """
        from ui.views.task_page import TaskParamsPage

        schema = {
            "购买体力次数": {"类型": "INT", "当前值": 3, "最小值": 0, "最大值": 99},
            "购买后消耗体力": {"类型": "BOOL", "当前值": False},
            "购买方式": {"类型": "COMBOX", "当前值": 1, "枚举列表": ["金币", "钻石"]},
        }
        current = {
            "购买体力次数": {"类型": "INT", "当前值": 6},
            "购买后消耗体力": {"类型": "BOOL", "当前值": True},
            "购买方式": {"类型": "COMBOX", "当前值": 1},
        }
        page = TaskParamsPage("Config_1", "购买体力", schema, current)
        try:
            rows = {row.name: row for row in page._rows}
            self.assertEqual(rows["购买体力次数"].original, 6)
            self.assertEqual(rows["购买体力次数"].value(), 6)
            self.assertTrue(rows["购买后消耗体力"].original)
            self.assertTrue(rows["购买后消耗体力"].value())
            self.assertEqual(rows["购买方式"].value(), 1)
            self.assertEqual(page.changes(), [], "刚打开不该有改动")

            rows["购买体力次数"].widget.setValue(9)
            self.assertEqual(page.changes(), [("购买体力次数", 9)])
        finally:
            page.deleteLater()

    def test_card_shows_running_task(self):
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QColor, QPainter, QPixmap

        from ui.app import MainWindow
        from ui.widgets.cards import draw_card

        window = MainWindow(demo=True)
        try:
            card = window._all_cards[0]
            window._snapshots[card.id] = {}
            window._apply_snapshot({
                "config_id": card.id, "running": True, "starting": False,
                "stopping": False,
                "tasks": [
                    {"name": "追击晓组织", "status": 0, "activated": True},
                    {"name": "排行榜点赞", "status": 1, "activated": True},
                ]})
            self.assertEqual(card.current_task, "追击晓组织")

            pix = QPixmap(260, 200)
            pix.fill(QColor("#ffffff"))
            painter = QPainter(pix)
            draw_card(painter, QRectF(0, 0, 260, 200), card)
            painter.end()

            window._apply_snapshot({"config_id": card.id, "running": False,
                                    "starting": False, "stopping": False})
            self.assertEqual(card.current_task, "", "停止后不能再显示正在执行")
        finally:
            window.deleteLater()

    def test_video_subscriptions_follow_page(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        window.show()          # 不可见时不该订阅（_video_wanted 会返回空）
        try:
            first, second = window._all_cards[0], window._all_cards[1]
            first.state = "starting"
            second.state = "running"
            self.assertEqual(window._video_wanted(), {second.id: 10},
                             "starting 阶段不订阅实时画面（避免启动中退避）")
            first.state = "running"
            window.stack.setCurrentWidget(window._home)
            home_map = window._video_wanted()
            self.assertEqual(home_map.get(first.id), 10, "卡片墙 10fps")
            self.assertEqual(home_map.get(second.id), 10)

            window.open_detail(first.id)
            detail_map = window._video_wanted()
            self.assertEqual(detail_map, {first.id: 15}, "二级页只订当前配置且 15fps")

            first.state = "idle"
            self.assertEqual(window._video_wanted(), {}, "没运行就不订阅")
        finally:
            window.deleteLater()

    def test_thumbnail_poll_only_running(self):
        """starting 阶段不轮询缩略图，避免后端 503 刷日志。"""
        from ui.app import MainWindow

        class _FakeThumbs:
            def __init__(self):
                self.ids = []

            def set_ids(self, ids):
                self.ids = list(ids)

        window = MainWindow(demo=True)
        try:
            window._ws = None
            fake = _FakeThumbs()
            window._thumbs = fake
            first, second = window._all_cards[0], window._all_cards[1]
            first.state = "starting"
            second.state = "running"
            window._refresh_thumbs()
            self.assertEqual(fake.ids, [second.id],
                             "只轮询 running；starting 时取不到画面只会 503")
        finally:
            window.deleteLater()

    def test_video_frame_updates_cover(self):
        from PySide6.QtCore import QBuffer, QIODevice
        from PySide6.QtGui import QColor, QPixmap

        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            card = window._all_cards[0]
            source = QPixmap(160, 90)
            source.fill(QColor("#123456"))
            buffer = QBuffer()
            buffer.open(QIODevice.OpenModeFlag.WriteOnly)
            source.save(buffer, "JPEG")
            window._on_video_frame(card.id, bytes(buffer.data()))
            buffer.close()
            self.assertIsNotNone(card.cover, "收到画面帧应更新封面 pixmap")
            self.assertFalse(card.cover.isNull())
            window._on_video_frame("Config_nobody", b"not-a-jpeg")   # 不应崩
        finally:
            window.deleteLater()

    def test_config_toast_only_on_detail_page(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            window._detail_cid = ""
            window._notify_config("Config_1", "截图已保存：a.png", "success")
            self.assertEqual(len(window.toast_mgr._items), 0,
                             "主界面不该弹配置级提示")
            window._detail_cid = "Config_1"
            window._notify_config("Config_1", "截图已保存：a.png", "success")
            self.assertEqual(len(window.toast_mgr._items), 1)
            window._detail_cid = "Config_2"
            window._notify_config("Config_1", "又一张", "success")
            self.assertEqual(len(window.toast_mgr._items), 1, "别的配置不弹")
        finally:
            window.deleteLater()

    def test_settings_long_fields_are_wide(self):
        from ui.views.settings import SettingsPage

        page = SettingsPage()
        try:
            page.set_values({"助手设置": {
                "GithubPAT": "ghp_" + "x" * 40,
                "MuMu安装路径": "D:/Program Files/Netease/MuMuPlayer-12.0",
                "雷电安装路径": "D:/Program Files (x86)/leidian/LDPlayer9",
            }})
            widths = {}
            for row in page._rows:
                widget = getattr(row.widget, "_edit", None) or row.widget
                widths[row.key] = widget.minimumWidth()
            for key in ("GithubPAT", "MuMu安装路径", "雷电安装路径"):
                self.assertGreaterEqual(widths.get(key, 0), 400,
                                        f"{key} 太窄，长内容显示不全（用户第 7 条）")
        finally:
            page.deleteLater()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 冒烟")
class Round10FeedbackTest(unittest.TestCase):
    """第十轮反馈：画面闪回 / 任务树分组 / 三态角标 / 说明截断 / toast 裁切 / 截图提示。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    # ---- #4 任务树分组 ----
    def test_tree_groups_come_from_config_type(self):
        """快照里没有 group 字段时，分组必须来自配置的「类型」。"""
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            cid = window._all_cards[0].id
            # 配置里：每日分享=0(每日)、赛季胜场=1(每周)、叛逆来袭=4(活动)
            window._config_tasks[cid] = {
                "每日分享": {"类型": 0, "是否启用": True},
                "赛季胜场": {"类型": 1, "是否启用": True},
                "叛逆来袭": {"类型": 4, "是否启用": True},
            }
            snap = {"config_id": cid, "running": True, "tasks": [
                {"name": "每日分享", "status": 2, "activated": True},
                {"name": "赛季胜场", "status": 2, "activated": True},
                {"name": "叛逆来袭", "status": 2, "activated": True},
            ]}
            rows = window._tasks_from_snapshot(snap, cid)
            groups = sorted({row.group for row in rows})
            self.assertEqual(groups, sorted(["每日", "每周", "活动"]))
            self.assertNotIn("任务", groups, "分组塌成'任务'就是用户看到「任务(39)」的原因")
            by_name = {row.name: row.group for row in rows}
            self.assertEqual(by_name["每日分享"], "每日")
            self.assertEqual(by_name["赛季胜场"], "每周")
            self.assertEqual(by_name["叛逆来袭"], "活动")
        finally:
            window.deleteLater()

    # ---- #5 三态角标 + 卡片布局 ----
    def test_three_state_badges(self):
        from PySide6.QtCore import QRect
        from PySide6.QtGui import QColor, QPainter, QPixmap

        from ui.widgets.cards import STATE_BADGE, badge_for, draw_card, make_demo_cards

        self.assertNotIn("paused", STATE_BADGE, "第十轮起没有'已暂停'这一态")
        self.assertEqual(badge_for("idle")[0], "未启动")
        self.assertEqual(badge_for("running", "追击晓组织")[0], "执行中")
        self.assertEqual(badge_for("running", "")[0], "空闲")

        pix = QPixmap(320, 260)
        pix.fill(QColor("#ffffff"))
        painter = QPainter(pix)
        for card in make_demo_cards():
            draw_card(painter, QRect(0, 0, pix.width(), pix.height()), card)
        painter.end()
        self.assertFalse(pix.isNull())

    def test_paused_card_has_no_grey_gradient(self):
        """暂停后应回"一个字 + 渐变"，不是纯灰。"""
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QColor

        from ui.widgets.cards import _default_cover_gradient

        grad, fg = _default_cover_gradient(QRectF(0, 0, 300, 169), "idle")
        stops = grad.stops()
        self.assertGreaterEqual(len(stops), 2)
        grey = QColor("#bfbfbf")          # 旧的"已暂停"纯灰
        self.assertNotEqual(stops[0][1].name(), grey.name(),
                            "未启动/暂停的封面应该是浅色渐变，不是纯灰")
        self.assertNotEqual(stops[1][1].name(), QColor("#8c8c8c").name())

    # ---- #1 画面闪回 ----
    def test_stale_video_frame_is_dropped(self):
        from PySide6.QtCore import QBuffer, QIODevice
        from PySide6.QtGui import QColor, QPixmap

        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            card = window._all_cards[0]
            src = QPixmap(160, 90)
            src.fill(QColor("#112233"))
            buf = QBuffer()
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            src.save(buf, "JPEG")
            data = bytes(buf.data())
            buf.close()

            window._on_video_frame(card.id, data, 5)
            first = card.cover
            window._on_video_frame(card.id, data, 4)      # 旧帧
            self.assertIs(card.cover, first, "更旧的帧必须被丢弃（否则就是'闪回一帧'）")
            window._on_video_frame(card.id, data, 6)
            self.assertIsNot(card.cover, first, "更新的帧要应用")
        finally:
            window.deleteLater()

    def test_http_thumb_ignored_while_streaming(self):
        from PySide6.QtCore import QBuffer, QIODevice
        from PySide6.QtGui import QColor, QPixmap

        from ui.app import MainWindow

        class _WsStub:
            """demo 模式没有真 WS：只需要暴露 video_subs。"""

            def __init__(self, subs):
                self.video_subs = subs

        window = MainWindow(demo=True)
        try:
            card = window._all_cards[0]
            window._ws = _WsStub({card.id: 10})       # 该配置正在 WS 推帧
            src = QPixmap(80, 45)
            src.fill(QColor("#ff0000"))
            buf = QBuffer()
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            src.save(buf, "JPEG")
            window._on_thumb(card.id, bytes(buf.data()))
            buf.close()
            self.assertIsNone(card.cover, "已在推帧的卡片必须忽略迟到的 HTTP 旧图")
        finally:
            window.deleteLater()

    # ---- #3 说明不截断 ----
    def test_hint_row_spans_full_width(self):
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QLabel

        from ui.views.task_page import TaskParamsPage

        long_text = "每周几执行：可多选，周一/周二/周三/周四/周五/周六/周日，" \
                    "建议只勾选有时间的日子，避免体力溢出后被浪费掉。"
        page = TaskParamsPage("Config_1", "每周胜场", {
            "每周几": {"类型": "INT", "当前值": 1, "描述": long_text},
        }, {})
        try:
            hints = [w for w in page.findChildren(QLabel)
                     if isinstance(w.text(), str) and w.text().startswith("每周几执行")]
            self.assertEqual(len(hints), 1)
            hint = hints[0]
            self.assertTrue(hint.wordWrap())
            # 说明单独占一行 → 宽度应接近整页可用宽度（不是窄窄的字段列）
            page.resize(900, 600)
            page.show()
            QTest.qWait(50)
            self.assertGreater(hint.width(), page.width() * 0.5,
                               "说明文本必须整行铺开，否则行高算不出、会只显示两行半")
            self.assertGreaterEqual(hint.height(), hint.heightForWidth(hint.width()) - 2,
                                    "高度不足就会被裁掉（用户看到的两行半）")
        finally:
            page.deleteLater()

    # ---- #9/#10 toast ----
    def test_toast_is_not_clipped(self):
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QLabel

        from ui.app import MainWindow

        window = MainWindow(demo=True)
        window.resize(900, 600)
        window.show()
        try:
            long_text = "Config_1：这是一条很长的提示，用来验证换行之后高度是否足够，" \
                        "以前只会显示两行半，剩下的被父控件裁掉了。"
            window.toast(long_text, "info", 10000)
            QTest.qWait(50)
            manager = window.toast_mgr
            toast = manager._items[0]
            label = toast.findChild(QLabel)
            self.assertGreaterEqual(toast.height(), label.sizeHint().height(),
                                    "toast 高度不能小于标签需要的高度")
            self.assertLessEqual(toast.width(), manager.MAX_WIDTH if hasattr(manager, "MAX_WIDTH")
                                 else 600)
            # 不能越出主窗口
            right = manager.x() + manager.width()
            bottom = manager.y() + manager.height()
            self.assertLessEqual(right, window.width() + 1)
            self.assertLessEqual(bottom, window.height() + 1)
        finally:
            window.deleteLater()

    def test_screenshot_from_toolbar_toasts_even_on_home(self):
        from PySide6.QtWidgets import QLabel

        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            window._detail_cid = ""                    # 在主界面
            window._store.ui_state("Config_1").pending_shot = True
            window._on_json("/api/device/Config_1/save-screenshot",
                            {"ok": True, "path": "x/y/20261207_170020.png"})
            self.assertEqual(len(window.toast_mgr._items), 1,
                             "顶栏截图是全局动作，主界面也要弹提示（用户第 10 条）")
            self.assertIn("截图已保存", window.toast_mgr._items[0].findChild(QLabel).text())

            # 二级页 📷：只在对应页面弹
            window._detail_cid = "Config_2"
            before = len(window.toast_mgr._items)
            window._store.ui_state("Config_1").pending_shot = False
            window._on_json("/api/device/Config_1/save-screenshot",
                            {"ok": True, "path": "x/y/a.png"})
            self.assertEqual(len(window.toast_mgr._items), before, "别的配置不弹")
        finally:
            window.deleteLater()

    def test_debug_toggle_does_not_refetch_config(self):
        """拨开关不该再拉整份配置（那是"反应慢"的原因）。"""
        import inspect

        from ui.app import MainWindow

        source = inspect.getsource(MainWindow._on_detail_field_changed)
        self.assertNotIn("self._http.get(", source,
                         "切换调试模式/保存截图时不得回读整份配置")
        self.assertIn("self._http.put(", source)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 冒烟")
class Round11FeedbackTest(unittest.TestCase):
    """第十一轮反馈：自动滚动误取消 / 启动门禁 / 卡片列数 / toast 堆叠 / 键位预检。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    # ---- 3) 自动滚动只受开关/滚动条控制，不受滚轮影响 ----
    def test_wheel_keeps_autoscroll_and_slider_controls_it(self):
        from PySide6.QtCore import QPoint, QPointF, Qt
        from PySide6.QtGui import QWheelEvent
        from PySide6.QtWidgets import QApplication

        from ui.widgets.log_view import LogView

        view = LogView(max_rows=50, title="t")
        try:
            view.resize(500, 300)
            view.show()
            QApplication.processEvents()
            for i in range(40):
                view.append("INFO", f"第 {i} 条", 0.0)
            QApplication.processEvents()
            self.assertTrue(view.follow_btn.isChecked())

            def wheel(delta: int):
                pos = QPointF(10, 10)
                event = QWheelEvent(pos, QPointF(view.view.mapToGlobal(QPoint(10, 10))),
                                    QPoint(0, 0), QPoint(0, delta),
                                    Qt.MouseButton.NoButton,
                                    Qt.KeyboardModifier.NoModifier,
                                    Qt.ScrollPhase.NoScrollPhase, False)
                view.view.wheelEvent(event)

            wheel(-120)
            self.assertTrue(view.follow_btn.isChecked(),
                            "滚轮向下不影响自动滚动")
            wheel(120)
            self.assertTrue(view.follow_btn.isChecked(),
                            "滚轮向上也不影响自动滚动（用户要求）")

            bar = view.view.verticalScrollBar()
            self.assertGreater(bar.maximum(), 2, "需要可滚动内容")
            bar.setValue(bar.maximum() // 2)
            bar.sliderMoved.emit(bar.value())
            self.assertFalse(view.follow_btn.isChecked(),
                             "拖动滚动条离开底部才取消自动滚动")
            bar.setValue(bar.maximum())
            bar.sliderMoved.emit(bar.maximum())
            self.assertTrue(view.follow_btn.isChecked(),
                            "拖回底部恢复自动滚动")
        finally:
            view.deleteLater()

    # ---- 6) toast：最多 3 条、不重叠、容器覆盖住气泡 ----
    def test_toast_stack_no_overlap_and_visible(self):
        from PySide6.QtTest import QTest

        from ui.app import MainWindow

        window = MainWindow(demo=True)
        window.resize(1000, 700)
        window.show()
        try:
            for i in range(5):
                window.toast(f"第 {i} 条提示内容", "info", 10000)
            QTest.qWait(60)
            mgr = window.toast_mgr
            self.assertEqual(len(mgr._items), 3, "最多 3 条，最旧的被顶掉")
            rects = [t.geometry() for t in mgr._items]
            for rect in rects:
                self.assertGreaterEqual(rect.left(), 0)
                self.assertLessEqual(rect.right() + 1, mgr.width(),
                                     "气泡必须落在容器内，否则被裁掉")
                self.assertLessEqual(rect.bottom() + 1, mgr.height())
            for i in range(len(rects)):
                for j in range(i + 1, len(rects)):
                    self.assertFalse(rects[i].intersects(rects[j]), "气泡不能重叠")
            self.assertLessEqual(mgr.x() + mgr.width(), window.width())
            self.assertLessEqual(mgr.y() + mgr.height(), window.height())
            self.assertLessEqual(rects[0].height(), 44, "单行提示不该太臃肿")
        finally:
            window.deleteLater()

    # ---- 5) 卡片列数：最小宽度下也要能放 3 张 ----
    def test_columns_follow_viewport_width(self):
        from PySide6.QtTest import QTest

        from ui.app import MainWindow

        window = MainWindow(demo=True)
        window.show()
        try:
            columns = []
            for width in (1000, 1120, 1380):
                window.resize(width, 760)
                QTest.qWait(80)
                size = window.home.gridSize()
                columns.append(window.home.viewport().width() // size.width())
            self.assertGreaterEqual(columns[0], 3,
                                    f"最小宽度下只能放 {columns[0]} 张（滚动条挤掉了第三张）")
            self.assertGreaterEqual(columns[1], 3)
            self.assertGreaterEqual(columns[2], 4)
        finally:
            window.deleteLater()

    # ---- 2) 启动门禁：模拟器/火影/一键启动排他 ----
    def test_launch_gate_blocks_actions(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            card = window._all_cards[0]

            window._store.ui_state(card.id).launch_phase = "running"
            for action in ("start", "emu_start", "game_start", "launch_chain"):
                enabled, reason = window._card_action_gate(card, action)
                self.assertFalse(enabled, action)
                self.assertIn("一键启动", reason)
            window._store.ui_state(card.id).launch_phase = "error"
            for action in ("start", "emu_start", "game_start", "launch_chain"):
                self.assertTrue(window._card_action_gate(card, action)[0],
                                f"error 是终态，{action} 不能永久置灰")
            window._store.ui_state(card.id).launch_phase = "done"
            self.assertTrue(window._card_action_gate(card, "start")[0])

            window._store.ui_state(card.id).runtime_state = {"emulator": False, "game": False}
            enabled, reason = window._card_action_gate(card, "start")
            self.assertTrue(enabled,
                            "缓存的 runtime_state 不能把入口置灰；点击后统一查最新状态")
            self.assertEqual(reason, "")
        finally:
            window.deleteLater()

    def test_runtime_state_blocks_start_request(self):
        from ui.app import MainWindow

        class _FakeHttp:
            def __init__(self):
                self.calls = []

            def post(self, path, payload=None, timeout=None):
                self.calls.append(("POST", path))

            def get(self, path, timeout=None):
                self.calls.append(("GET", path))

        window = MainWindow(demo=True)
        try:
            window._http = _FakeHttp()
            card = window._all_cards[0]
            window._store.ui_state(card.id).pending_run_action = "start"
            window._apply_runtime_state(card.id, {"emulator": False, "game": False})
            self.assertEqual([c for c in window._http.calls if "scheduler/start" in c[1]], [],
                             "模拟器没开时不该请求启动调度器")
            self.assertGreaterEqual(len(window.toast_mgr._items), 1)

            window._http.calls.clear()
            window._store.ui_state(card.id).pending_run_action = "start"
            window._apply_runtime_state(card.id, {"emulator": True, "game": True})
            self.assertTrue(any("scheduler/start" in c[1] for c in window._http.calls),
                            "条件满足时要真的启动")
        finally:
            window.deleteLater()

    def test_home_and_detail_start_share_fresh_runtime_gate(self):
        from ui.app import MainWindow

        class _FakeHttp:
            def __init__(self):
                self.calls = []

            def post(self, path, payload=None, timeout=None):
                self.calls.append(("POST", path))

            def get(self, path, timeout=None):
                self.calls.append(("GET", path))

        window = MainWindow(demo=True)
        try:
            window._http = _FakeHttp()
            card = next(c for c in window._all_cards if c.kind == "account")
            # 旧 false 缓存不应影响两条入口；各自点击后都重新取最新权威状态。
            window._store.ui_state(card.id).runtime_state = {
                "emulator": False, "game": False,
            }
            state_path = f"/api/device/{card.id}/runtime-state"
            start_path = f"/api/scheduler/start/{card.id}"

            window._on_start_requested(card.id)
            self.assertEqual(window._http.calls, [("GET", state_path)])
            window._apply_runtime_state(card.id, {
                "emulator": True, "game": True, "serial": "127.0.0.1:5559",
                "adb_online": True,
            })
            self.assertEqual(window._http.calls, [
                ("GET", state_path), ("POST", start_path),
            ])

            window._http.calls.clear()
            window._perform_card_action(card.id, "start")
            self.assertEqual(window._http.calls, [("GET", state_path)],
                             "首页右键启动同样先查最新状态")
            window._apply_runtime_state(card.id, {
                "emulator": True, "game": True, "serial": "127.0.0.1:5559",
                "adb_online": True,
            })
            self.assertIn(("POST", start_path), window._http.calls)
        finally:
            window.deleteLater()

    # ---- 1) 键位配置：预检不过不打开对话框 ----
    def test_keymap_precheck_failure_does_not_open(self):
        from ui.views.config_page import ConfigSettingsPage

        page = ConfigSettingsPage("Config_1", {"setting_dics": {}}, None)
        opened = []
        try:
            page._show_keymap_dialog = lambda: opened.append(1)   # type: ignore[assignment]
            page._keymap_pending = True
            page._on_json("/api/scheduler/precheck/Config_1",
                          {"errors": ["模拟器未连接（adb 里没有 emulator-5560）"]})
            self.assertEqual(opened, [], "预检失败不能打开键位配置")
            self.assertIn("模拟器未连接", page.hint.text())

            page._keymap_pending = True
            page._on_json("/api/scheduler/precheck/Config_1", {"errors": []})
            self.assertEqual(opened, [1], "预检通过才打开")
        finally:
            page.deleteLater()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 冒烟")
class Round12FeedbackTest(unittest.TestCase):
    """第十二轮：菜单删「打开详情」+ 键位改成"截图成功才进"且过程可见。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_menu_has_no_open_detail(self):
        from ui.widgets.cards import ACCOUNT_ACTIONS, PRESET_ACTIONS

        for actions, label in ((ACCOUNT_ACTIONS, "账号"), (PRESET_ACTIONS, "预设")):
            keys = [a[0] for a in actions if a[0]]
            self.assertNotIn("detail", keys, f"{label}模式右键菜单不该再有「打开详情」")
            self.assertNotIn("打开详情", [a[1] for a in actions if a[1]])

    def test_card_double_click_opens_detail(self):
        """v18：单击=选中，双击=进详情（2026-12-08 用户要求）。"""
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            card = window._all_cards[0]
            window._on_card_activated(card.id)
            self.assertEqual(window._detail_cid, card.id, "双击卡片要能进二级页")
            self.assertFalse(hasattr(window, "_on_card_clicked"),
                             "单击不应再进详情（旧 `_on_card_clicked` 入口应删除）")
        finally:
            window.deleteLater()

    def test_keymap_needs_successful_screenshot(self):
        """截图失败 → 不打开对话框、进度收尾、原因可见；成功 → 用预取图直接打开。"""
        from ui.views.config_page import ConfigSettingsPage

        from PySide6.QtCore import QObject, Signal

        class _FakeHttp(QObject):
            json_ready = Signal(str, object)
            failed = Signal(str, str)

            def __init__(self):
                super().__init__()
                self.calls = []

            def get(self, path, timeout=None):
                self.calls.append(("GET", path))

            def post(self, path, payload=None, timeout=None):
                self.calls.append(("POST", path))

        page = ConfigSettingsPage("Config_1", {"setting_dics": {}}, _FakeHttp())
        opened = []
        fragments = []
        try:
            page._show_keymap_dialog = lambda prefetched=None: opened.append(prefetched)
            page.keymap_open_failed.connect(fragments.append)

            # 1) 截图失败 → 不打开
            page._open_keymap()
            self.assertTrue(page.keymap_busy.isVisibleTo(page),
                            "取图期间必须显示进度（用户要求有感知）")
            self.assertFalse(page.keymap_btn.isEnabled(), "取图期间按钮置灰，避免重复点击")
            self.assertIn("获取画面", page.hint.text())
            self.assertTrue(any("screenshot" in c[1] for c in page._http.calls))
            self.assertFalse(any("precheck" in c[1] for c in page._http.calls),
                             "门禁不再走 precheck（它就是假通过的来源）")

            page._on_json("/api/device/Config_1/screenshot",
                          {"detail": "截图失败，请检查模拟器连接"})
            self.assertEqual(opened, [], "截不到图不能进窗口")
            self.assertFalse(page.keymap_busy.isVisibleTo(page), "失败后进度条要收尾")
            self.assertTrue(page.keymap_btn.isEnabled())
            self.assertIn("截图失败", page.hint.text())
            self.assertTrue(fragments and "截图失败" in fragments[0], fragments)

            # 2) 截图成功 → 打开且把图直接给对话框
            page._open_keymap()
            page._on_json("/api/device/Config_1/screenshot",
                          {"image": "data:image/png;base64,AAAA"})
            self.assertEqual(len(opened), 1)
            self.assertEqual(opened[0], {"image": "data:image/png;base64,AAAA"},
                             "门禁拿到的图应直接给对话框，不再截第二次")
            self.assertFalse(page.keymap_busy.isVisibleTo(page))
        finally:
            page.deleteLater()

    def test_keymap_dialog_uses_prefetched_image(self):
        from ui.dialogs.keymap import KeymapDialog

        dialog = KeymapDialog("Config_1", [], None,
                              prefetched={"image": "data:image/png;base64,AAAA"})
        try:
            dialog.start()          # 不应发任何请求（http=None 也不该崩）
            self.assertIsNone(dialog._prefetched, "预取图用一次就清掉")
        finally:
            dialog.deleteLater()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 冒烟")
class Round14FeedbackTest(unittest.TestCase):
    """第十四轮：首页顶部"状态横条"去掉，文案改走主程序日志 / 配置日志。

    用户反馈：那条横条只是最后一条消息的残留，"程序已经启动了，它还在等待…"；
    状态交给卡片左上角角标表达就够了。
    """

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_home_has_no_status_strip(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            self.assertFalse(hasattr(window, "status"),
                             "首页顶部不该再有状态横条（用户第十四轮）")
        finally:
            window.deleteLater()

    def test_status_goes_to_main_log(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            window.main_logs.clear()
            window._status("Config_1：一键启动完成，已请求启动调度器")
            rows = window.main_logs.model._rows
            self.assertEqual(len(rows), 1)
            self.assertIn("一键启动完成", rows[0].message)
            self.assertEqual(rows[0].level, "INFO")
        finally:
            window.deleteLater()

    def test_config_level_failure_does_not_pollute_main_log(self):
        """2026-12-08 用户要求：配置级日志（启动失败/运行状态等）不进主程序日志。"""
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            card = window._all_cards[0]
            window._detail_cid = card.id          # 二级页正停在该配置
            window.main_logs.clear()
            window.detail.logs.clear()
            window._status(f"{card.id}：启动失败 —— 火影未进入可识别画面")
            self.assertEqual(window.main_logs.model._rows, [],
                             "配置级失败不能进主程序日志")
            rows = window.detail.logs.model._rows
            self.assertTrue(rows and rows[-1].level == "WARNING",
                            "配置级失败按 WARNING 记进该配置日志")
        finally:
            window.deleteLater()

    def test_config_message_also_goes_to_that_config_log(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            card = window._all_cards[0]
            window._detail_cid = card.id          # 二级页正停在该配置
            window.main_logs.clear()
            window.detail.logs.clear()
            window._status(f"{card.id}：正在等待模拟器 adb 就绪…")
            rows = window.detail.logs.model._rows
            self.assertTrue(any("等待模拟器" in r.message for r in rows),
                            "配置级消息要写进该配置自己的日志")
            self.assertEqual(rows[-1].config_id, card.id)
            self.assertEqual(window.main_logs.model._rows, [],
                             "配置级日志不能同时写主程序日志（用户要求分流）")

            # 别的配置的消息不能串到当前页面
            window.detail.logs.clear()
            window._status("Config_999：别的配置的消息")
            self.assertEqual(window.detail.logs.model._rows, [])
        finally:
            window.deleteLater()

    def test_global_operation_still_goes_to_main_log(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            window.main_logs.clear()
            window._status("已对 2 个配置执行一键启动", )
            rows = window.main_logs.model._rows
            self.assertTrue(rows and "一键启动" in rows[-1].message,
                            "非配置级操作（跨配置动作）仍要进主程序日志")
        finally:
            window.deleteLater()

    def test_demo_banner_lands_in_log_not_on_page(self):
        """开局的"主题样张…"提示也不能再挂在页面顶部，应该在主程序日志里。"""
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            texts = [r.message for r in window.main_logs.model._rows]
            self.assertTrue(any("主题样张" in t for t in texts), texts)
        finally:
            window.deleteLater()


class RunFinishedStatusTest(unittest.TestCase):
    def test_waiting_reason_is_human_readable_and_deduped(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        try:
            card = window._all_cards[0]
            captured = []
            window._status = lambda text: captured.append(str(text))
            snap = {
                "config_id": card.id,
                "running": False,
                "run_finished": {
                    "state": "waiting",
                    "waiting": {"*": "检测到新的启动事件，等待其稳定"},
                },
            }
            window._apply_snapshot(dict(snap))
            window._apply_snapshot(dict(snap))
            self.assertEqual(len(captured), 1,
                             "同一等待状态被快照重复推送时只应写一条日志")
            self.assertNotIn("*", captured[0], "内部占位 * 不能原样展示给用户")
            self.assertIn("检测到新的启动事件", captured[0])
        finally:
            window.deleteLater()


def load_tests(loader, tests, pattern):  # noqa: ARG001
    suite = unittest.TestSuite()
    for case in (ThemeTokenTest, WidgetSmokeTest, DetailPageTest, M3WiringTest,
                 SettingsPageTest, Round8LayoutTest, Round9FeedbackTest,
                 Round10FeedbackTest, Round11FeedbackTest, Round12FeedbackTest,
                 Round14FeedbackTest, ProtocolParseTest, RunFinishedStatusTest):
        suite.addTests(loader.loadTestsFromTestCase(case))
    return suite


if __name__ == "__main__":
    unittest.main(verbosity=2)
