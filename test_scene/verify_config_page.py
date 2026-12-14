# -*- coding: utf-8 -*-
"""配置设置页（`ui/views/config_page.py`）与键位弹窗的回归。

配置页是**手写字段**（不再批量解析 config），所以这里钉的是：
1. 只显示该显示的字段（用户名/版本/配置类型/调试模式/保存截图都不出现）；
2. 实例索引跟着截图模式联动（LD 只显示雷电、MuMu 只显示 MuMu、其它都不显示）；
3. 校验（串口格式、二级密码六位）；
4. 键位弹窗的坐标换算（1600×900 参考系 ↔ 画面像素，来回一致）；
5. 键位弹窗在拿不到设备/截图时**不允许保存**（提示去启动模拟器+进训练场）。
"""
import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

try:
    from PySide6.QtWidgets import QApplication  # noqa: F401
    _HAS_QT = True
except ImportError:      # pragma: no cover
    _HAS_QT = False

_PAYLOAD = {
    "id": "Config_1",
    "username": "玄不救非",
    "config_type": "持久",
    "tasks": {},
    "setting_dics": {
        "用户名": "玄不救非",
        "配置文件版本": "V3",
        "配置类型": "持久",
        "串口": "emulator-5560",
        "控制模式": 0,
        "截图模式": 4,
        "雷电实例索引": 3,
        "MuMu实例索引": 1,
        "扫描间隔": 1000,
        "结束后执行": "close_emulator",
        "二级密码": "111111",
        "键位": [[100, 200], [300, 400]],
        "调试模式": 1,
        "保存截图": 0,
    },
}


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过配置页回归")
class ConfigPageTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _make(self, payload=None):
        from ui.views.config_page import ConfigSettingsPage
        return ConfigSettingsPage("Config_1", payload or _PAYLOAD, None)

    def test_only_hand_picked_fields(self):
        page = self._make()
        try:
            self.assertEqual(page.username, "玄不救非")
            self.assertEqual(page.serial.currentText(), "emulator-5560")
            self.assertEqual(page.scan_interval.value(), 1000)
            self.assertEqual(page.finish_action.currentData(), "close_emulator")
            self.assertEqual(page.password.text(), "111111")
            self.assertIn("2 个键位", page.keymap_label.text())
            # 这些字段不该出现在页面上
            self.assertIsNone(getattr(page, "debug_switch", None))
            self.assertIsNone(getattr(page, "shot_switch", None))
            labels = []
            from PySide6.QtWidgets import QLabel
            labels = [w.text() for w in page.findChildren(QLabel)]
            for forbidden in ("配置文件版本", "配置类型"):
                self.assertNotIn(forbidden, labels, f"不该展示 {forbidden}")
            self.assertNotIn("用户名", labels, "用户名不该作为可编辑字段展示")
        finally:
            page.deleteLater()

    def test_instance_index_follows_screen_mode(self):
        page = self._make()
        try:
            # 初始 = LD(4) → 只显示雷电实例索引
            self.assertTrue(page.ld_index.isVisibleTo(page))
            self.assertFalse(page.mumu_index.isVisibleTo(page))
            page.screen_mode.setCurrentIndex(page.screen_mode.findData(3))    # MuMu
            self.assertFalse(page.ld_index.isVisibleTo(page))
            self.assertTrue(page.mumu_index.isVisibleTo(page))
            page.screen_mode.setCurrentIndex(page.screen_mode.findData(0))    # DroidCastRaw
            self.assertFalse(page.ld_index.isVisibleTo(page))
            self.assertFalse(page.mumu_index.isVisibleTo(page))
        finally:
            page.deleteLater()

    def test_changes_only_what_user_touched(self):
        page = self._make()
        try:
            self.assertEqual(page.changes(), [])
            page.scan_interval.setValue(1500)
            changes = dict(page.changes())
            self.assertEqual(changes, {"扫描间隔": 1500})
        finally:
            page.deleteLater()

    def test_finish_action_is_saved(self):
        page = self._make()
        try:
            page.finish_action.setCurrentIndex(
                page.finish_action.findData("close_scheduler"))
            self.assertEqual(dict(page.changes()), {"结束后执行": "close_scheduler"})
        finally:
            page.deleteLater()

    def test_validation(self):
        page = self._make()
        try:
            self.assertIn("串口格式", page.validate([("串口", "emulator-abc")]))
            self.assertEqual(page.validate([("串口", "emulator-5560")]), "")
            self.assertEqual(page.validate([("串口", "127.0.0.1:16384")]), "")
            self.assertIn("六位", page.validate([("二级密码", "123")]))
            self.assertEqual(page.validate([("二级密码", "")]), "")
            self.assertEqual(page.validate([("二级密码", "123456")]), "")
        finally:
            page.deleteLater()

    def test_task_order_only_for_temporary_preset(self):
        payload = dict(_PAYLOAD)
        payload["config_type"] = "临时"
        payload["tasks"] = {
            "任务A": {"是否启用": True, "基础优先级": 5},
            "任务B": {"是否启用": True, "基础优先级": 1},
            "任务D": {"是否启用": False, "基础优先级": 0},
        }
        payload["setting_dics"] = dict(_PAYLOAD["setting_dics"],
                                       **{"任务执行顺序": []})
        page = self._make(payload)
        try:
            names = [page.order_list.item(i).text()
                     for i in range(page.order_list.count())]
            self.assertEqual(names, ["任务B", "任务A"],
                             "默认按基础优先级，未启用任务不显示")
            # 持久配置不显示预设顺序
            persistent = self._make()
            try:
                self.assertFalse(hasattr(persistent, "order_list"))
                self.assertNotIn("__task_order__",
                                 [k for k, _ in persistent.changes()])
            finally:
                persistent.deleteLater()
        finally:
            page.deleteLater()

    def test_task_order_save_uses_task_order_api(self):
        payload = dict(_PAYLOAD)
        payload["config_type"] = "临时"
        payload["tasks"] = {
            "任务A": {"是否启用": True, "基础优先级": 5},
            "任务B": {"是否启用": True, "基础优先级": 1},
        }
        payload["setting_dics"] = dict(_PAYLOAD["setting_dics"],
                                       **{"任务执行顺序": []})

        class _Http:
            def __init__(self):
                self.calls = []

            def put(self, path, data, **_kwargs):
                self.calls.append((path, data))

        http = _Http()
        from ui.views.config_page import ConfigSettingsPage
        page = ConfigSettingsPage("Config_1", payload, None)
        page._http = http
        try:
            # 默认 B,A → 用户拖成 A,B
            item = page.order_list.takeItem(1)
            page.order_list.insertItem(0, item)
            changes = dict(page.changes())
            self.assertEqual(changes["__task_order__"], ["任务A", "任务B"])
            page._on_save()
            self.assertTrue(any(path.endswith("/task-order")
                                and data.get("tasks") == ["任务A", "任务B"]
                                for path, data in http.calls))
        finally:
            page.deleteLater()

    def test_explicit_type_uses_index_and_disables_manual_serial(self):
        payload = dict(_PAYLOAD)
        payload["setting_dics"] = dict(_PAYLOAD["setting_dics"],
                                       **{"模拟器类型": 1})
        page = self._make(payload)
        try:
            self.assertFalse(page.serial.isEnabled(),
                             "雷电类型应由实例索引自动解析串口")
            self.assertFalse(page.serial_pick.isVisibleTo(page))
            self.assertEqual(page.screen_mode.currentData(), 4)
            self.assertFalse(page.screen_mode.isEnabled())
            page.emulator_type.setCurrentIndex(page.emulator_type.findData(2))
            self.assertEqual(page.screen_mode.currentData(), 3)
            self.assertTrue(page.mumu_index.isVisibleTo(page))
            self.assertFalse(page.ld_index.isVisibleTo(page))
            self.assertIn("自动解析", page.serial_auto.text())
        finally:
            page.deleteLater()

    def test_other_type_requires_manual_serial(self):
        payload = dict(_PAYLOAD)
        payload["setting_dics"] = dict(_PAYLOAD["setting_dics"],
                                       **{"模拟器类型": 3})
        page = self._make(payload)
        try:
            self.assertTrue(page.serial.isEnabled())
            self.assertTrue(page.serial_pick.isVisibleTo(page))
            self.assertFalse(page.ld_index.isVisibleTo(page))
            self.assertFalse(page.mumu_index.isVisibleTo(page))
            class _Http:
                def put(self, *_a, **_k):
                    return None

                def get(self, *_a, **_k):
                    return None

            page._http = _Http()
            page.serial.setCurrentText("")
            page._on_save()
            self.assertIn("必须填写串口", page.hint.text())
        finally:
            page.deleteLater()

    def test_auto_type_does_not_submit_stale_serial(self):
        page = self._make()
        try:
            # type=0 + 截图模式=4 → 自动 LD，串口不应被提交
            page.serial.setCurrentText("emulator-5599")
            changes = dict(page.changes())
            self.assertNotIn("串口", changes)
        finally:
            page.deleteLater()

    def test_switch_mode_hides_irrelevant_index_in_changes(self):
        """切到 LD 时，MuMu 索引的改动不该被提交。"""
        page = self._make()
        try:
            page.mumu_index.setValue(5)
            page.screen_mode.setCurrentIndex(page.screen_mode.findData(3))   # MuMu
            changes = dict(page.changes())
            self.assertEqual(changes.get("MuMu实例索引"), 5)
            self.assertEqual(changes.get("截图模式"), 3)
            self.assertNotIn("雷电实例索引", changes)
        finally:
            page.deleteLater()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过配置页回归")
class KeymapDialogTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_refuses_without_backend(self):
        """没有 http（等价于拿不到设备/截图）时不允许保存，并提示去启动模拟器+训练场。"""
        from ui.dialogs.keymap import KeymapDialog

        dialog = KeymapDialog("Config_1", [], None)
        try:
            self.assertFalse(dialog.save_btn.isEnabled())
            self.assertIn("无法打开键位配置", dialog.hint.text())
        finally:
            dialog.deleteLater()

    def test_coordinate_roundtrip(self):
        """1600×900 参考系 ↔ 画布像素 来回换算要一致。"""
        from PySide6.QtGui import QPixmap

        from ui.dialogs.keymap import REF_H, REF_W, _Board

        pixmap = QPixmap(REF_W, REF_H)      # 1:1，换算应当无损
        board = _Board(pixmap)
        try:
            # 取画面内部点（贴边会被 clamp 到画布内，换算必然有偏差）
            keymap = [[200 + 90 * i, 150 + 60 * i] for i in range(10)]
            board.apply_keymap(keymap)
            result = board.keymap()
            for (src, dst) in zip(keymap, result):
                self.assertAlmostEqual(src[0], dst[0], delta=2)
                self.assertAlmostEqual(src[1], dst[1], delta=2)
            self.assertEqual(len(result), 10)
        finally:
            board.deleteLater()

    def test_keymap_scaled_for_smaller_canvas(self):
        """画面不是 1600×900 时，键位要按比例落到对应位置。"""
        from PySide6.QtGui import QPixmap

        from ui.dialogs.keymap import _Board

        pixmap = QPixmap(800, 450)          # 一半尺寸
        board = _Board(pixmap)
        try:
            board.apply_keymap([[800, 450]])     # 参考系中心
            first = board.keys[0]
            self.assertAlmostEqual(first.x() + first.width() / 2, 400, delta=3)
            self.assertAlmostEqual(first.y() + first.height() / 2, 225, delta=3)
            # 兜底：不足 10 个时其余放中心
            self.assertEqual(len(board.keys), 10)
        finally:
            board.deleteLater()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过配置页回归")
class TaskParamsPageTest(unittest.TestCase):
    """任务参数页（原 TaskParamsDialog，已改成和配置页同一套版式）。"""

    _SCHEMA = {
        "购买体力次数": {"描述": "设为0则不会购买体力", "类型": "INT",
                         "最小值": 0, "最大值": 100, "当前值": 0},
        "购买后消耗体力": {"描述": "买完自动消耗", "类型": "BOOL", "当前值": True},
        "每周几": {"描述": "每周第几天执行", "类型": "COMBOX",
                   "枚举列表": ["周一", "周二", "周三"], "当前值": 0},
    }

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _make(self, current=None, intro="需要配置二级密码"):
        from ui.views.task_page import TaskParamsPage
        return TaskParamsPage("Config_1", "购买体力", self._SCHEMA, current or {}, intro)

    def test_widgets_match_schema(self):
        from PySide6.QtWidgets import QComboBox, QLabel

        from ui.widgets.spin import NoWheelSpinBox
        from ui.widgets.switch import LineSwitch

        page = self._make({"购买体力次数": 3})
        try:
            widgets = {row.name: row.widget for row in page._rows}
            self.assertIsInstance(widgets["购买体力次数"], NoWheelSpinBox)
            self.assertIsInstance(widgets["购买后消耗体力"], LineSwitch, "BOOL 要用绿色拨杆")
            self.assertIsInstance(widgets["每周几"], QComboBox)
            self.assertEqual(widgets["购买体力次数"].value(), 3)
            self.assertTrue(widgets["购买后消耗体力"].isChecked())
            self.assertEqual(widgets["每周几"].count(), 3)
            texts = [w.text() for w in page.findChildren(QLabel)]
            self.assertTrue(any("需要配置二级密码" in t for t in texts), "要显示任务介绍")
        finally:
            page.deleteLater()

    def test_save_only_changed_and_submit_index(self):
        page = self._make({"购买体力次数": 3})
        captured = []
        page.saved.connect(lambda cid, name, items: captured.append((cid, name, items)))
        try:
            for row in page._rows:
                if row.name == "每周几":
                    row.widget.setCurrentIndex(2)
            page._on_save()
            self.assertEqual(len(captured), 1)
            cid, task, items = captured[0]
            self.assertEqual((cid, task), ("Config_1", "购买体力"))
            self.assertEqual(dict(items), {"每周几": 2}, "COMBOX 提交下标")
        finally:
            page.deleteLater()

    def test_back_autosaves_changes(self):
        """用户 2026-12-08：改完直接点返回不能丢改动（此前只有点保存才提交）。"""
        page = self._make({"购买体力次数": 3})
        captured = []
        page.saved.connect(lambda cid, name, items: captured.append((cid, name, items)))
        try:
            for row in page._rows:
                if row.name == "购买体力次数":
                    row.widget.setValue(10)
            page._on_back()
            self.assertEqual(len(captured), 1, "返回前应自动保存")
            self.assertEqual(dict(captured[0][2]), {"购买体力次数": 10})
        finally:
            page.deleteLater()

    def test_save_without_change(self):
        page = self._make()
        captured = []
        page.saved.connect(lambda *a: captured.append(a))
        try:
            page._on_save()
            self.assertEqual(captured, [])
            self.assertIn("没有改动", page.hint.text())
        finally:
            page.deleteLater()

    def test_empty_schema(self):
        from PySide6.QtWidgets import QLabel

        from ui.views.task_page import TaskParamsPage

        page = TaskParamsPage("Config_1", "空任务", {}, {}, "")
        try:
            self.assertEqual(page._rows, [])
            self.assertFalse(page.save_btn.isEnabled())
            texts = [w.text() for w in page.findChildren(QLabel)]
            self.assertTrue(any("没有可配置的参数" in t for t in texts))
        finally:
            page.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
