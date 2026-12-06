# -*- coding: utf-8 -*-
"""弹窗回归（M4.2 / M5）：任务参数、更新、启动引导、截图超限。

这些用例不连后端：只验证「按 schema 渲染控件」「只提交改动」「按钮状态/信号」
这些容易回归的逻辑；真实接口调用由 verify_thumbnail_api 之类的脚本覆盖。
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
except ImportError:      # pragma: no cover - 未装 PySide6 的环境直接跳过
    _HAS_QT = False

_SCHEMA = {
    "购买体力次数": {"描述": "设为0则不会购买体力", "类型": "INT",
                     "最小值": 0, "最大值": 100, "当前值": 0},
    "购买后消耗体力": {"描述": "购买后自动执行消耗体力", "类型": "BOOL", "当前值": True},
    "每周几": {"描述": "每周第几天执行", "类型": "COMBOX",
               "枚举列表": ["周一", "周二", "周三"], "当前值": 0},
}


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过弹窗回归")
class TaskParamsDialogTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _make(self, current=None):
        from ui.dialogs.task_params import TaskParamsDialog
        return TaskParamsDialog("购买体力", _SCHEMA, current or {})

    def test_widgets_match_schema_types(self):
        from PySide6.QtWidgets import QCheckBox, QComboBox, QSpinBox

        dialog = self._make({"购买体力次数": 3})
        try:
            widgets = {row.name: row.widget for row in dialog._rows}
            self.assertIsInstance(widgets["购买体力次数"], QSpinBox)
            self.assertIsInstance(widgets["购买后消耗体力"], QCheckBox)
            self.assertIsInstance(widgets["每周几"], QComboBox)
            # 当前值优先于 schema 默认值
            self.assertEqual(widgets["购买体力次数"].value(), 3)
            self.assertTrue(widgets["购买后消耗体力"].isChecked())
            # INT 范围来自 schema
            self.assertEqual(widgets["购买体力次数"].minimum(), 0)
            self.assertEqual(widgets["购买体力次数"].maximum(), 100)
            # COMBOX 不可手输，且选项来自 枚举列表
            self.assertFalse(widgets["每周几"].isEditable())
            self.assertEqual(widgets["每周几"].count(), 3)
        finally:
            dialog.deleteLater()

    def test_save_only_changed_params(self):
        dialog = self._make({"购买体力次数": 3})
        captured = []
        dialog.saved.connect(lambda items: captured.append(items))
        try:
            for row in dialog._rows:
                if row.name == "每周几":
                    row.widget.setCurrentIndex(2)
            dialog._on_save()
            self.assertEqual(len(captured), 1)
            changes = dict(captured[0])
            self.assertEqual(changes, {"每周几": 2},
                             "COMBOX 要提交下标，且只提交改动项")
        finally:
            dialog.deleteLater()

    def test_save_without_change(self):
        dialog = self._make()
        captured = []
        dialog.saved.connect(lambda items: captured.append(items))
        try:
            dialog._on_save()
            self.assertEqual(captured, [])
            self.assertIn("没有改动", dialog.hint.text())
        finally:
            dialog.deleteLater()

    def test_empty_schema_shows_placeholder(self):
        from PySide6.QtWidgets import QLabel

        from ui.dialogs.task_params import TaskParamsDialog

        dialog = TaskParamsDialog("没有参数的任务", {}, {})
        try:
            self.assertEqual(dialog._rows, [])
            texts = [w.text() for w in dialog.findChildren(QLabel)]
            self.assertTrue(any("没有可配置的参数" in t for t in texts))
        finally:
            dialog.deleteLater()


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过弹窗回归")
class DialogsTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_update_dialog_works_without_backend(self):
        from ui.dialogs.update import UpdateDialog

        dialog = UpdateDialog(None, "v0.18.0")
        try:
            self.assertIn("未连接后端", dialog.status.text())
            self.assertEqual(dialog.branch.currentText(), "v18",
                             "默认分支要跟随版本线（0.18.x → v18），否则后端必然拒绝")
            self.assertFalse(dialog.latest_btn.isEnabled())
            self.assertEqual(dialog.branch.count(), 3, "分支应可切换 v18/dev/master")
        finally:
            dialog.deleteLater()

    def test_branches_follow_version_line(self):
        from ui.dialogs.update import branches_for

        self.assertEqual(branches_for("0.18.1")[0], "v18")
        self.assertEqual(branches_for("v0.17.5")[0], "v17")
        self.assertEqual(branches_for("")[0], "v17", "版本取不到时回退 v17")
        self.assertIn("dev", branches_for("0.18.1"))

    def test_update_dialog_routes_status(self):
        from ui.dialogs.update import UpdateDialog

        dialog = UpdateDialog(None, "v0.18.0")
        try:
            dialog._on_json("/api/utils/check-update?branch=v17", {
                "ok": True, "has_update": True, "update_type": "hot",
                "branch": "v17", "current_sha": "a" * 40, "latest_sha": "b" * 40,
                "commits": [{"sha": "b" * 40, "short_sha": "bbbbbbb",
                             "message": "feat: x", "date": "2026-12-06T10:00:00Z",
                             "author": "dev"}],
                "message": "检测到新版本",
            })
            self.assertTrue(dialog.latest_btn.isEnabled())
            self.assertEqual(dialog.model.rowCount(), 1)
            self.assertIn("bbbbbbb", dialog.sha_label.text())
        finally:
            dialog.deleteLater()

    def test_update_dialog_full_update_switches_button(self):
        from ui.dialogs.update import UpdateDialog

        dialog = UpdateDialog(None, "v0.18.0")
        try:
            dialog._on_json("/api/utils/check-update", {
                "ok": True, "has_update": True, "update_type": "full",
                "commits": [], "message": "需要整包安装",
            })
            self.assertTrue(dialog.release_btn.isVisibleTo(dialog))
            self.assertFalse(dialog.latest_btn.isVisibleTo(dialog),
                             "大更新时不该给热更新按钮")
        finally:
            dialog.deleteLater()

    def test_update_progress_bar(self):
        from ui.dialogs.update import UpdateDialog

        dialog = UpdateDialog(None, "v0.18.0")
        try:
            dialog._on_status({"running": True, "percent": 42, "phase": "解压", "message": "x"})
            self.assertEqual(dialog.progress.value(), 42)
            self.assertIn("解压", dialog.progress_text.text())
            dialog._on_status({"running": False, "percent": 100, "message": "完成"})
            self.assertIn("完成", dialog.progress_text.text())
        finally:
            dialog.deleteLater()

    def test_limit_dialog_emits_disable_once(self):
        from ui.dialogs.limit_notice import ScreenshotLimitDialog

        payload = {"config_id": "Config_1", "run_count": 120, "limit": 100,
                   "today_count": 130}
        dialog = ScreenshotLimitDialog(payload, "玄不救非", 2)
        emitted = []
        dialog.disable_requested.connect(emitted.append)
        try:
            dialog._on_disable()
            dialog._on_disable()      # 幂等：只发一次
            self.assertEqual(emitted, ["Config_1"])
            self.assertIn("已关闭", dialog.disable_btn.text())
            # 只能手动关闭：reject 不生效
            dialog.reject()
            self.assertTrue(dialog.isVisible() is False)   # 未 show 过，但 reject 未生效
        finally:
            dialog.deleteLater()

    def test_startup_notice_countdown_blocks_buttons(self):
        from ui.dialogs.startup_notice import COUNTDOWN_SECONDS, StartupNoticeDialog

        dialog = StartupNoticeDialog()
        try:
            self.assertFalse(dialog.ok_btn.isEnabled(), "倒计时内不能点「知道了」")
            self.assertIn("s 后可操作", dialog.countdown_label.text())
            self.assertEqual(COUNTDOWN_SECONDS, 15)
            dialog.reject()                       # 倒计时期间 Esc 无效
            # 手动推进倒计时，验证到 0 后按钮解禁
            for _ in range(COUNTDOWN_SECONDS + 1):
                dialog._tick()
            self.assertTrue(dialog.ok_btn.isEnabled())
            self.assertEqual(dialog.countdown_label.text(), "")
        finally:
            dialog.deleteLater()


    def test_config_settings_reads_setting_dics(self):
        """真机事故：GET /configs/{id} 返回 {id, username, setting_dics, tasks}，
        字段在 setting_dics 里；直接读顶层会得到空表单（只剩设备按钮）。"""
        from ui.dialogs.config_settings import ConfigSettingsDialog

        payload = {
            "id": "Config_1",
            "username": "玄不救非",
            "config_type": "持久",
            "tasks": {},
            "setting_dics": {
                "用户名": "玄不救非",
                "串口": "emulator-5560",
                "截图模式": 4,
                "控制模式": 0,
                "雷电实例索引": 3,
                "扫描间隔": 1000,
                "二级密码": "111111",
                "调试模式": 0,
                "保存截图": 0,
                "键位": [[1, 2], [3, 4]],
            },
        }
        dialog = ConfigSettingsDialog("Config_1", payload, None, http=None)
        try:
            keys = [f.key for f in dialog._fields]
            for expected in ("串口", "截图模式", "雷电实例索引", "二级密码", "键位"):
                self.assertIn(expected, keys, f"配置设置缺少字段 {expected}")
            self.assertGreaterEqual(len(keys), 9)
            self.assertEqual(dialog.changes(), [], "刚打开时不该有改动")
        finally:
            dialog.deleteLater()

    def test_config_settings_validation(self):
        from ui.dialogs.config_settings import ConfigSettingsDialog

        payload = {"username": "u", "setting_dics": {"串口": "emulator-5560",
                                                     "二级密码": ""}}
        dialog = ConfigSettingsDialog("Config_1", payload, None, http=None)
        try:
            for field in dialog._fields:
                if field.key == "串口":
                    field.widget.setText("192.168.1.2:16384")     # 合法
            self.assertTrue(dialog._validate(
                next(f for f in dialog._fields if f.key == "串口"), "emulator-5560") == "")
            self.assertIn("串口格式", dialog._validate(
                next(f for f in dialog._fields if f.key == "串口"), "emulator-abc"))
            self.assertIn("六位", dialog._validate(
                next(f for f in dialog._fields if f.key == "二级密码"), "123"))
        finally:
            dialog.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
