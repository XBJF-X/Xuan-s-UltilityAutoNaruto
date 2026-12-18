# -*- coding: utf-8 -*-
"""回归：主界面顶栏 GitHub 入口 + 卡片多选/双击/批量操作（2026-12-08）。

用户口径：
* 顶栏"截图当前配置"删除，换成打开 GitHub 项目页；
* 卡片单击=选中、双击=进详情、Ctrl/Shift 多选；右键菜单对**全部选中卡**生效；
* 多选时"重命名 / 预约启动"置灰（tooltip 说明原因，不额外展示）；
* 卡片信息区只保留用户名一行，下方不留多余空白。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from PySide6.QtCore import QItemSelectionModel, QModelIndex
    from PySide6.QtWidgets import QApplication, QPushButton

    _HAS_QT = True
except Exception:                                   # pragma: no cover
    _HAS_QT = False


def _menu_items(view, row):
    """构造右键菜单（不 exec）并返回动作快照。"""
    menu = view.build_menu(view.model().index(row, 0))
    if menu is None:
        return []
    return [(action.text(), action.isEnabled(), action.toolTip())
            for action in menu.actions()]


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 测试")
class TopBarGitHubTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _window(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        self.addCleanup(window.deleteLater)
        window.show()
        QApplication.processEvents()
        return window

    def test_topbar_has_github_but_no_screenshot(self):
        window = self._window()
        bar = window.topbar
        tips = [btn.toolTip() for btn in bar.findChildren(QPushButton)]
        self.assertIn("打开 GitHub 项目页", tips)
        self.assertIn("Q&A", tips)
        self.assertNotIn("截图当前配置", tips,
                         "用户要求删除主界面截图键，改 GitHub 跳转")
        self.assertNotIn("刷新", tips, "用户要求删除顶栏刷新按钮")
        self.assertFalse(hasattr(bar, "refresh"), "刷新按钮/信号应已删除")
        self.assertTrue(hasattr(bar, "github"))
        self.assertTrue(hasattr(bar, "help"))
        self.assertFalse(hasattr(bar, "screenshot"))

    def test_topbar_order_and_icons(self):
        """顶栏顺序：深浅切换 → GitHub → Q&A → 场景资源 → 检查更新 → 设置。"""
        window = self._window()
        bar = window.topbar
        layout = bar.layout()
        order = []
        for i in range(layout.count()):
            widget = layout.itemAt(i).widget()
            if isinstance(widget, QPushButton):
                order.append(widget)
        self.assertEqual(
            order,
            [bar.theme_btn, bar.github_btn, bar.help_btn,
             bar.graph_btn, bar.update_btn, bar.settings_btn],
            "顶栏按钮顺序应与用户指定一致，且不含刷新按钮")
        for button in order:
            self.assertFalse(button.icon().isNull(),
                             f"顶栏按钮缺少图标：{button.toolTip()}")

    def test_open_github_uses_browser_and_falls_back_to_clipboard(self):
        from ui.app import GITHUB_URL

        window = self._window()
        opened = []
        with patch("ui.app.QDesktopServices.openUrl",
                   side_effect=lambda url: opened.append(url.toString()) or True):
            window._open_github()
        self.assertEqual(opened, [GITHUB_URL])
        self.assertIn("github.com/XBJF-X/Xuan-s-UltilityAutoNaruto",
                      opened[0])

        copied = []
        class _FakeClipboard:
            def setText(self, text):
                copied.append(text)

        with patch("ui.app.QDesktopServices.openUrl", return_value=False), \
                patch("ui.app.QGuiApplication.clipboard",
                      return_value=_FakeClipboard()):
            window._open_github()
        self.assertEqual(copied, [GITHUB_URL], "打不开浏览器时复制地址兜底")

    def test_qa_opens_readme_section_and_falls_back_to_clipboard(self):
        from ui.app import QA_URL

        window = self._window()
        opened = []
        with patch("ui.app.QDesktopServices.openUrl",
                   side_effect=lambda url: opened.append(url.toString()) or True):
            window.topbar.help_btn.click()
        self.assertEqual(opened, [QA_URL])
        self.assertIn("#常见问题和注意事项", opened[0])

        copied = []

        class _FakeClipboard:
            def setText(self, text):
                copied.append(text)

        with patch("ui.app.QDesktopServices.openUrl", return_value=False), \
                patch("ui.app.QGuiApplication.clipboard",
                      return_value=_FakeClipboard()):
            window._open_qa()
        self.assertEqual(copied, [QA_URL], "Q&A 打不开浏览器时复制地址兜底")


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 测试")
class LifecycleSnapshotTest(unittest.TestCase):
    """停止快照顺序：stopping=True 后必须能被最终 stopped 快照收敛为未启动。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_stopping_snapshot_converges_to_idle(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        window.show()
        QApplication.processEvents()
        self.addCleanup(window.deleteLater)
        card = window._all_cards[0]
        base = {"config_id": card.id, "tasks": [], "alerts": []}
        window._apply_snapshot({**base, "running": False, "starting": False,
                                "stopping": True, "stop_message": "正在停止调度器…"})
        QApplication.processEvents()
        self.assertEqual(card.state, "stopping")
        window._apply_snapshot({**base, "running": False, "starting": False,
                                "stopping": False})
        QApplication.processEvents()
        self.assertEqual(card.state, "idle",
                         "后端最终 stop:done 快照必须让卡片退出停止中（用户反馈 6）")


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 测试")
class CardSelectionTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def setUp(self):
        from ui.app import MainWindow

        self.window = MainWindow(demo=True)
        self.window.resize(1100, 700)
        self.window.show()
        QApplication.processEvents()
        self.view = self.window.home
        self.addCleanup(self.window.deleteLater)

    def _index(self, row: int) -> QModelIndex:
        return self.view.model().index(row, 0)

    def test_selection_mode_is_extended(self):
        self.assertEqual(self.view.selectionMode(),
                         self.view.SelectionMode.ExtendedSelection,
                         "卡片墙要支持多选")

    def test_single_click_does_not_open_detail(self):
        self.window.home.clicked.emit(self._index(0))
        QApplication.processEvents()
        self.assertIs(self.window.stack.currentWidget(), self.window._home,
                      "单击只是选中，不能进详情")

    def test_double_click_opens_detail(self):
        index = self._index(1)
        self.window.home.doubleClicked.emit(index)
        QApplication.processEvents()
        self.assertIs(self.window.stack.currentWidget(), self.window.detail)
        self.assertTrue(self.window._detail_cid)

    def test_multi_select_and_selected_ids(self):
        selection = self.view.selectionModel()
        selection.select(self._index(0), QItemSelectionModel.SelectionFlag.Select)
        selection.select(self._index(2), QItemSelectionModel.SelectionFlag.Select)
        ids = self.view.selected_ids()
        self.assertEqual(len(ids), 2)
        cards = self.view.model().cards()
        self.assertEqual(ids, [cards[0].id, cards[2].id])

    def test_menu_applies_to_all_selected(self):
        selection = self.view.selectionModel()
        selection.select(self._index(2), QItemSelectionModel.SelectionFlag.Select)
        selection.select(self._index(3), QItemSelectionModel.SelectionFlag.Select)
        items = _menu_items(self.view, 2)
        texts = [text for text, _enabled, _tip in items]
        self.assertIn("启动调度器", texts)
        # "已选 2 张" 的实际执行交给下面的批量动作测试
        start = next(item for item in items if item[0] == "启动调度器")
        self.assertTrue(start[1], "普通动作在多选时应保持可用")

    def test_launch_error_does_not_permanently_grey_start_actions(self):
        """一键启动返回 error 后，右键启动类动作必须恢复可点。

        历史 bug：_launch_busy 只把 done/failed 当终态，后端 error 会让
        launch_phase 永远停在 error → 除"关闭模拟器"外全部置灰。
        """
        card = self.view.model().cards()[0]
        self.window._store.ui_state(card.id).launch_phase = "error"
        items = {text: enabled for text, enabled, _tip in _menu_items(self.view, 0)}
        for text in ("启动模拟器", "一键启动（模拟器+火影+调度）"):
            self.assertTrue(items.get(text, False), f"{text} 不应被 error 终态置灰")
        self.assertTrue(items.get("关闭模拟器", False))

    def test_single_input_actions_disabled_for_multi_select(self):
        selection = self.view.selectionModel()
        selection.select(self._index(0), QItemSelectionModel.SelectionFlag.Select)
        selection.select(self._index(1), QItemSelectionModel.SelectionFlag.Select)
        items = {text: (enabled, tip) for text, enabled, tip in _menu_items(self.view, 1)}
        for text in ("重命名", "预约启动…"):
            self.assertIn(text, items)
            enabled, tip = items[text]
            self.assertFalse(enabled, f"多选时 {text} 应置灰")
            self.assertIn("多选", tip, "置灰原因放在 tooltip 里")
        # 单选时应可用
        self.view.clear_selection()
        self.view.selectionModel().select(
            self._index(0), QItemSelectionModel.SelectionFlag.Select)
        single = {text: enabled for text, enabled, _tip in _menu_items(self.view, 0)}
        self.assertTrue(single.get("重命名"), "单选时重命名应可用")

    def test_idle_menu_only_has_start(self):
        items = {text: enabled for text, enabled, _tip in _menu_items(self.view, 2)}
        self.assertIn("启动调度器", items)
        self.assertNotIn("暂停调度器", items, "未启动时只展示启动")

    def test_running_menu_only_has_pause(self):
        cards = self.view.model().cards()
        cards[0].state = "running"
        self.view.model().update_card(cards[0])
        items = {text: enabled for text, enabled, _tip in _menu_items(self.view, 0)}
        self.assertIn("暂停调度器", items)
        self.assertNotIn("启动调度器", items, "运行中只展示暂停")

    def test_open_log_disabled_for_multi_select(self):
        selection = self.view.selectionModel()
        selection.select(self._index(0), QItemSelectionModel.SelectionFlag.Select)
        selection.select(self._index(1), QItemSelectionModel.SelectionFlag.Select)
        items = {text: (enabled, tip)
                 for text, enabled, tip in _menu_items(self.view, 1)}
        self.assertIn("日志打包…", items)
        enabled, tip = items["日志打包…"]
        self.assertFalse(enabled, "多选时日志打包必须置灰")
        self.assertIn("多选", tip)

    def test_open_log_package_is_single_only_at_app_layer(self):
        called = []
        self.window._http = object()
        self.window._open_log_package_dialog = lambda cid: called.append(cid)
        self.window._on_card_action(["Config_1", "Config_2"], "open_log")
        self.assertEqual(called, [], "多选时应用层也必须拒绝日志打包")
        self.window._on_card_action(["Config_1"], "open_log")
        self.assertEqual(called, ["Config_1"])

    def test_card_menu_item_height_is_compact(self):
        from ui.resources.theme import px

        menu = self.view.build_menu(self._index(0))
        self.assertIsNotNone(menu)
        menu.show()
        QApplication.processEvents()
        actions = [a for a in menu.actions() if not a.isSeparator()]
        self.assertTrue(actions)
        height = menu.actionGeometry(actions[0]).height()
        self.assertLessEqual(height, px(30), "右键菜单项不能太高")
        menu.close()

    def test_batch_start_runs_each_card(self):
        ids = [c.id for c in self.view.model().cards()[:3]]
        called = []

        class _FakeHttp:
            def post(self, *args, **kwargs):
                return None

            def get(self, *args, **kwargs):
                return None

        self.window._http = _FakeHttp()
        self.window._gate_then_run = lambda cid, action: called.append((cid, action))
        with patch.object(self.window, "_card_action_gate", return_value=(True, "")), \
                patch("ui.app.QTimer.singleShot"):
            self.window._on_card_action(ids, "start")
        self.assertEqual(called, [(cid, "start") for cid in ids])

    def test_batch_copy_posts_each_card(self):
        ids = [c.id for c in self.view.model().cards()[:3]]
        posted = []

        class _FakeHttp:
            def post(self, path, timeout=None):
                posted.append(path)

            def get(self, path, timeout=None):
                posted.append("GET " + path)

        self.window._http = _FakeHttp()
        calls = []
        self.window._perform_card_action = lambda cid, action, batch=False: calls.append(
            (cid, action, batch))
        with patch("ui.app.QTimer.singleShot"):
            self.window._on_card_action(ids, "copy")
        self.assertEqual([(cid, "copy", True) for cid in ids], calls)

    def test_batch_delete_confirms_once_and_deletes_all(self):
        from PySide6.QtWidgets import QMessageBox

        ids = [c.id for c in self.view.model().cards()[:2]]
        deleted = []

        class _FakeHttp:
            def delete(self, path):
                deleted.append(path)

        self.window._http = _FakeHttp()
        with patch("ui.app.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.Yes) as question, \
                patch("ui.app.QTimer.singleShot"):
            self.window._on_card_action(ids, "delete")
        self.assertEqual(question.call_count, 1, "批量删除只能确认一次")
        self.assertEqual(deleted, [f"/api/configs/{cid}" for cid in ids])

    def test_rename_disabled_when_multi_selected_via_app_guard(self):
        ids = [c.id for c in self.view.model().cards()[:2]]
        called = []
        self.window._perform_card_action = lambda *args, **kwargs: called.append(args)
        self.window._on_card_action(ids, "rename")
        self.assertEqual(called, [], "多选重命名兜底不执行")


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 测试")
class CardLayoutTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_card_is_compact_name_only(self):
        from ui.resources.theme import px
        from ui.widgets.cards import CARD_H, COVER_H

        self.assertEqual(CARD_H, COVER_H + px(34),
                         "卡片信息区只留用户名一行，不能有多余留白")
        self.assertLessEqual(CARD_H - COVER_H, px(36))

    def test_draw_card_renders(self):
        from PySide6.QtGui import QPainter, QPixmap
        from ui.widgets.cards import CARD_H, CARD_W, CardData, draw_card

        pm = QPixmap(CARD_W, CARD_H)
        pm.fill()
        painter = QPainter(pm)
        try:
            draw_card(painter, pm.rect(),
                      CardData("Config_x", "测试用户", "account", "running",
                               progress="6/14", current_task="追击晓组织"))
        finally:
            painter.end()
        self.assertFalse(pm.isNull())

    def test_selection_preserved_across_refresh(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        self.addCleanup(window.deleteLater)
        window.resize(1100, 700)
        window.show()
        QApplication.processEvents()
        view = window.home
        selection = view.selectionModel()
        selection.select(view.model().index(0, 0),
                         QItemSelectionModel.SelectionFlag.Select)
        selection.select(view.model().index(2, 0),
                         QItemSelectionModel.SelectionFlag.Select)
        before = view.selected_ids()
        window._refresh_cards()
        QApplication.processEvents()
        self.assertEqual(view.selected_ids(), before,
                         "刷新配置后要按 id 恢复选中")


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 测试")
class PersistedAlertUiTest(unittest.TestCase):
    """持久化错误条幅：重启后首页请求/展示；历史条幅不误算本轮关闭。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _window(self):
        from ui.app import MainWindow
        window = MainWindow(demo=True)
        self.addCleanup(window.deleteLater)
        return window

    def test_apply_configs_requests_persisted_task_failures(self):
        class _Http:
            def __init__(self):
                self.gets = []

            def get(self, path, *_a, **_k):
                self.gets.append(path)
                return None

        window = self._window()
        http = _Http()
        window._http = http
        window._apply_configs([{
            "id": "Config_1", "username": "持久化测试", "config_type": "持久",
        }])
        self.assertIn("/api/scheduler/task-failures/Config_1", http.gets,
                      "启动加载配置后应拉取持久化错误条幅（调度器未运行也可显示）")

    def test_historical_alert_shown_but_not_counted_as_active_closed(self):
        window = self._window()
        window._http = None
        window._apply_configs([{
            "id": "Config_1", "username": "持久化测试", "config_type": "持久",
        }])
        historical = {
            "scope": "task", "task_name": "天地战场", "kind": "data",
            "label": "元素缺失", "reason": "上次失败", "active": False,
            "count": 1,
        }
        window._apply_alerts("Config_1", [historical])
        card = next(c for c in window._all_cards if c.id == "Config_1")
        self.assertEqual(card.failed_count, 1, "历史条幅应展示在卡片失败角标")
        window._apply_snapshot({
            "config_id": "Config_1", "status": "running", "running": True,
            "tasks": [{"name": "天地战场", "activated": True, "status": 2,
                       "status_name": "waiting"}],
            "alerts": [historical],
        })
        self.assertEqual(card.progress, "1/1",
                         "历史条幅 active=False 不应把可运行任务算作已关闭")
        self.assertEqual(card.failed_count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
