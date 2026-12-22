# -*- coding: utf-8 -*-
"""任务预设队列 Qt UI 回归（2026-12-16 改造）。

覆盖：
- PresetDetailPage 独立类：全任务树（无开关/无“显示禁用”）、拖拽源 MIME；
- 预设队列：允许重复、无“下次执行时间”、三道横手柄仅可拖拽等待项、
  行体不启动拖拽、右键仅“从预设队列移除”、Delete 移除；
- 运行中实时编辑：已处理/当前固定，仅未执行段可排序/插入/移除；
- 失败条幅（两模式）与任务树/队列失败标签（窗口失败建议账号配置模式）；
- 卡片菜单：预设执行一次/暂停/启动模拟器/火影/一键启动；未就绪时确认一键启动；
- 预设队列实时保存串行合并与停止后不显示旧缓存/失败标记保留；
- 配置设置页已移除预设顺序面板。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_TMP = tempfile.mkdtemp(prefix="xuan_preset_ui_")
for _k, _sub in (("XUAN_LOG_ROOT", "log"), ("XUAN_SCREENSHOTS_ROOT", "shots"),
                 ("XUAN_STATE_DIR", "state"), ("XUAN_CACHE_DIR", "cache")):
    os.environ.setdefault(_k, os.path.join(_TMP, _sub))
os.environ.setdefault("XUAN_TEST_ISOLATION", "1")

try:
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication, QLabel, QMessageBox
    _HAS_QT = True
except Exception:  # pragma: no cover
    _HAS_QT = False


def _app():
    from ui.app import build_app
    return build_app(["test"])


def _row(name, group="每日", enabled=True, failed=False, label="", reason="",
         status=None):
    from ui.widgets.task_list import TaskRow
    return TaskRow(name=name, group=group, priority=0,
                   status=status or ("failed" if failed else
                                     ("waiting" if enabled else "disabled")),
                   next_run="—", enabled=enabled, failed=failed,
                   failure_label=label, failure_reason=reason)


def _mouse_event(kind, button, pos, buttons=None):
    buttons = button if buttons is None else buttons
    return QMouseEvent(kind, QPointF(pos), QPointF(pos), button, buttons,
                       Qt.KeyboardModifier.NoModifier)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 回归")
class PresetDetailPageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def _page(self):
        from ui.views.preset_detail import PresetDetailPage
        from ui.widgets.cards import CardData
        page = PresetDetailPage()
        page.set_card(CardData("Preset_1", "预设一条龙", "preset", "idle"))
        rows = [
            _row("每日分享", "每日", enabled=True),
            _row("金币招财", "每日", enabled=False),
            _row("天地战场", "活动", enabled=True, failed=True,
                 label="不在可执行窗口", reason="窗口已过期；请改用账号配置模式"),
            _row("叛忍来袭", "活动", enabled=False),
        ]
        page.load_tasks(rows)
        page.set_preset_queue([])
        return page

    def test_tree_shows_all_tasks_without_switches_or_show_disabled(self):
        from ui.widgets.switch import LineSwitch
        page = self._page()
        try:
            self.assertFalse(hasattr(page, "show_disabled"),
                             "预设树/详情不应再有「显示禁用」开关")
            self.assertEqual(page.tree.topLevelItemCount(), 2)
            names = []
            for i in range(page.tree.topLevelItemCount()):
                group = page.tree.topLevelItem(i)
                for j in range(group.childCount()):
                    names.append(group.child(j).text(0))
            self.assertEqual(len(names), 4, "预设树显示全部任务（含禁用）")
            self.assertEqual(page.tree.findChildren(LineSwitch), [],
                             "预设树不显示启用开关（执行只认预设队列）")
            self.assertTrue(page.tree.dragEnabled(), "预设树必须可拖入队列")
            self.assertIn("[不在可执行窗口]", names[2],
                          "失败标签应显示在任务树任务名后")
            item = page.tree.topLevelItem(0).child(0)
            mime = page.tree.mime_for_item(item)
            self.assertIsNotNone(mime)
            from ui.widgets.preset_queue import PRESET_TASK_MIME
            self.assertEqual(bytes(mime.data(PRESET_TASK_MIME)).decode("utf-8"),
                             "每日分享")
            self.assertIsNone(page.tree.mime_for_item(page.tree.topLevelItem(0)),
                              "分组根节点不可拖入队列")
        finally:
            page.deleteLater()

    def test_idle_queue_duplicates_edit_remove_and_right_menu(self):
        page = self._page()
        emitted = []
        page.preset_queue_changed.connect(
            lambda cid, names: emitted.append((cid, list(names))))
        try:
            page._on_queue_task_dropped("每日分享", 0)
            page._on_queue_task_dropped("每日分享", 1)
            page._on_queue_task_dropped("金币招财", 2)
            self.assertEqual(emitted[-1][1], ["每日分享", "每日分享", "金币招财"])
            self.assertIn("共 3 个任务", page.queue_progress_label.text())
            # 队列行没有下次执行时间字段
            entries = page.queue_list.entries()
            for entry in entries:
                self.assertNotIn("next_run", entry)
            # 行体/序号、状态、右侧手柄布局存在
            row = page.queue_list.itemWidget(page.queue_list.item(0))
            self.assertTrue(row.handle.isEnabled() or row.handle._enabled)
            self.assertTrue(row.editable)
            # 拖拽排序（手柄 -> 队列；内部方法等价于 drop 结果）
            page._on_queue_move(0, 2)
            self.assertEqual(emitted[-1][1], ["每日分享", "金币招财", "每日分享"])
            # 右键仅移除，不提供执行
            menu = row.build_menu()
            self.assertIsNotNone(menu)
            texts = [a.text() for a in menu.actions() if a.text()]
            self.assertEqual(texts, ["从预设队列移除"])
            menu.deleteLater()
            # 移除待执行项
            page._on_queue_remove(1)
            self.assertEqual(emitted[-1][1], ["每日分享", "每日分享"])
            # 删除键路径
            page.queue_list._on_row_clicked(1)
            self.assertTrue(page.queue_list.delete_current())
            self.assertEqual(emitted[-1][1], ["每日分享"])
        finally:
            page.deleteLater()

    def test_running_only_pending_editable_and_prefix_fixed(self):
        page = self._page()
        emitted = []
        page.preset_queue_changed.connect(
            lambda cid, names: emitted.append((cid, list(names))))
        try:
            page.set_preset_queue(["每日分享", "金币招财", "每日分享", "天地战场"])
            page.set_preset_runtime(
                [
                    {"index": 0, "name": "每日分享", "status": "done",
                     "error": "", "label": ""},
                    {"index": 1, "name": "金币招财", "status": "running",
                     "error": "", "label": ""},
                    {"index": 2, "name": "每日分享", "status": "waiting",
                     "error": "", "label": ""},
                    {"index": 3, "name": "天地战场", "status": "waiting",
                     "error": "", "label": ""},
                ],
                {"total": 4, "completed": 1, "failed": 0, "skipped": 0,
                 "processed": 1, "current_index": 1, "running": True},
                True,
            )
            self.assertIn("执行进度 1/4", page.queue_progress_label.text())
            self.assertIn("共 4 个任务", page.queue_progress_label.text())
            self.assertTrue(page.queue_progress.isVisibleTo(page) or
                            not page.queue_progress.isHidden())
            list_ = page.queue_list
            row0 = list_.itemWidget(list_.item(0))
            row1 = list_.itemWidget(list_.item(1))
            row2 = list_.itemWidget(list_.item(2))
            self.assertFalse(row0.handle._enabled, "已执行项手柄禁用")
            self.assertFalse(row1.handle._enabled, "当前执行项手柄禁用")
            self.assertTrue(row2.handle._enabled, "待执行项手柄可用")
            self.assertIsNone(row0.build_menu(), "已执行项不可移除")
            # 修改前缀（当前/已执行）被忽略，不发出保存
            emitted.clear()
            page._on_queue_move(0, 2)
            page._on_queue_remove(0)
            self.assertEqual(emitted, [], "前缀不可重排/移除")
            # 仅未执行段排序
            page._on_queue_move(2, 3)
            self.assertEqual(emitted[-1][1],
                             ["每日分享", "金币招财", "天地战场", "每日分享"])
            # 从树拖入当前之后（落点 0 被夹到未执行段起点）
            page._on_queue_task_dropped("叛忍来袭", 0)
            self.assertEqual(emitted[-1][1],
                             ["每日分享", "金币招财", "叛忍来袭", "天地战场", "每日分享"])
            self.assertEqual(page.queue_list.entries()[0]["status"], "done")
            self.assertEqual(page.queue_list.entries()[1]["status"], "running")
            self.assertEqual(page.queue_list.entries()[2]["status"], "waiting")
        finally:
            page.deleteLater()

    def test_queue_failure_overlay_and_banner_after_stop(self):
        page = self._page()
        try:
            alert = {"scope": "task", "task_name": "天地战场",
                     "label": "不在可执行窗口",
                     "reason": "当前不在可执行窗口（窗口已过期）；请改用账号配置模式执行该任务",
                     "count": 1}
            page.set_preset_queue(["天地战场", "每日分享", "天地战场"])
            page.set_alerts([alert])
            self.assertFalse(page.alert_banner.isHidden())
            texts = [w.text() for w in page.alert_banner.findChildren(QLabel)]
            self.assertTrue(any("窗口已过期" in t and "账号配置模式" in t
                                for t in texts))
            entries = page.queue_list.entries()
            self.assertEqual([e["status"] for e in entries],
                             ["failed", "waiting", "failed"])
            self.assertEqual(entries[0]["label"], "不在可执行窗口")
            # 树失败标签
            tree_texts = []
            for i in range(page.tree.topLevelItemCount()):
                g = page.tree.topLevelItem(i)
                for j in range(g.childCount()):
                    tree_texts.append(g.child(j).text(0))
            self.assertTrue(any("天地战场" in t and "不在可执行窗口" in t
                                for t in tree_texts))
            # 关闭条幅发出 dismiss
            dismissed = []
            page.alert_dismissed.connect(lambda cid, key: dismissed.append((cid, key)))
            page.alert_banner.dismiss_requested.emit("天地战场")
            self.assertEqual(dismissed, [("Preset_1", "天地战场")])
        finally:
            page.deleteLater()

    def test_handle_is_only_drag_source(self):
        from ui.widgets import preset_queue as pq
        page = self._page()
        page.resize(1000, 600)
        page.show()
        self.app.processEvents()
        try:
            page._on_queue_task_dropped("每日分享", 0)
            self.app.processEvents()
            row = page.queue_list.itemWidget(page.queue_list.item(0))
            created = []
            drag_states = []
            pixmaps = []
            hotspots = []

            class _FakeDrag:
                def __init__(self, parent=None):
                    self.mime = None
                def setMimeData(self, mime):
                    self.mime = mime
                def setPixmap(self, pixmap):
                    pixmaps.append(pixmap)
                def setHotSpot(self, point):
                    hotspots.append(point)
                def exec(self, action):
                    created.append(self.mime)
                    drag_states.append(row._dragging)
                    return Qt.DropAction.MoveAction

            with mock.patch.object(pq, "QDrag", _FakeDrag):
                handle = row.handle
                press = _mouse_event(QEvent.Type.MouseButtonPress,
                                     Qt.MouseButton.LeftButton, QPoint(5, 5))
                handle.mousePressEvent(press)
                move = _mouse_event(QEvent.Type.MouseMove,
                                    Qt.MouseButton.LeftButton, QPoint(20, 5),
                                    Qt.MouseButton.LeftButton)
                handle.mouseMoveEvent(move)
            self.assertEqual(len(created), 1, "按住手柄拖动应启动排序拖拽")
            self.assertEqual(bytes(created[0].data(pq.PRESET_REORDER_MIME)),
                             b"0")
            self.assertEqual(drag_states, [True],
                             "拖动中的源项必须高亮（_dragging=True）")
            self.assertFalse(row._dragging, "拖拽结束/取消后源行高亮要恢复")
            self.assertTrue(pixmaps and not pixmaps[0].isNull(),
                            "拖动时应设置浮动快照（被移动项突出）")
            self.assertGreater(pixmaps[0].width(), row.width(),
                               "浮动快照带投影边距")
            self.assertTrue(hotspots)
            # 行体没有拖拽逻辑：移动行体不会产生 QDrag
            self.assertFalse(hasattr(row, "drag_started"))
        finally:
            page.hide()
            page.deleteLater()

    def test_real_drop_event_inserts_at_position_and_tree_drag_mime(self):
        from PySide6.QtCore import QMimeData
        from PySide6.QtGui import QDragEnterEvent, QDropEvent
        from PySide6.QtTest import QTest
        from ui.widgets import preset_queue as pq
        page = self._page()
        page.resize(1000, 600)
        page.show()
        emitted = []
        page.preset_queue_changed.connect(
            lambda cid, names: emitted.append(list(names)))
        try:
            page._on_queue_task_dropped("每日分享", 0)
            page._on_queue_task_dropped("金币招财", 1)
            self.app.processEvents()
            lst = page.queue_list
            rect0 = lst.visualItemRect(lst.item(0))
            rect1 = lst.visualItemRect(lst.item(1))
            self.assertGreater(rect1.height(), 0, "队列行应完成布局")
            self.assertGreater(rect1.top(), rect0.top())
            # 从任务树拖入：落在第 1 行中心上方 → 插入到 index 1
            mime = QMimeData()
            mime.setData(pq.PRESET_TASK_MIME, "天地战场".encode("utf-8"))
            pos = QPointF(rect1.left() + 20, rect1.top() + 2)
            enter = QDragEnterEvent(pos.toPoint(), Qt.DropAction.CopyAction,
                                    mime, Qt.MouseButton.LeftButton,
                                    Qt.KeyboardModifier.NoModifier)
            lst.dragEnterEvent(enter)
            self.assertTrue(enter.isAccepted())
            # 插入位置强调层：显示在落点（行上方），且外部拖入带＋徽标
            indicator = lst._drop_indicator
            self.assertFalse(indicator.isHidden(),
                             "拖入时应在落点显示插入位置强调")
            self.assertTrue(indicator._external,
                            "从任务树拖入应显示＋插入徽标")
            self.assertLessEqual(abs(indicator.geometry().center().y()
                                     - rect1.top()), 4,
                                 "强调层应位于插入位置附近")
            self.assertTrue(indicator.geometry().width() > 0)
            drop = QDropEvent(pos, Qt.DropAction.CopyAction, mime,
                              Qt.MouseButton.LeftButton,
                              Qt.KeyboardModifier.NoModifier)
            lst.dropEvent(drop)
            self.assertTrue(indicator.isHidden(), "放下后应隐藏插入强调层")
            QTest.qWait(20)
            self.app.processEvents()
            self.assertEqual(emitted[-1], ["每日分享", "天地战场", "金币招财"])
            # 真实鼠标按下+移动应触发 QTreeWidget 拖拽（NoSelection 曾导致拖不动，
            # 已改 SingleSelection + 透明高亮）；QDrag 替换为记录器避免阻塞在模态拖拽。
            group = page.tree.topLevelItem(0)
            task_item = group.child(0)
            tree = page.tree
            trect = tree.visualItemRect(task_item)
            tpos = trect.center()
            created = []

            class _FakeDrag:
                def __init__(self, parent=None):
                    self.mime = None
                def setMimeData(self, mime):
                    self.mime = mime
                def exec(self, action):
                    created.append(self.mime)
                    return Qt.DropAction.CopyAction

            with mock.patch.object(pq, "QDrag", _FakeDrag):
                press = _mouse_event(QEvent.Type.MouseButtonPress,
                                     Qt.MouseButton.LeftButton, tpos)
                QApplication.sendEvent(tree.viewport(), press)
                self.app.processEvents()
                for dx in (15, 45, 75):
                    move = _mouse_event(QEvent.Type.MouseMove,
                                        Qt.MouseButton.NoButton,
                                        tpos + QPoint(dx, 0),
                                        Qt.MouseButton.LeftButton)
                    QApplication.sendEvent(tree.viewport(), move)
                    self.app.processEvents()
                release = _mouse_event(QEvent.Type.MouseButtonRelease,
                                       Qt.MouseButton.LeftButton,
                                       tpos + QPoint(75, 0),
                                       Qt.MouseButton.NoButton)
                QApplication.sendEvent(tree.viewport(), release)
                self.app.processEvents()
            self.assertEqual(len(created), 1,
                             "从任务树按住拖动必须启动拖拽（可拖入预设队列）")
            self.assertEqual(
                bytes(created[0].data(pq.PRESET_TASK_MIME)).decode("utf-8"),
                "每日分享")
        finally:
            page.hide()
            page.deleteLater()

    def test_queue_appearance_spacing_no_scrollbar_no_left_bar_highlight(self):
        from PySide6.QtCore import QMimeData
        from PySide6.QtGui import QColor, QDragEnterEvent, QDragLeaveEvent
        from ui.resources.theme import COLORS, px
        from ui.widgets import preset_queue as pq
        page = self._page()
        page.resize(1000, 600)
        page.show()
        self.app.processEvents()
        try:
            page._on_queue_task_dropped("每日分享", 0)
            page._on_queue_task_dropped("金币招财", 1)
            self.app.processEvents()
            lst = page.queue_list
            # 需求：删除滑动控制条（队列自身无滚动条，滚轮仍可滚动）
            self.assertEqual(lst.verticalScrollBarPolicy(),
                             Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
                             "任务预设队列不显示滚动条")
            self.assertEqual(lst.horizontalScrollBarPolicy(),
                             Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            row = lst.itemWidget(lst.item(0))
            img = row.grab().toImage()
            card_bg = QColor(COLORS["card_bg"]).name()
            # 左侧不再有颜色条：行最左缘是行间隔（面板底色），不是状态色条
            self.assertEqual(img.pixelColor(0, img.height() // 2).name(),
                             card_bg, "子项左侧颜色条应已删除")
            # 子项之间留出上下间隔（行卡圆角内缩）
            self.assertEqual(img.pixelColor(img.width() // 2, 0).name(),
                             card_bg, "子项顶部应留间隔")
            self.assertEqual(img.pixelColor(img.width() // 2,
                                            img.height() - 1).name(),
                             card_bg, "子项底部应留间隔")
            # 行卡内部为卡片底色
            self.assertEqual(img.pixelColor(img.width() // 2, px(5)).name(),
                             QColor(COLORS["surface"]).name())
            # 拖动时源行必须高亮（绘制结果与常态不同）
            row.set_dragging(True)
            self.app.processEvents()
            dragged = row.grab().toImage()
            self.assertNotEqual(dragged, img, "拖动中的源项应有高亮表现")
            self.assertEqual(dragged.pixelColor(img.width() // 2, px(5)).name(),
                             QColor(COLORS["primary_bg"]).name())
            row.set_dragging(False)
            # 队列内排序拖拽（非外部）显示圆点版插入强调层
            rect = lst.visualItemRect(lst.item(1))
            mime = QMimeData()
            mime.setData(pq.PRESET_REORDER_MIME, b"0")
            pos = QPointF(rect.left() + 20, rect.top() + 2)
            enter = QDragEnterEvent(pos.toPoint(), Qt.DropAction.MoveAction,
                                    mime, Qt.MouseButton.LeftButton,
                                    Qt.KeyboardModifier.NoModifier)
            lst.dragEnterEvent(enter)
            self.assertFalse(lst._drop_indicator.isHidden())
            self.assertFalse(lst._drop_indicator._external,
                             "队列内拖动排序不应显示＋（外部拖入）徽标")
            lst.dragLeaveEvent(QDragLeaveEvent())
            self.assertTrue(lst._drop_indicator.isHidden())
        finally:
            page.hide()
            page.deleteLater()

    def test_drop_indicator_clamped_to_pending_prefix_when_running(self):
        """运行中从树拖入：插入强调不能画到已执行/当前前缀里，必须落在未执行段。"""
        from PySide6.QtCore import QMimeData
        from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent
        from ui.widgets import preset_queue as pq
        page = self._page()
        page.resize(1000, 600)
        page.show()
        self.app.processEvents()
        try:
            page.set_preset_queue(["每日分享", "金币招财", "每日分享"])
            page.set_preset_runtime(
                [
                    {"index": 0, "name": "每日分享", "status": "done",
                     "error": "", "label": ""},
                    {"index": 1, "name": "金币招财", "status": "waiting",
                     "error": "", "label": ""},
                    {"index": 2, "name": "每日分享", "status": "waiting",
                     "error": "", "label": ""},
                ],
                {"total": 3, "completed": 1, "failed": 0, "skipped": 0,
                 "processed": 1, "current_index": -1, "running": True},
                True,
            )
            self.app.processEvents()
            lst = page.queue_list
            rect0 = lst.visualItemRect(lst.item(0))
            rect1 = lst.visualItemRect(lst.item(1))
            mime = QMimeData()
            mime.setData(pq.PRESET_TASK_MIME, "天地战场".encode("utf-8"))
            pos = QPointF(rect0.left() + 20, rect0.top() + 2)
            enter = QDragEnterEvent(pos.toPoint(), Qt.DropAction.CopyAction,
                                    mime, Qt.MouseButton.LeftButton,
                                    Qt.KeyboardModifier.NoModifier)
            lst.dragEnterEvent(enter)
            self.assertEqual(lst._drop_index, 1,
                             "掉落/强调位置必须钳制到第一个未执行项")
            self.assertFalse(lst._drop_indicator.isHidden())
            self.assertLessEqual(
                abs(lst._drop_indicator.geometry().center().y()
                    - rect1.top()), 4,
                "强调层应显示在可编辑段起点，而不是已执行前缀上")
            self.assertTrue(lst._drop_indicator._external)
            lst.dragLeaveEvent(QDragLeaveEvent())
            self.assertTrue(lst._drop_indicator.isHidden())
        finally:
            page.hide()
            page.deleteLater()

    def test_config_page_has_no_preset_order_panel(self):
        from ui.views.config_page import ConfigSettingsPage
        payload = {"config_type": "临时", "setting_dics": {}, "tasks": {}}
        page = ConfigSettingsPage("Preset_1", payload, None)
        try:
            self.assertFalse(hasattr(page, "order_list"))
            self.assertFalse(hasattr(page, "_current_task_order"))
            self.assertNotIn("__task_order__",
                             [k for k, _ in page.changes()])
        finally:
            page.deleteLater()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 回归")
class AccountDetailFailureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def test_account_tree_all_tasks_and_failure_banner_labels(self):
        from PySide6.QtWidgets import QLabel
        from ui.views.detail import DetailPage
        from ui.widgets.cards import CardData
        page = DetailPage()
        page.set_card(CardData("Config_1", "账号", "account", "running"))
        rows = [
            _row("每日分享", "每日", enabled=True),
            _row("金币招财", "每日", enabled=False),
            _row("天地战场", "活动", enabled=True),
        ]
        page.load_tasks(rows)
        try:
            # 账号队列只显示启用任务（2 条），任务树显示全部 3 条（含禁用）
            self.assertEqual(page.task_model.rowCount(), 2)
            tree_children = 0
            for i in range(page.tree.topLevelItemCount()):
                g = page.tree.topLevelItem(i)
                tree_children += g.childCount()
                if g.text(0).startswith("每日"):
                    self.assertEqual(g.childCount(), 2)
            self.assertEqual(tree_children, 3,
                             "账号任务树也始终显示禁用任务（无「显示禁用」）")
            self.assertFalse(hasattr(page, "show_disabled"))
            alert = {"scope": "task", "task_name": "天地战场",
                     "label": "不在可执行窗口",
                     "reason": "窗口已过期；请改用账号配置模式执行该任务"}
            page.set_alerts([alert])
            self.assertFalse(page.alert_banner.isHidden())
            banner_text = " ".join(w.text() for w in
                                   page.alert_banner.findChildren(QLabel))
            self.assertIn("不在可执行窗口", banner_text)
            self.assertIn("账号配置模式", banner_text)
            self.assertTrue(any(r.failed and r.failure_label == "不在可执行窗口"
                                for r in page._all_tasks))
            # 失败标签绘制在任务树上
            found_badge = False
            for label in page.tree.findChildren(QLabel):
                if "不在可执行窗口" in label.text():
                    found_badge = True
            self.assertTrue(found_badge, "账号任务树失败行应显示失败标签")
        finally:
            page.deleteLater()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 回归")
class PresetCardsAndAppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def test_preset_actions_and_menu_labels(self):
        from ui.widgets.cards import PRESET_ACTIONS
        from ui.widgets.card_view import CardModel, CardView
        from ui.widgets.cards import CardData
        keys = [a[0] for a in PRESET_ACTIONS if a[0]]
        for key in ("start", "pause", "emu_start", "emu_stop", "game_start",
                    "launch_chain", "schedule_start"):
            self.assertIn(key, keys)
        labels = {a[0]: a[1] for a in PRESET_ACTIONS if a[0]}
        self.assertEqual(labels["start"], "执行一次")
        self.assertEqual(labels["pause"], "暂停执行")
        view = CardView()
        view.set_action_gate(lambda card, action: (True, ""))
        idle = CardData("Preset_1", "预设", "preset", "idle",
                        progress="共 2 个任务", task_count=2)
        model = CardModel([idle], view)
        view.setModel(model)
        try:
            menu = view.build_menu(model.index(0, 0))
            texts = [a.text() for a in menu.actions() if a.text()]
            self.assertIn("执行一次", texts)
            self.assertNotIn("暂停执行", texts)
            self.assertTrue(any("一键启动" in t and "执行预设" in t for t in texts))
            menu.deleteLater()
            running = CardData("Preset_1", "预设", "preset", "running",
                               current_task="每日分享")
            model.set_cards([running])
            menu = view.build_menu(model.index(0, 0))
            texts = [a.text() for a in menu.actions() if a.text()]
            self.assertIn("暂停执行", texts)
            self.assertNotIn("执行一次", texts)
            menu.deleteLater()
        finally:
            view.deleteLater()

    def test_cards_from_summary_and_failed_card_draw(self):
        from PySide6.QtGui import QPainter, QPixmap
        from ui.widgets.cards import CARD_H, CARD_W, CardData, draw_card
        from ui.widgets.card_view import cards_from_configs
        cards = cards_from_configs([
            {"id": "Preset_9", "username": "预设队列",
             "config_type": "临时", "preset_queue_count": 4},
            {"id": "Config_9", "username": "账号", "config_type": "持久"},
        ])
        preset, account = cards
        self.assertEqual(preset.kind, "preset")
        self.assertEqual(preset.task_count, 4)
        self.assertEqual(preset.progress, "共 4 个任务")
        self.assertEqual(account.kind, "account")
        self.assertEqual(account.progress, "")
        # 失败标签 + 进度/任务数绘制不崩（预设运行中失败仍带失败标签）
        pm = QPixmap(CARD_W, CARD_H)
        pm.fill()
        painter = QPainter(pm)
        try:
            draw_card(painter, pm.rect(), CardData(
                "Preset_9", "预设队列", "preset", "running", "2/4", "",
                task_count=4, failed_count=1, failed_label="不在可执行窗口"))
        finally:
            painter.end()
        self.assertFalse(pm.isNull())

    def test_only_preset_cards_show_progress_and_task_count(self):
        """账号配置首页卡片保持原样：不画进度条/启用任务数；预设卡片正常显示。"""
        from PySide6.QtGui import QPainter, QPixmap
        from ui.widgets.cards import (
            CARD_H, CARD_W, CardData, card_progress_text, draw_card,
        )
        account = CardData("Config_1", "账号", "account", "running",
                           "3/14", "", task_count=14)
        account_plain = CardData("Config_1", "账号", "account", "running",
                                 "", "", task_count=0)
        self.assertEqual(card_progress_text(account), "",
                         "账号卡片不得输出启用任务数/所有任务数或进度文本")
        self.assertEqual(card_progress_text(account_plain), "")
        preset_running = CardData("Preset_1", "预设", "preset", "running",
                                  "2/4", "", task_count=4)
        preset_idle = CardData("Preset_2", "预设2", "preset", "idle",
                               "", "", task_count=3)
        self.assertEqual(card_progress_text(preset_running), "2/4")
        self.assertEqual(card_progress_text(preset_idle), "共 3 个任务")

        def _render(card):
            pm = QPixmap(CARD_W, CARD_H)
            pm.fill()
            painter = QPainter(pm)
            try:
                draw_card(painter, pm.rect(), card)
            finally:
                painter.end()
            return pm.toImage()

        # 账号卡片：带/不带 progress/task_count 绘制结果必须完全一致（不绘制进度）
        self.assertEqual(_render(account), _render(account_plain),
                         "账号配置卡片不应因 progress/task_count 改变绘制结果")
        # 预设卡片：运行进度/空闲任务组必须参与绘制
        self.assertNotEqual(_render(preset_running),
                            _render(CardData("Preset_1", "预设", "preset",
                                             "running", "", "")))
        self.assertNotEqual(_render(preset_idle),
                            _render(CardData("Preset_2", "预设2", "preset",
                                             "idle", "", "")))

    def test_pause_card_action_stops_preset_scheduler(self):
        from ui.app import MainWindow
        window = MainWindow(demo=True)
        calls = []

        class _FakeHttp:
            def post(self, path, payload=None, timeout=None, tag=""):
                calls.append(("POST", path))
            def get(self, path, **kwargs):
                calls.append(("GET", path))

        window._http = _FakeHttp()
        preset = next(c for c in window._all_cards if c.kind == "preset")
        preset.state = "running"
        window.home.update_card(preset)
        try:
            window._perform_card_action(preset.id, "pause")
            self.assertIn(("POST", f"/api/scheduler/stop/{preset.id}"), calls)
        finally:
            window.deleteLater()

    def test_cached_runtime_state_does_not_disable_cards(self):
        from types import SimpleNamespace
        from ui.app import MainWindow
        window = MainWindow(demo=True)
        try:
            preset = next(c for c in window._all_cards if c.kind == "preset")
            account = next(c for c in window._all_cards if c.kind == "account")
            window._ui_set(preset.id, "runtime_state",
                           {"emulator": False, "game": False})
            window._ui_set(account.id, "runtime_state",
                           {"emulator": False, "game": False})
            enabled, _reason = window._card_action_gate(preset, "start")
            self.assertTrue(enabled, "预设「执行一次」不能因模拟器/火影未启动被置灰")
            enabled, reason = window._card_action_gate(account, "start")
            self.assertTrue(enabled, "账号启动也不得被旧 runtime_state 缓存置灰")
            self.assertEqual(reason, "")
            # 点击后的新状态仍由 _apply_runtime_state 统一门禁/确认。
            window._ui_set(account.id, "pending_run_action", "start")
            calls = []
            window._http = SimpleNamespace(
                post=lambda *a, **k: calls.append("POST"),
                get=lambda *a, **k: calls.append("GET"))
            window._apply_runtime_state(
                account.id, {"emulator": False, "game": False})
            self.assertEqual(calls, [], "新鲜状态未就绪时账号启动仍需拦截")
        finally:
            window.deleteLater()

    def test_preset_runtime_state_offers_launch_chain(self):
        from ui.app import MainWindow
        window = MainWindow(demo=True)
        calls = []
        launched = []

        class _FakeHttp:
            def post(self, path, payload=None, timeout=None, tag=""):
                calls.append(("POST", path))
            def get(self, path, **kwargs):
                calls.append(("GET", path))
            def put(self, path, payload=None, **kwargs):
                calls.append(("PUT", path))

        window._http = _FakeHttp()
        window._launch_poll = lambda cid, attempt: launched.append((cid, attempt))
        preset = next(c for c in window._all_cards if c.kind == "preset")
        try:
            window._ui_set(preset.id, "pending_run_action", "start")
            with mock.patch.object(QMessageBox, "question",
                                   return_value=QMessageBox.StandardButton.Yes) as ask:
                window._apply_runtime_state(
                    preset.id, {"emulator": False, "game": False})
            self.assertTrue(ask.called)
            self.assertIn(("POST", f"/api/device/{preset.id}/launch-chain"), calls)
            self.assertEqual(launched, [(preset.id, 0)])
            self.assertEqual(window._ui_get(preset.id, "pending_run_action", ""), "")
            # 取消确认：不启动一键启动
            calls.clear()
            launched.clear()
            window._ui_set(preset.id, "pending_run_action", "start")
            with mock.patch.object(QMessageBox, "question",
                                   return_value=QMessageBox.StandardButton.No):
                window._apply_runtime_state(
                    preset.id, {"emulator": False, "game": False})
            self.assertEqual(calls, [])
            self.assertEqual(launched, [])
        finally:
            window.deleteLater()

    def test_preset_queue_live_save_serializes_and_coalesces(self):
        from ui.app import MainWindow
        window = MainWindow(demo=True)
        calls = []

        class _FakeHttp:
            def put(self, path, payload=None, timeout=None, tag=""):
                calls.append((path, list((payload or {}).get("queue") or [])))
            def get(self, path, **kwargs):
                calls.append((path, None))
            def post(self, *a, **k):
                pass

        window._http = _FakeHttp()
        preset = next(c for c in window._all_cards if c.kind == "preset")
        page = window.preset_detail
        page.set_card(preset)
        window._detail_cid = preset.id
        window.detail = page
        window.stack.setCurrentWidget(page)
        window._preset_queues[preset.id] = ["默认"]
        try:
            window._on_preset_queue_changed(preset.id, ["A", "B"])
            self.assertEqual(calls, [(f"/api/configs/{preset.id}/preset-queue",
                                      ["A", "B"])])
            self.assertIn(preset.id, window._preset_queue_inflight)
            # 在途时再次编辑：只记最新，不并发发第二个 PUT
            window._on_preset_queue_changed(preset.id, ["B", "A"])
            self.assertEqual(len(calls), 1)
            self.assertEqual(window._preset_queue_latest[preset.id], ["B", "A"])
            # 旧回执到达：发现还有最新编辑，继续发送最新队列
            window._on_preset_queue_response(preset.id, {
                "ok": True, "queue": ["A", "B"], "count": 2, "runtime": None})
            self.assertEqual(calls[-1], (f"/api/configs/{preset.id}/preset-queue",
                                         ["B", "A"]))
            self.assertIn(preset.id, window._preset_queue_inflight)
            # 最新回执到达：落定
            window._on_preset_queue_response(preset.id, {
                "ok": True, "queue": ["B", "A"], "count": 2, "runtime": None})
            self.assertNotIn(preset.id, window._preset_queue_inflight)
            self.assertNotIn(preset.id, window._preset_queue_latest)
            self.assertEqual(window._preset_queues[preset.id], ["B", "A"])
            self.assertEqual(preset.progress, "共 2 个任务")
            self.assertEqual(preset.task_count, 2)
        finally:
            window.deleteLater()

    def test_snapshot_stop_keeps_failure_labels_and_drops_stale_progress(self):
        from ui.app import MainWindow
        from ui.widgets.cards import CardData
        window = MainWindow(demo=True)
        window._http = None
        preset = next(c for c in window._all_cards if c.kind == "preset")
        page = window.preset_detail
        page.set_card(CardData(preset.id, preset.name, "preset", "running",
                               current_task="金币招财"))
        preset.state = "running"
        preset.current_task = "金币招财"
        window._detail_cid = preset.id
        window.detail = page
        window.stack.setCurrentWidget(page)
        window._config_tasks[preset.id] = {
            "每日分享": {"类型": 0, "是否启用": False, "基础优先级": 1},
            "金币招财": {"类型": 0, "是否启用": False, "基础优先级": 2},
        }
        window._preset_queues[preset.id] = ["每日分享", "每日分享", "金币招财"]
        page.load_tasks(window._preset_rows(preset.id, []))
        page.set_preset_queue(window._preset_queues[preset.id])
        alert = {"scope": "task", "task_name": "每日分享",
                 "label": "不在可执行窗口",
                 "reason": "当前不在可执行窗口（窗口已过期）；请改用账号配置模式执行该任务",
                 "count": 1}
        running_snap = {
            "config_id": preset.id, "running": True, "starting": False,
            "stopping": False, "status": "running", "tasks": [],
            "alerts": [alert],
            "preset_queue": [
                {"index": 0, "name": "每日分享", "status": "failed",
                 "error": alert["reason"], "label": alert["label"]},
                {"index": 1, "name": "每日分享", "status": "skipped",
                 "error": "同名任务本轮已失败关闭", "label": ""},
                {"index": 2, "name": "金币招财", "status": "waiting",
                 "error": "", "label": ""},
            ],
            "preset_progress": {"total": 3, "completed": 0, "failed": 1,
                                "skipped": 1, "processed": 2, "waiting": 1,
                                "current_index": -1, "running": False},
        }
        try:
            window._apply_snapshot(running_snap)
            self.assertEqual(preset.progress, "2/3")
            self.assertEqual(preset.failed_count, 1)
            self.assertEqual(preset.task_count, 3)
            self.assertEqual(preset.state, "running")
            self.assertFalse(page.alert_banner.isHidden())
            entries = page.queue_list.entries()
            self.assertEqual([e["status"] for e in entries],
                             ["failed", "skipped", "waiting"])
            self.assertTrue(any("账号配置模式" in t for t in
                                [w.text() for w in page.alert_banner.findChildren(QLabel)]))
            # 停止/失败后的尾帧：无 tasks/preset_queue；不得回退显示 2/3 旧进度或丢失败标记
            stop_snap = {
                "config_id": preset.id, "running": False, "starting": False,
                "stopping": False, "status": "stopped", "tasks": [],
                "alerts": [alert], "stop_error": "", "start_error": "",
            }
            window._apply_snapshot(stop_snap)
            self.assertEqual(preset.state, "error")
            self.assertEqual(preset.progress, "共 3 个任务")
            self.assertEqual(preset.failed_count, 1)
            self.assertEqual(preset.current_task, "")
            self.assertFalse(page.alert_banner.isHidden())
            entries = page.queue_list.entries()
            self.assertEqual([e["status"] for e in entries],
                             ["failed", "failed", "waiting"])
            self.assertEqual(entries[0]["label"], "不在可执行窗口")
            # 任务树失败标签
            tree_texts = []
            for i in range(page.tree.topLevelItemCount()):
                g = page.tree.topLevelItem(i)
                for j in range(g.childCount()):
                    tree_texts.append(g.child(0).text(0) if False else g.child(j).text(0))
            self.assertTrue(any("每日分享" in t and "不在可执行窗口" in t
                                for t in tree_texts))
        finally:
            window.deleteLater()

    def test_empty_preset_queue_blocks_start_and_launch_chain(self):
        from ui.app import MainWindow
        window = MainWindow(demo=True)
        calls = []

        class _FakeHttp:
            def post(self, path, payload=None, timeout=None, tag=""):
                calls.append(("POST", path))
            def get(self, path, **kwargs):
                calls.append(("GET", path))

        window._http = _FakeHttp()
        preset = next(c for c in window._all_cards if c.kind == "preset")
        window._preset_queues[preset.id] = []
        preset.task_count = 0
        try:
            window._perform_card_action(preset.id, "start")
            window._perform_card_action(preset.id, "launch_chain")
            self.assertEqual(calls, [], "空预设队列不应拉起模拟器/启动调度器")
            window._on_start_requested(preset.id)
            self.assertEqual(calls, [], "详情页启动入口也应拦截空预设队列")
        finally:
            window.deleteLater()

    def test_preset_queue_put_failure_rolls_back_confirmed_queue(self):
        from ui.app import MainWindow
        window = MainWindow(demo=True)
        calls = []

        class _FakeHttp:
            def put(self, path, payload=None, timeout=None, tag=""):
                calls.append(("PUT", path, list((payload or {}).get("queue") or [])))
            def get(self, path, **kwargs):
                calls.append(("GET", path))
            def post(self, *a, **k):
                pass

        window._http = _FakeHttp()
        preset = next(c for c in window._all_cards if c.kind == "preset")
        page = window.preset_detail
        page.set_card(preset)
        window._detail_cid = preset.id
        window.detail = page
        page.set_preset_queue(["A", "B"])
        window._preset_queues[preset.id] = ["A", "B"]
        window._preset_queue_confirmed[preset.id] = ["A", "B"]
        try:
            window._on_preset_queue_changed(preset.id, ["B", "A"])
            self.assertEqual(window._preset_queues[preset.id], ["B", "A"])
            self.assertEqual(calls[-1][0], "PUT")
            window._on_http_failed(
                f"/api/configs/{preset.id}/preset-queue", "500 保存失败")
            self.assertEqual(window._preset_queues[preset.id], ["A", "B"],
                             "保存失败必须回滚到后端已确认队列")
            self.assertEqual(page._saved_queue, ["A", "B"])
            self.assertEqual(calls[-1], ("GET", f"/api/configs/{preset.id}/preset-queue"))
            self.assertNotIn(preset.id, window._preset_queue_inflight)
        finally:
            window.deleteLater()

    def test_account_snapshot_stop_keeps_banner_and_failed_labels(self):
        from ui.app import MainWindow
        window = MainWindow(demo=True)
        window._http = None
        account = next(c for c in window._all_cards if c.kind == "account")
        page = window.account_detail
        page.set_card(account)
        window._detail_cid = account.id
        window.detail = page
        window.stack.setCurrentWidget(page)
        window._config_tasks[account.id] = {
            "每日分享": {"类型": 0, "是否启用": True, "基础优先级": 1},
            "金币招财": {"类型": 0, "是否启用": True, "基础优先级": 2},
        }
        page.load_tasks(window._tasks_from_config(
            {"tasks": window._config_tasks[account.id]}, alerts=[]))
        alert = {"scope": "task", "task_name": "每日分享",
                 "label": "跳转失败",
                 "reason": "TransitionFailedError: 无路径；请改用账号配置模式",
                 "count": 1}
        try:
            window._apply_snapshot({
                "config_id": account.id, "running": False, "starting": False,
                "stopping": False, "status": "stopped", "tasks": [],
                "alerts": [alert], "start_error": "", "stop_error": "",
            })
            self.assertEqual(account.state, "error")
            self.assertEqual(account.failed_count, 1)
            self.assertFalse(page.alert_banner.isHidden())
            texts = " ".join(w.text() for w in page.alert_banner.findChildren(QLabel))
            self.assertIn("跳转失败", texts)
            self.assertTrue(any(r.failed and r.failure_label == "跳转失败"
                                for r in page._all_tasks))
            # 任务树失败标签
            self.assertTrue(any("跳转失败" in label.text()
                                for label in page.tree.findChildren(QLabel)))
            # 账号队列失败行保留（失败项按既有排序落到后面，按名字查找）
            rows = [page.task_model.row_at(i)
                    for i in range(page.task_model.rowCount())]
            failed = next(r for r in rows if r.name == "每日分享")
            self.assertTrue(failed.failed)
            self.assertEqual(failed.failure_label, "跳转失败")
        finally:
            window.deleteLater()

    def test_open_detail_routes_preset_and_account_to_separate_pages(self):
        from ui.app import MainWindow
        from ui.views.detail import DetailPage
        from ui.views.preset_detail import PresetDetailPage
        window = MainWindow(demo=True)
        try:
            preset = next(c for c in window._all_cards if c.kind == "preset")
            account = next(c for c in window._all_cards if c.kind == "account")
            window.open_detail(preset.id)
            self.assertIsInstance(window.detail, PresetDetailPage)
            self.assertIs(window.stack.currentWidget(), window.preset_detail)
            window._back_to_home()
            window.open_detail(account.id)
            self.assertIsInstance(window.detail, DetailPage)
            self.assertIs(window.stack.currentWidget(), window.account_detail)
        finally:
            window.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
