# -*- coding: utf-8 -*-
"""UI 启动自适应 / 卡片三档 / 日志折叠回归（全离线，Qt offscreen）。

对应 2026-12-21 用户决策：
1. 启动按屏幕可用区域/缩放自动选 UI 缩放档与窗口大小；
2. 卡片大/中/小：中=线性 ×0.75；小=无预览紧凑两行，保留预设进度；
3. 顶部行右侧大/中/小选择器；日志折叠/恢复+动画；记住卡片大小/折叠状态
   （隐藏设置，不在全局设置页显示）。
"""
import os
import sys
import time
import types
import unittest
from pathlib import Path

os.environ.setdefault("XUAN_THEME_MODE", "light")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

try:
    import PySide6  # noqa: F401
    _HAS_QT = True
except ImportError:  # pragma: no cover
    _HAS_QT = False


class _FakeHttp:
    def __init__(self):
        self.puts = []

    def put(self, path, payload):
        self.puts.append((path, dict(payload)))


def _wait(app, ms=250):
    from PySide6.QtCore import QEventLoop, QTimer

    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


class StartupAdaptiveTest(unittest.TestCase):
    def test_auto_scale_levels(self):
        from ui.startup import auto_scale_for_available

        self.assertEqual(auto_scale_for_available(1920, 1040), 1.25)
        self.assertEqual(auto_scale_for_available(1536, 824), 1.10)
        self.assertEqual(auto_scale_for_available(1366, 728), 1.00)
        self.assertEqual(auto_scale_for_available(1280, 680), 0.90)
        self.assertEqual(auto_scale_for_available(800, 600), 0.90)
        # devicePixelRatio 不改变逻辑像素判定（Qt availableGeometry 已含系统缩放）
        self.assertEqual(auto_scale_for_available(1536, 824, 1.25), 1.10)

    def test_window_geometry_fits_available_screen(self):
        from ui.startup import window_geometry_for_screen

        cases = [
            # avail x, y, w, h, scale, expect exact for first
            (0, 0, 1920, 1040, 1.25),
            (0, 0, 1536, 824, 1.10),
            (0, 0, 1280, 680, 0.90),
            (0, 0, 1366, 728, 1.00),
            (0, 0, 800, 600, 0.90),
            (1920, 0, 2560, 1400, 1.25),
        ]
        for x, y, w, h, scale in cases:
            geo = window_geometry_for_screen(x, y, w, h, scale=scale)
            self.assertLessEqual(geo.width, w, (w, h, geo))
            self.assertLessEqual(geo.height, h, (w, h, geo))
            self.assertGreaterEqual(geo.width, 1)
            self.assertGreaterEqual(geo.height, 1)
            self.assertGreaterEqual(geo.x, x)
            self.assertGreaterEqual(geo.y, y)
            self.assertLessEqual(geo.x + geo.width, x + w)
            self.assertLessEqual(geo.y + geo.height, y + h)
            self.assertLessEqual(geo.min_width, geo.width)
            self.assertLessEqual(geo.min_height, geo.height)
            self.assertLessEqual(geo.min_width, w)
            self.assertLessEqual(geo.min_height, h)
        wide = window_geometry_for_screen(0, 0, 1920, 1040, scale=1.25)
        self.assertEqual((wide.width, wide.height), (1380, 860))
        self.assertEqual((wide.x, wide.y), (270, 90))
        second = window_geometry_for_screen(1920, 0, 1280, 680, scale=0.90)
        self.assertGreaterEqual(second.x, 1920,
                                "多屏时应在当前屏幕可用区域内居中，而不是回到主屏")

    def test_cli_size_default_is_auto(self):
        from ui.main import _parse

        self.assertEqual(_parse([]).size, "")
        self.assertEqual(_parse(["--size", "1280x720"]).size, "1280x720")


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 用例")
class CardModesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_metrics_large_medium_small(self):
        from ui.resources.theme import px
        from ui.widgets.cards import (
            CARD_H, CARD_W, COVER_H, MEDIUM_SCALE, SMALL_H, SMALL_W,
            card_metrics, normalize_card_mode,
        )

        large = card_metrics("large")
        self.assertEqual((large.width, large.height), (CARD_W, CARD_H))
        self.assertEqual(large.cover_h, COVER_H)
        self.assertTrue(large.show_cover)

        medium = card_metrics("medium")
        self.assertEqual(medium.width, max(1, round(CARD_W * MEDIUM_SCALE)))
        self.assertEqual(medium.height, max(1, round(CARD_H * MEDIUM_SCALE)))
        self.assertEqual(medium.cover_h, max(1, round(COVER_H * MEDIUM_SCALE)))
        self.assertEqual(medium.factor, 0.75)
        self.assertTrue(medium.show_cover)

        small = card_metrics("small")
        self.assertEqual((small.width, small.height), (SMALL_W, SMALL_H))
        self.assertFalse(small.show_cover)
        self.assertEqual(small.cover_h, 0)
        self.assertEqual(card_metrics("nonsense").mode, "large")
        self.assertEqual(normalize_card_mode("MEDIUM"), "medium")
        self.assertGreater(px(1), 0)

    def test_draw_all_modes_cover_and_compact(self):
        from PySide6.QtGui import QPainter, QPixmap
        from ui.widgets.cards import (
            CardData, card_metrics, card_progress_text, draw_card,
        )

        cases = [
            CardData("Config_1", "玄不救非", "account", "running", "6/14",
                     "05:01", current_task="追击晓组织", failed_count=2,
                     failed_label="超时"),
            CardData("Preset_1", "每日一条龙", "preset", "running", "2/4",
                     "", current_task="小队突袭", task_count=4),
            CardData("Preset_2", "预设空闲", "preset", "idle", "", "",
                     task_count=3),
            CardData("Config_2", "小号B", "account", "idle", "", "05:01"),
        ]
        for mode in ("large", "medium", "small"):
            m = card_metrics(mode)
            for card in cases:
                pm = QPixmap(m.width, m.height)
                pm.fill()
                p = QPainter(pm)
                try:
                    draw_card(p, pm.rect(), card, mode=mode)
                finally:
                    p.end()
                self.assertFalse(pm.isNull())
        self.assertEqual(card_progress_text(cases[1]), "2/4",
                         "小档必须保留预设进度文本")
        self.assertEqual(card_progress_text(cases[0]), "",
                         "账号配置不显示进度")

    def test_main_window_selector_switch_and_preview_gating(self):
        from ui.app import MainWindow
        from ui.widgets.cards import CardData

        w = MainWindow(demo=True)
        self.addCleanup(w.deleteLater)
        w.resize(1380, 820)
        w.show()
        _wait(self.app, 150)
        try:
            self.assertEqual(w.home.size_mode(), "large")
            self.assertEqual(w.card_size_selector.mode(), "large")
            self.assertTrue(w.home.preview_enabled)
            large_grid = w.home.gridSize()
            # 选中集合跨档位保留
            model = w.home.model()
            expected_selected = [model.card_at(0).id, model.card_at(1).id]
            w.home._select_ids(expected_selected)
            w.card_size_selector._buttons["medium"].click()
            _wait(self.app, 120)
            self.assertEqual(w.home.size_mode(), "medium")
            self.assertEqual(w.home._card_delegate.mode(), "medium")
            self.assertEqual(w.home.size_mode(), w.card_size_selector.mode())
            medium_grid = w.home.gridSize()
            self.assertLess(medium_grid.width(), large_grid.width())
            self.assertLess(medium_grid.height(), large_grid.height())
            self.assertEqual(sorted(w.home.selected_ids()),
                             sorted(expected_selected),
                             "切换档位不应丢选中")
            w.card_size_selector._buttons["small"].click()
            _wait(self.app, 120)
            self.assertEqual(w.home.size_mode(), "small")
            self.assertFalse(w.home.preview_enabled)
            small_grid = w.home.gridSize()
            self.assertLess(small_grid.height(), medium_grid.height())

            # 小档：卡片墙不订阅视频、不轮询缩略图；详情页仍 15fps
            w._all_cards = [CardData("Config_1", "A", "account", "running",
                                     current_task="task")]
            w._detail_cid = ""
            self.assertEqual(w._video_wanted(), {},
                             "小档卡片墙应停止实时画面订阅")
            thumbs = types.SimpleNamespace(ids=[], set_ids=lambda ids: setattr(thumbs, "ids", list(ids)))
            w._thumbs = thumbs
            w._refresh_thumbs()
            self.assertEqual(thumbs.ids, [], "小档不应轮询卡片缩略图")
            w._detail_cid = "Config_1"
            self.assertEqual(w._video_wanted(), {"Config_1": 15},
                             "详情页预览不受小档影响")
            w._detail_cid = ""
            # 切回大档：恢复缩略图轮询（demo 下 running 卡片）
            w._thumbs = thumbs
            _wait(self.app, 50)
            w.card_size_selector._buttons["large"].click()
            _wait(self.app, 120)
            self.assertTrue(w.home.preview_enabled)
            w._ws = None
            w._all_cards = [CardData("Config_1", "A", "account", "running",
                                     current_task="task")]
            w._thumbs = thumbs
            w._refresh_thumbs()
            self.assertEqual(thumbs.ids, ["Config_1"],
                             "切回大档后应恢复缩略图轮询")
        finally:
            w.close()

    def test_card_mode_persists_to_hidden_setting(self):
        from ui.app import MainWindow

        w = MainWindow(demo=True)
        self.addCleanup(w.deleteLater)
        fake = _FakeHttp()
        w._http = fake
        w.set_card_size_mode("medium", persist=True)
        self.assertIn(("卡片大小", "medium"),
                      [(p.get("key"), p.get("value")) for _, p in fake.puts])
        w.set_card_size_mode("small", persist=True)
        self.assertEqual([p["value"] for _, p in fake.puts], ["medium", "small"])


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 用例")
class SliderSelectorTest(unittest.TestCase):
    """卡片大小选择器：单容器滑动分段（2026-12-21 方案 A）。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def _window(self):
        from ui.app import MainWindow

        w = MainWindow(demo=True)
        self.addCleanup(w.deleteLater)
        w.resize(1280, 800)
        w.show()
        _wait(self.app, 200)
        return w

    def test_single_container_layout_and_programmatic_snap(self):
        from PySide6.QtCore import QRectF
        from ui.resources.theme import px
        from ui.widgets.cards import CARD_MODES

        w = self._window()
        try:
            sel = w.card_size_selector
            pad, seg, height = px(3), px(38), px(27)
            self.assertEqual(sel.objectName(), "CardSizeSelector")
            self.assertEqual((sel.width(), sel.height()),
                             (seg * 3 + pad * 2, height))
            self.assertEqual(sel.sizeHint().width(), sel.width())
            self.assertEqual(sel.sizeHint().height(), sel.height())
            self.assertTrue(sel.isVisible())

            for i, mode in enumerate(CARD_MODES):
                btn = sel._buttons[mode]
                self.assertEqual(btn.property("variant"), "segment")
                self.assertTrue(btn.isCheckable())
                self.assertEqual(
                    (btn.x(), btn.y(), btn.width(), btn.height()),
                    (pad + i * seg, pad, seg, height - pad * 2),
                    f"{mode} 分段按钮应恰好覆盖滑块区域")
            self.assertTrue(sel._buttons["large"].isChecked())
            self.assertFalse(sel._buttons["medium"].isChecked())
            self.assertFalse(sel._buttons["small"].isChecked())
            self.assertEqual(sel.thumb_position(), 0.0)
            self.assertEqual(sel.thumb_rect(),
                             QRectF(pad, pad, seg, height - pad * 2))
            self.assertIn("大：", sel._buttons["large"].toolTip())
            self.assertIn("中：", sel._buttons["medium"].toolTip())
            self.assertIn("小：", sel._buttons["small"].toolTip())
            self.assertEqual(sel._buttons["medium"].accessibleName(),
                             "卡片大小：中")

            # set_mode 为程序化恢复：直接落位、不播动画、不发 changed 信号
            changed = []
            sel.changed.connect(changed.append)
            for i, mode in enumerate(CARD_MODES):
                sel.set_mode(mode)
                self.assertFalse(sel.is_animating())
                self.assertEqual(sel.mode(), mode)
                self.assertEqual(sel.thumb_position(), float(i))
                self.assertEqual(sel.thumb_rect().toRect(),
                                 sel._buttons[mode].geometry())
                self.assertTrue(sel._buttons[mode].isChecked())
            self.assertEqual(changed, [])
        finally:
            w.close()

    def test_click_slides_thumb_and_rapid_clicks_retarget(self):
        w = self._window()
        try:
            sel = w.card_size_selector
            changed = []
            sel.changed.connect(changed.append)

            sel._buttons["medium"].click()
            self.assertEqual(sel.mode(), "medium")
            self.assertEqual(w.home.size_mode(), "medium")
            self.assertEqual(changed, ["medium"])
            # MainWindow 的 set_mode 回声不得把滑动动画瞬间吸到终点
            self.assertTrue(sel.is_animating())
            self.assertLess(sel.thumb_position(), 0.5)
            _wait(self.app, 240)
            self.assertFalse(sel.is_animating())
            self.assertAlmostEqual(sel.thumb_position(), 1.0, places=3)
            self.assertEqual(sel.thumb_rect().toRect(),
                             sel._buttons["medium"].geometry())

            # 点击已选中的分段：不重复发信号、不启动动画
            sel._buttons["medium"].click()
            self.assertEqual(changed, ["medium"])
            self.assertFalse(sel.is_animating())

            # 动画中途再次点击：从当前位置继续滑向新的目标
            sel._buttons["small"].click()
            self.assertTrue(sel.is_animating())
            self.assertEqual(sel.mode(), "small")
            sel._buttons["large"].click()
            self.assertEqual(sel.mode(), "large")
            self.assertEqual(w.home.size_mode(), "large")
            self.assertTrue(sel.is_animating())
            _wait(self.app, 260)
            self.assertFalse(sel.is_animating())
            self.assertAlmostEqual(sel.thumb_position(), 0.0, places=3)
            self.assertEqual(changed, ["medium", "small", "large"])
        finally:
            w.close()

    def test_keyboard_arrows_home_end(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        w = self._window()
        try:
            sel = w.card_size_selector
            QTest.keyClick(sel._buttons["large"], Qt.Key.Key_Right)
            self.assertEqual(sel.mode(), "medium")
            _wait(self.app, 220)
            self.assertAlmostEqual(sel.thumb_position(), 1.0, places=3)

            QTest.keyClick(sel._buttons["medium"], Qt.Key.Key_End)
            self.assertEqual(sel.mode(), "small")
            _wait(self.app, 220)
            self.assertAlmostEqual(sel.thumb_position(), 2.0, places=3)

            QTest.keyClick(sel._buttons["small"], Qt.Key.Key_Home)
            self.assertEqual(sel.mode(), "large")
            _wait(self.app, 220)
            self.assertAlmostEqual(sel.thumb_position(), 0.0, places=3)

            # 边界键不越界；反向键可用
            QTest.keyClick(sel._buttons["large"], Qt.Key.Key_Left)
            self.assertEqual(sel.mode(), "large")
            QTest.keyClick(sel._buttons["large"], Qt.Key.Key_Up)
            self.assertEqual(sel.mode(), "large")
            QTest.keyClick(sel._buttons["large"], Qt.Key.Key_Down)
            self.assertEqual(sel.mode(), "medium")
            _wait(self.app, 220)
            self.assertAlmostEqual(sel.thumb_position(), 1.0, places=3)
        finally:
            w.close()

    def test_mouse_focus_has_no_outline_and_keyboard_focus_ring(self):
        from PySide6.QtCore import QCoreApplication, QEvent, Qt
        from PySide6.QtGui import QFocusEvent
        from ui.resources import theme

        w = self._window()
        try:
            sel = w.card_size_selector
            self.assertNotIn(
                'QPushButton[variant="segment"]:focus', theme.qss(),
                "QSS 不得再为分段按钮设置 :focus 边框（会画出方形蓝框）")
            small = sel._buttons["small"]
            large = sel._buttons["large"]

            QCoreApplication.sendEvent(
                small, QFocusEvent(QEvent.Type.FocusIn,
                                   Qt.FocusReason.MouseFocusReason))
            self.assertFalse(sel.focus_ring_visible(),
                             "鼠标选中/聚焦不能出现额外蓝色线框")
            QCoreApplication.sendEvent(
                small, QFocusEvent(QEvent.Type.FocusOut,
                                   Qt.FocusReason.MouseFocusReason))

            QCoreApplication.sendEvent(
                small, QFocusEvent(QEvent.Type.FocusIn,
                                   Qt.FocusReason.TabFocusReason))
            self.assertTrue(sel.focus_ring_visible(),
                            "Tab 聚焦未选中段时才显示圆角键盘焦点环")
            QCoreApplication.sendEvent(
                small, QFocusEvent(QEvent.Type.FocusOut,
                                   Qt.FocusReason.TabFocusReason))

            QCoreApplication.sendEvent(
                large, QFocusEvent(QEvent.Type.FocusIn,
                                   Qt.FocusReason.TabFocusReason))
            self.assertFalse(sel.focus_ring_visible(),
                             "选中段已有滑块描边，不再叠第二层焦点环")
            QCoreApplication.sendEvent(
                large, QFocusEvent(QEvent.Type.FocusOut,
                                   Qt.FocusReason.TabFocusReason))
            self.assertFalse(sel.focus_ring_visible())
        finally:
            w.close()

    def test_theme_tokens_repaint_container_and_thumb(self):
        from PySide6.QtGui import QColor
        from ui.resources import theme, theme_manager
        from ui.resources.theme import px

        w = self._window()
        try:
            sel = w.card_size_selector
            pad, seg = px(3), px(38)
            ratio = sel.devicePixelRatioF()

            def sample(pixmap, lx: int, ly: int):
                img = pixmap.toImage()
                return img.pixelColor(int(round(lx * ratio)),
                                      int(round(ly * ratio)))

            theme_manager.set_mode("light", persist=False)
            _wait(self.app, 120)
            light = sel.grab()
            mid_y = sel.height() // 2
            self.assertEqual(sample(light, pad + 4, mid_y),
                             QColor(theme.LIGHT_COLORS["primary_bg"]),
                             "浅蓝滑块应使用 primary_bg")
            self.assertEqual(sample(light, 2, mid_y),
                             QColor(theme.LIGHT_COLORS["surface_alt"]),
                             "单容器底色应使用 surface_alt")
            # 未选中分段位置也属于同一个容器，不应再有独立白底 chip
            self.assertEqual(sample(light, pad + 2 * seg + 4, pad + 4),
                             QColor(theme.LIGHT_COLORS["surface_alt"]))

            theme_manager.set_mode("dark", persist=False)
            _wait(self.app, 120)
            dark = sel.grab()
            self.assertEqual(sample(dark, pad + 4, mid_y),
                             QColor(theme.DARK_COLORS["primary_bg"]),
                             "暗色主题下滑块应跟随主题 token")
            self.assertEqual(sample(dark, 2, mid_y),
                             QColor(theme.DARK_COLORS["surface_alt"]),
                             "暗色主题下容器应跟随主题 token")
        finally:
            theme_manager.set_mode("light", persist=False)
            w.close()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt UI 用例")
class LogCollapseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def _window(self):
        from ui.app import MainWindow

        w = MainWindow(demo=True)
        self.addCleanup(w.deleteLater)
        w.resize(1280, 800)
        w.show()
        _wait(self.app, 200)
        return w

    def test_collapse_button_hides_controls_and_locks_panel(self):
        from ui.resources.theme import px

        w = self._window()
        try:
            logs = w.main_logs
            self.assertIsNotNone(logs.collapse_btn)
            self.assertFalse(logs.is_collapsed())
            self.assertEqual(logs.collapse_btn.toolTip(), "折叠日志")
            self.assertEqual(logs.collapse_icon_name(), "ExpandMoreOutlined",
                             "展开时应显示向下箭头（点击向下折叠）")
            for i in range(30):
                logs.append("INFO", f"主日志 {i}", time.time())
            _wait(self.app, 80)
            self.assertGreater(w.log_panel.height(), px(80))
            collapsed_h = w._collapsed_log_height()
            logs.collapse_btn.click()
            _wait(self.app, 350)
            self.assertTrue(logs.is_collapsed())
            self.assertEqual(logs.collapse_btn.toolTip(), "展开日志")
            self.assertEqual(logs.collapse_icon_name(), "ExpandLessOutlined",
                             "折叠时应显示向上箭头（点击向上展开）")
            self.assertLessEqual(w.log_panel.height(), collapsed_h + 2,
                                 "折叠后日志面板应收成细条")
            self.assertEqual(w.log_panel.minimumHeight(), w.log_panel.maximumHeight())
            self.assertFalse(w.split.handle(1).isEnabled(),
                             "折叠态应禁用手柄，防止拖开")
            self.assertFalse(logs.follow_btn.isVisible())
            self.assertFalse(logs.clear_btn.isVisible())
            self.assertTrue(logs.title_label.isVisible())
            # 折叠期间日志仍进入模型，不丢数据
            before = logs.model.rowCount()
            logs.append("WARNING", "折叠期间的新日志", time.time())
            self.assertEqual(logs.model.rowCount(), before + 1)
            logs.collapse_btn.click()
            _wait(self.app, 400)
            self.assertFalse(logs.is_collapsed())
            self.assertEqual(logs.collapse_btn.toolTip(), "折叠日志")
            self.assertEqual(logs.collapse_icon_name(), "ExpandMoreOutlined",
                             "重新展开后应恢复向下箭头")
            self.assertTrue(w.split.handle(1).isEnabled())
            self.assertGreaterEqual(w.log_panel.height(), px(150) - 2)
            self.assertTrue(logs.follow_btn.isVisible())
            self.assertTrue(logs.clear_btn.isVisible())
            self.assertEqual(logs.model.rowCount(), before + 1)
        finally:
            w.close()

    def test_collapse_persists_and_restores_without_animation(self):
        from ui.app import MainWindow

        w = self._window()
        try:
            fake = _FakeHttp()
            w._http = fake
            w._collapsed_log_height()
            w._apply_log_state(True, animate=False, persist=True)
            _wait(self.app, 100)
            self.assertTrue(w.main_logs.is_collapsed())
            keys = [(p.get("key"), p.get("value")) for _, p in fake.puts]
            self.assertIn(("日志折叠", "True"), keys)
            self.assertTrue(any(k == "日志高度" for k, _ in keys))
            self.assertGreaterEqual(w._log_expanded_height, 100)

            # 新窗口按隐藏设置恢复（卡片 small + 日志折叠 + 保存的展开高度）
            w2 = MainWindow(demo=True)
            self.addCleanup(w2.deleteLater)
            w2.resize(1280, 800)
            w2.show()
            _wait(self.app, 200)
            w2._apply_hidden_ui_settings({"助手设置": {
                "卡片大小": "small", "日志折叠": "True", "日志高度": "420"}})
            _wait(self.app, 120)
            self.assertEqual(w2.home.size_mode(), "small")
            self.assertTrue(w2.main_logs.is_collapsed())
            self.assertLessEqual(w2.log_panel.height(), w2._collapsed_log_height() + 2)
            # 第二次 settings 响应不得覆盖本地状态
            w2._apply_hidden_ui_settings({"助手设置": {
                "卡片大小": "large", "日志折叠": "False", "日志高度": "270"}})
            self.assertEqual(w2.home.size_mode(), "small")
            self.assertTrue(w2.main_logs.is_collapsed())
            # 展开恢复保存的高度（420，受窗口总高约束）
            w2.main_logs.set_collapsed(False, notify=False)
            w2._apply_log_state(False, animate=False, persist=False)
            _wait(self.app, 100)
            self.assertFalse(w2.main_logs.is_collapsed())
            self.assertGreaterEqual(w2.log_panel.height(), 300)
            w2.close()
        finally:
            w.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
