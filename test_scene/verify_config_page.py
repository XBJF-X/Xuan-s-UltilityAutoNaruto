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
from unittest import mock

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
            self.assertEqual(page.serial.currentText(), "",
                             "LD/MuMu 配置里的旧串口不再显示为手动输入值")
            self.assertFalse(page.serial_row.isVisibleTo(page))
            self.assertFalse(hasattr(page, "scan_interval"),
                             "旧「扫描间隔」配置项应已从配置页移除")
            self.assertFalse(hasattr(page, "serial_hint"),
                             "连接区不再显示串口长说明小字")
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
            page.ld_index.setValue(5)
            changes = dict(page.changes())
            self.assertEqual(changes, {"雷电实例索引": 5})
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

    def test_config_settings_has_no_preset_order_panel(self):
        """预设顺序面板已移除：配置设置页账号/预设完全一致（队列在详情页做）。"""
        from PySide6.QtWidgets import QLabel

        from ui.views.config_page import ConfigSettingsPage

        for config_type, label in (("持久", "账号"), ("临时", "预设")):
            payload = dict(_PAYLOAD)
            payload["config_type"] = config_type
            payload["setting_dics"] = dict(_PAYLOAD["setting_dics"],
                                           **{"配置类型": config_type})
            page = ConfigSettingsPage("Config_1", payload, None)
            try:
                self.assertFalse(hasattr(page, "order_list"),
                                 f"{label}配置不应再有预设顺序列表")
                self.assertFalse(hasattr(page, "_current_task_order"))
                self.assertFalse(hasattr(page, "_build_task_order"))
                texts = " ".join(w.text() for w in page.findChildren(QLabel))
                self.assertNotIn("预设执行顺序", texts)
                self.assertNotIn("__task_order__",
                                 [k for k, _ in page.changes()])
            finally:
                page.deleteLater()

    def test_task_order_api_removed_from_config_router(self):
        import backend.main as main_module
        paths = {getattr(r, "path", "") for mod in main_module._API_MODULES.values()
                 if mod is not None
                 for r in (getattr(getattr(mod, "router", None), "routes", []) or [])}
        self.assertFalse(any("task-order" in p for p in paths),
                         "旧 /task-order 接口已直接移除，只保留 /preset-queue")
        self.assertTrue(any(p.endswith("/preset-queue") for p in paths),
                        "任务预设队列专用接口应存在（/api/configs/{config_id}/preset-queue）")

    def test_ld_serial_hidden_and_only_index_drives_target(self):
        payload = dict(_PAYLOAD)
        payload["setting_dics"] = dict(_PAYLOAD["setting_dics"],
                                       **{"模拟器类型": 1})
        page = self._make(payload)
        try:
            self.assertFalse(page.serial.isEnabled())
            self.assertFalse(page.serial_row.isVisibleTo(page),
                             "雷电不需要/不支持手填串口")
            self.assertFalse(page.serial_pick.isVisibleTo(page))
            self.assertEqual(page.serial.currentText(), "")
            self.assertEqual(page.ld_index.maximum(), 9999,
                             "雷电实例索引输入上限应为 9999")
            self.assertEqual(page.ld_index.value(), 3)
            self.assertEqual(page.ld_serial_auto.text(),
                             "启动后按实例监听端口自动确认实际串口")
            self.assertTrue(page.ld_serial_auto.isVisibleTo(page),
                             "串口状态应显示在实例索引右侧")
            self.assertFalse(page.mumu_serial_auto.isVisibleTo(page))
            self.assertIs(page.ld_serial_auto.parent(), page.ld_index_row)
            self.assertEqual(page.mode_hint.text(),
                             "只需填写实例索引；实际串口由目标实例进程的监听端口自动确认")
            page.ld_index.setValue(9999)
            changes = dict(page.changes())
            self.assertEqual(changes.get("雷电实例索引"), 9999)
            self.assertNotIn("串口", changes)
            self.assertEqual(page.ld_serial_auto.text(),
                             "启动后按实例监听端口自动确认实际串口")
            self.assertEqual(page.screen_mode.currentData(), 4)
            self.assertFalse(page.screen_mode.isEnabled(),
                             "显式雷电类型仍锁定 LD 截图")
        finally:
            page.deleteLater()

    def test_ld_legacy_manual_serial_never_submitted_or_used_in_status(self):
        payload = dict(_PAYLOAD)
        payload["setting_dics"] = dict(_PAYLOAD["setting_dics"],
                                       **{"模拟器类型": 1})
        page = self._make(payload)
        try:
            self.assertFalse(page._serial_editable())
            page.serial.setCurrentText("127.0.0.1:16384")
            changes = dict(page.changes())
            self.assertNotIn("串口", changes)
            self.assertNotIn("127.0.0.1:16384", page.ld_serial_auto.text())
        finally:
            page.deleteLater()

    def test_serial_placeholder_not_truncated(self):
        """串口可编辑下拉框必须容纳完整占位提示（空选项时也不能被压短）。"""
        payload = dict(_PAYLOAD)
        payload["setting_dics"] = dict(
            _PAYLOAD["setting_dics"],
            **{"模拟器类型": 1, "截图模式": 4, "串口": ""})
        page = self._make(payload)
        try:
            page.resize(1000, 900)
            page.show()
            self.app.processEvents()
            line = page.serial.lineEdit()
            placeholder = "必填：emulator-5560 或 127.0.0.1:5557"
            self.assertEqual(line.placeholderText(), placeholder)
            adv = line.fontMetrics().horizontalAdvance(placeholder)
            self.assertGreaterEqual(
                line.width(), adv + 4,
                f"占位提示被截断：输入区 {line.width()}px < 文本 {adv}px")
            self.assertGreaterEqual(
                page.serial.width() - line.width(), 30,
                "串口框还应保留下拉箭头/边框区域")

            # 切到“其他（手动串口）”后才显示可编辑串口，placeholder 应完整显示
            page.emulator_type.setCurrentIndex(page.emulator_type.findData(3))
            self.app.processEvents()
            other = line.placeholderText()
            self.assertIn("必填", other)
            adv_other = line.fontMetrics().horizontalAdvance(other)
            self.assertGreaterEqual(
                line.width(), adv_other + 4,
                f"切换模式后长占位提示被截断：{line.width()}px < {adv_other}px")
        finally:
            page.hide()
            page.deleteLater()

    def test_ld_serial_has_no_save_operation(self):
        payload = dict(_PAYLOAD)
        payload["setting_dics"] = dict(_PAYLOAD["setting_dics"],
                                       **{"模拟器类型": 1, "串口": ""})
        page = self._make(payload)
        puts = []

        class _Http:
            def put(self, path, data=None, **_k):
                puts.append((path, data))
                return {"ok": True}

            def get(self, *_a, **_k):
                return None

        try:
            page._http = _Http()
            page._on_save()
            keys = [(d or {}).get("key") for _, d in puts]
            self.assertNotIn("串口", keys)
        finally:
            page.deleteLater()

    def test_ld_disabled_serial_does_not_block_save(self):
        payload = dict(_PAYLOAD)
        payload["setting_dics"] = dict(_PAYLOAD["setting_dics"],
                                       **{"模拟器类型": 1})
        page = self._make(payload)
        puts = []

        class _Http:
            def put(self, path, data=None, **_k):
                puts.append((path, data))
                return {"ok": True}

            def get(self, *_a, **_k):
                return None

        try:
            page._http = _Http()
            page.serial.setCurrentText("emulator-abc")
            page._on_save()
            keys = [(d or {}).get("key") for _, d in puts]
            self.assertNotIn("串口", keys, "LD 旧串口值不参与校验/提交")
        finally:
            page.deleteLater()

    def test_mumu_serial_hidden_and_old_value_ignored(self):
        payload = dict(_PAYLOAD)
        payload["setting_dics"] = dict(_PAYLOAD["setting_dics"],
                                       **{"模拟器类型": 2, "截图模式": 3,
                                          "串口": "emulator-5556"})
        page = self._make(payload)
        try:
            self.assertFalse(page.serial.isEnabled())
            self.assertFalse(page.serial_row.isVisibleTo(page))
            self.assertFalse(page.serial_pick.isVisibleTo(page))
            self.assertEqual(page.serial.currentText(), "")
            self.assertEqual(page.mumu_serial_auto.text(),
                             "启动后按实例监听端口自动确认实际串口")
            self.assertTrue(page.mumu_serial_auto.isVisibleTo(page))
            self.assertIs(page.mumu_serial_auto.parent(), page.mumu_index_row)
            self.assertEqual(page.mode_hint.text(),
                             "只需填写实例索引；实际串口由目标实例进程的监听端口自动确认")
            page.mumu_index.setValue(4)
            changes = dict(page.changes())
            self.assertEqual(changes.get("MuMu实例索引"), 4)
            self.assertNotIn("串口", changes)
        finally:
            page.deleteLater()

        payload = dict(_PAYLOAD)
        payload["setting_dics"] = dict(_PAYLOAD["setting_dics"],
                                       **{"模拟器类型": 1,
                                          "串口": "emulator-5560"})
        page = self._make(payload)
        try:
            page.emulator_type.setCurrentIndex(
                page.emulator_type.findData(2))   # 雷电 → MuMu
            changes = dict(page.changes())
            self.assertNotIn("串口", changes)
            self.assertFalse(page.serial.isEnabled())
            self.assertFalse(page.serial_row.isVisibleTo(page))
            self.assertEqual(page.serial_auto.text(),
                             "启动后按实例监听端口自动确认实际串口")
            self.assertEqual(page.screen_mode.currentData(), 3)
        finally:
            page.deleteLater()

    def test_mumu_target_payload_only_shows_actual_listener_source(self):
        """目标快照展示实际监听串口/在线别名；旧手动串口不影响状态。"""
        payload = dict(_PAYLOAD)
        payload["setting_dics"] = dict(_PAYLOAD["setting_dics"],
                                       **{"模拟器类型": 2, "截图模式": 3,
                                          "串口": "emulator-5599"})
        page = self._make(payload)
        try:
            page._http = None
            page._on_json("/api/device/Config_1/emulator-target", {
                "family": "mumu", "instance_index": 3,
                "actual_serial": "emulator-5561",
                "online_serial": "127.0.0.1:5562", "adb_online": True,
                "configured_serial": "emulator-5599", "manual": False,
                "serial_source": "process", "running": True,
                "running_source": "process", "verified": True, "conflict": "",
                "note": "配置串口 emulator-5599 已忽略", "observed_at": 1.0,
                "snapshot_id": "1-1000",
            })
            self.assertEqual(page.serial_auto.text(),
                             "实际串口 emulator-5561（ADB 在线别名 127.0.0.1:5562）")
            self.assertIn("已忽略", page.serial_auto.toolTip())
        finally:
            page.deleteLater()

    def test_index_status_compact_states_and_conflict_tooltip(self):
        """右侧状态：自动/实际串口来源/冲突 tooltip，不把长冲突文铺在表单里。"""
        payload = dict(_PAYLOAD)
        payload["setting_dics"] = dict(_PAYLOAD["setting_dics"],
                                       **{"模拟器类型": 1, "截图模式": 4,
                                          "雷电实例索引": 1, "串口": ""})
        page = self._make(payload)
        try:
            page._http = None
            base = {
                "family": "ld", "instance_index": 1,
                "configured_serial": "", "manual": False,
                "note": "", "observed_at": 1.0, "snapshot_id": "1-1000",
            }
            for data, expected in (
                (dict(base, actual_serial="emulator-5556", running=True,
                      verified=True, serial_source="process", adb_online=False,
                      online_serial="", running_source="process", conflict=""),
                 "实际串口 emulator-5556（实例运行，ADB 未在线）"),
                (dict(base, actual_serial="emulator-5556", running=True,
                      verified=True, serial_source="process", adb_online=True,
                      online_serial="emulator-5556", running_source="process",
                      conflict=""),
                 "实际串口 emulator-5556（ADB 在线）"),
                (dict(base, actual_serial="emulator-5560", running=True,
                      verified=True, serial_source="process", adb_online=True,
                      online_serial="127.0.0.1:5561", running_source="process",
                      conflict=""),
                 "实际串口 emulator-5560（ADB 在线别名 127.0.0.1:5561）"),
                (dict(base, actual_serial="", running=False,
                      verified=False, serial_source="",
                      running_source="", conflict="",
                      note="尚未发现雷电实例 1 的进程 ADB 监听端口"),
                 "实例未运行或监听端口未确认"),
            ):
                page._on_json("/api/device/Config_1/emulator-target", data)
                self.assertEqual(page.ld_serial_auto.text(), expected)
            full = ("实际监听端口 5561（emulator-5560）同时被雷电实例 1 与"
                    "MuMu实例 1（pid=100）监听，无法确定归属")
            page._on_json("/api/device/Config_1/emulator-target",
                          dict(base, actual_serial="emulator-5554",
                               running=True, verified=False,
                               serial_source="process", running_source="process",
                               conflict=full))
            self.assertEqual(page.ld_serial_auto.text(), "⚠ 实例目标冲突")
            self.assertEqual(page.ld_serial_auto.toolTip(), full)
            # 下次解析无冲突时必须清掉旧 tooltip
            page._on_json("/api/device/Config_1/emulator-target",
                          dict(base, actual_serial="emulator-5556",
                               running=True, verified=True, adb_online=False,
                               serial_source="process", running_source="process",
                               conflict=""))
            self.assertEqual(page.ld_serial_auto.toolTip(), "")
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
            self.assertEqual(page.serial_label.text(), "串口")
            self.assertEqual(page.serial.lineEdit().placeholderText(),
                             "必填：emulator-5560 或 127.0.0.1:5557")
            self.assertFalse(page.ld_serial_auto.isVisibleTo(page))
            self.assertFalse(page.mumu_serial_auto.isVisibleTo(page))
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

    def test_other_type_disallows_ld_mumu_screen_modes(self):
        """其他（手动串口）无实例索引：不允许选 LD/MuMu 截图模式。"""
        payload = dict(_PAYLOAD)
        payload["setting_dics"] = dict(_PAYLOAD["setting_dics"],
                                       **{"模拟器类型": 3, "截图模式": 4})
        page = self._make(payload)
        try:
            values = [page.screen_mode.itemData(i)
                      for i in range(page.screen_mode.count())]
            self.assertEqual(values, [0, 2])
            self.assertEqual(page.screen_mode.currentData(), 0,
                             "其他模式加载旧 LD 截图配置应回退 DroidCastRaw")
            self.assertEqual(page.screen_mode.findData(3), -1)
            self.assertEqual(page.screen_mode.findData(4), -1)
            # 切回自动类型后 LD/MuMu 选项恢复，改选 MuMu 使索引重新出现
            page.emulator_type.setCurrentIndex(page.emulator_type.findData(0))
            self.assertEqual(
                [page.screen_mode.itemData(i)
                 for i in range(page.screen_mode.count())], [0, 2, 3, 4])
            page.screen_mode.setCurrentIndex(page.screen_mode.findData(3))
            self.assertTrue(page.mumu_index.isVisibleTo(page))
            # 再切回其他类型：不允许保留 MuMu，自动回退并移除选项
            page.emulator_type.setCurrentIndex(page.emulator_type.findData(3))
            self.assertEqual(
                [page.screen_mode.itemData(i)
                 for i in range(page.screen_mode.count())], [0, 2])
            self.assertEqual(page.screen_mode.currentData(), 0)
            self.assertFalse(page.mumu_index.isVisibleTo(page))
        finally:
            page.deleteLater()

    def test_window_capture_removed_from_screen_mode_choices(self):
        page = self._make()
        try:
            labels = [page.screen_mode.itemText(i)
                      for i in range(page.screen_mode.count())]
            self.assertEqual(labels, ["DroidCastRaw", "U2", "MuMu", "LD"])
            self.assertNotIn("WindowCapture", labels)
            self.assertEqual(page.screen_mode.findData(1), -1)
        finally:
            page.deleteLater()

    def test_auto_ld_type_ignores_legacy_manual_serial(self):
        page = self._make()
        try:
            # type=0 + 截图模式=4 → 兼容旧自动 LD，仍只按监听端口解析
            self.assertFalse(page.serial.isEnabled())
            self.assertFalse(page.serial_row.isVisibleTo(page))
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

    def _ready_dialog(self):
        """构造已完成截图、可保存的对话框 + 可控 fake HTTP（不连真实后端）。"""
        from PySide6.QtCore import QObject, Signal
        from PySide6.QtGui import QPixmap

        from ui.dialogs.keymap import REF_H, REF_W, KeymapDialog, _Board

        class _FakeHttp(QObject):
            json_ready = Signal(str, object)
            failed = Signal(str, str)

            def __init__(self):
                super().__init__()
                self.puts = []
                self.gets = []
                self.posts = []

            def put(self, path, payload=None, **kwargs):
                self.puts.append((path, payload))

            def get(self, path, **kwargs):
                self.gets.append((path, kwargs))

            def post(self, path, payload=None, **kwargs):
                self.posts.append((path, payload))

        http = _FakeHttp()
        keymap = [[200 + 90 * i, 150 + 60 * i] for i in range(10)]
        dialog = KeymapDialog("Config_1", keymap, http)
        board = _Board(QPixmap(REF_W, REF_H))
        board.apply_keymap(keymap)
        dialog._board = board
        dialog.save_btn.setEnabled(True)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(board.deleteLater)
        return dialog, http

    def test_save_waits_for_result_and_uses_dedicated_endpoint(self):
        dialog, http = self._ready_dialog()
        saved = []
        dialog.saved.connect(saved.append)

        dialog._on_save()
        self.assertEqual(saved, [], "保存回执前不得 emit saved/关闭对话框")
        self.assertNotEqual(dialog.result(), 1)
        self.assertFalse(dialog.save_btn.isEnabled(), "保存中禁止重复提交")
        self.assertEqual(dialog.save_btn.text(), "保存中…")
        self.assertIn("正在保存键位", dialog.hint.text())
        self.assertEqual(len(http.puts), 1)
        path, payload = http.puts[0]
        self.assertEqual(path, "/api/configs/Config_1/keymap")
        self.assertNotIn("key", payload or {})
        self.assertEqual(len((payload or {}).get("keymap") or []), 10)

        saved_keymap = payload["keymap"]
        http.json_ready.emit(path, {
            "ok": True, "config_id": "Config_1",
            "keymap": saved_keymap, "count": 10})
        self.assertEqual(saved, [saved_keymap])
        self.assertEqual(dialog.result(), 1, "专用接口成功后才关闭")
        self.assertEqual(dialog.save_btn.text(), "保存键位")

    def test_save_failure_keeps_dialog_and_allows_retry(self):
        dialog, http = self._ready_dialog()
        saved = []
        dialog.saved.connect(saved.append)

        dialog._on_save()
        path = http.puts[0][0]
        http.failed.emit(path, "400 键位必须包含 10 个坐标（1~10 号键位）")
        self.assertEqual(saved, [])
        self.assertNotEqual(dialog.result(), 1, "失败不得关闭对话框")
        self.assertTrue(dialog.save_btn.isEnabled())
        self.assertEqual(dialog.save_btn.text(), "保存键位")
        self.assertIn("保存键位失败", dialog.hint.text())
        self.assertIn("10 个坐标", dialog.hint.text())
        self.assertIn("重试", dialog.hint.text())
        self.assertIsNotNone(dialog._board, "失败后拖拽结果必须保留")

        dialog._on_save()
        self.assertEqual(len(http.puts), 2, "失败后可再次提交")
        path2, payload2 = http.puts[1]
        self.assertEqual(path2, "/api/configs/Config_1/keymap")
        http.json_ready.emit(path2, {
            "ok": True, "keymap": payload2["keymap"], "count": 10})
        self.assertEqual(saved, [payload2["keymap"]])
        self.assertEqual(dialog.result(), 1)

    def test_save_ok_false_response_is_failure(self):
        dialog, http = self._ready_dialog()
        saved = []
        dialog.saved.connect(saved.append)
        dialog._on_save()
        path = http.puts[0][0]
        http.json_ready.emit(path, {"ok": False, "detail": "后端校验失败"})
        self.assertEqual(saved, [])
        self.assertNotEqual(dialog.result(), 1)
        self.assertTrue(dialog.save_btn.isEnabled())
        self.assertIn("后端校验失败", dialog.hint.text())

    def test_save_malformed_success_response_is_failure(self):
        dialog, http = self._ready_dialog()
        saved = []
        dialog.saved.connect(saved.append)
        dialog._on_save()
        path = http.puts[0][0]
        http.json_ready.emit(path, {"ok": True, "keymap": [[1, 2]], "count": 1})
        self.assertEqual(saved, [])
        self.assertNotEqual(dialog.result(), 1)
        self.assertTrue(dialog.save_btn.isEnabled())
        self.assertIn("有效", dialog.hint.text())

    def test_late_save_response_after_close_is_ignored(self):
        dialog, http = self._ready_dialog()
        saved = []
        dialog.saved.connect(saved.append)
        dialog._on_save()
        path = http.puts[0][0]
        dialog.reject()
        http.json_ready.emit(path, {
            "ok": True, "keymap": http.puts[0][1]["keymap"], "count": 10})
        self.assertEqual(saved, [], "关闭后的在途回执不得再 emit/accept")
        self.assertEqual(dialog.result(), 0)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过配置页回归")
class KeymapConfigPageSyncTest(unittest.TestCase):
    """键位保存成功后，配置页字段/标签/提示同步并触发配置刷新。"""

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_saved_signal_updates_page_and_emits_config_changed(self):
        from PySide6.QtCore import QObject, Signal

        class _FakeDialog(QObject):
            saved = Signal(list)
            finished = Signal(int)

            def __init__(self, *args, **kwargs):
                super().__init__()
                self.started = False

            def show(self):
                pass

            def start(self):
                self.started = True

        from ui.views.config_page import ConfigSettingsPage

        page = ConfigSettingsPage("Config_1", _PAYLOAD, None)
        self.addCleanup(page.deleteLater)
        captured = []
        page.saved.connect(captured.append)
        with mock.patch("ui.dialogs.keymap.KeymapDialog", _FakeDialog):
            page._show_keymap_dialog()
        dialog = page._keymap_dialog
        self.assertIsInstance(dialog, _FakeDialog)
        self.assertTrue(dialog.started)
        new_keymap = [[100 + i * 10, 200 + i * 10] for i in range(10)]
        dialog.saved.emit(new_keymap)
        self.assertEqual(page.fields["键位"], new_keymap)
        self.assertEqual(page._original["键位"], new_keymap)
        self.assertIn("10 个键位", page.keymap_label.text())
        self.assertIn("键位已保存", page.hint.text())
        self.assertIn("重新启动", page.hint.text())
        self.assertEqual(captured, ["Config_1"])
        dialog.finished.emit(0)
        self.assertIsNone(page._keymap_dialog)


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
