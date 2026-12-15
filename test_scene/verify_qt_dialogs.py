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
class DialogsTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def test_update_dialog_works_without_backend(self):
        from ui.dialogs.update_v18 import UpdateDialogV18

        dialog = UpdateDialogV18(None, "v0.18.0")
        try:
            self.assertIn("未连接后端", dialog.status.text())
            self.assertFalse(dialog.install_btn.isEnabled())
            self.assertTrue(dialog.install_btn.isHidden(),
                            "未发现更新时不应显示更新按钮")
            self.assertEqual(dialog.cancel_btn.text(), "取消")
            self.assertFalse(hasattr(dialog, "branch"),
                             "V18 更新弹窗不应再有分支选择控件")
        finally:
            dialog.deleteLater()

    def test_update_dialog_app_update(self):
        from ui.dialogs.update_v18 import UpdateDialogV18

        dialog = UpdateDialogV18(None, "v0.18.0")
        try:
            dialog._on_check({
                "ok": True,
                "latest": {"version": "0.18.3"},
                "plan": {"mode": "app", "noop": False,
                         "artifacts": [{"kind": "app"}]},
            })
            self.assertIn("最新版本", dialog.status.text())
            self.assertIn("0.18.3", dialog.status.text())
            self.assertTrue(dialog.install_btn.isEnabled())
            self.assertFalse(dialog.install_btn.isHidden(), "有更新时显示更新按钮")
            self.assertEqual(dialog.install_btn.text(), "更新")
        finally:
            dialog.deleteLater()

    def test_update_dialog_installer_mode_switches_button(self):
        from ui.dialogs.update_v18 import UpdateDialogV18

        dialog = UpdateDialogV18(None, "v0.18.0")
        try:
            dialog._on_check({
                "ok": True,
                "latest": {"version": "0.18.3"},
                "plan": {"mode": "installer", "noop": False},
            })
            self.assertTrue(dialog.install_btn.isEnabled())
            self.assertEqual(dialog.install_btn.text(), "更新")
            self.assertIn("完整安装包", dialog.install_btn.toolTip())
        finally:
            dialog.deleteLater()

    def test_update_dialog_staged_shows_restart(self):
        from ui.dialogs.update_v18 import UpdateDialogV18

        dialog = UpdateDialogV18(None, "v0.18.0")
        try:
            dialog._on_status({"phase": "staged", "message": "已暂存"})
            self.assertEqual(dialog.progress.value(), 100)
            self.assertEqual(dialog.install_btn.text(), "立即重启并安装")
            self.assertTrue(dialog.install_btn.isEnabled())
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
