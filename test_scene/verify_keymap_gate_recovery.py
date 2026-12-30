"""配置页键位截图请求：失败后可重试，且只消费本次请求的结果。"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QApplication
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, "需要 PySide6")
class KeymapGateRecoveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["test"])

    def page(self, tagged=True):
        from ui.views.config_page import ConfigSettingsPage

        class FakeHttp(QObject):
            json_ready = Signal(str, object)
            failed = Signal(str, str)
            if tagged:
                json_tagged = Signal(str, object, object)
                failed_tagged = Signal(str, object, str)

            def get(self, path, timeout=None, tag=""):
                self.request = (path, tag)

        self.http = FakeHttp()
        page = ConfigSettingsPage("Config_1", {"setting_dics": {}}, self.http)
        self.addCleanup(page.deleteLater)
        page._show_keymap_dialog = Mock()
        self.errors = []
        page.keymap_open_failed.connect(self.errors.append)
        page.keymap_btn.click()
        self.assertFalse(page.keymap_btn.isEnabled())
        self.assertTrue(page.keymap_busy.isVisibleTo(page))
        return page

    def test_http_error_unlocks_button_and_retry_uses_only_its_own_response(self):
        page = self.page()
        path, ticket = self.http.request
        # 与 HttpClient 一致，HTTP 500 走两个失败信号，不会返回 JSON 成功信号。
        self.http.failed.emit(path, "截图失败")
        self.http.failed_tagged.emit(path, ticket, "截图失败")
        self.assertTrue(page.keymap_btn.isEnabled())
        self.assertFalse(page.keymap_busy.isVisibleTo(page))
        self.assertIn("截图失败", page.hint.text())
        self.assertEqual(self.errors, ["截图失败"])
        page.keymap_btn.click()
        _, retry = self.http.request
        self.http.failed_tagged.emit(path, ticket, "迟到的失败")
        self.http.json_tagged.emit(path, ticket, {"image": "old"})
        self.assertTrue(page._keymap_pending)
        page._show_keymap_dialog.assert_not_called()
        self.http.json_tagged.emit(path, retry, {"image": "new"})
        page._show_keymap_dialog.assert_called_once_with(prefetched={"image": "new"})
        self.assertFalse(page._keymap_pending)
        self.assertEqual(self.errors, ["截图失败"])

    def test_another_screenshot_and_precheck_must_not_open_dialog(self):
        page = self.page()
        path, ticket = self.http.request
        self.http.json_tagged.emit("/api/device/Config_2/screenshot", "", {"image": "other"})
        self.http.json_tagged.emit("/api/scheduler/precheck/Config_1", "", {"errors": []})
        self.http.json_tagged.emit(path, "", {"image": "unrelated"})
        page._show_keymap_dialog.assert_not_called()
        self.assertTrue(page._keymap_pending)
        self.http.failed_tagged.emit(path, ticket, "超时")
        self.assertEqual(self.errors, ["超时"])

    def test_legacy_failure_only_resets_matching_request(self):
        page = self.page(tagged=False)
        path, _ = self.http.request
        self.http.failed.emit("/api/device/Config_2/screenshot", "其他配置")
        self.assertTrue(page._keymap_pending)
        self.http.failed.emit(path, "未连接模拟器")
        self.assertTrue(page.keymap_btn.isEnabled())
        self.assertEqual(self.errors, ["未连接模拟器"])
        page._show_keymap_dialog.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
