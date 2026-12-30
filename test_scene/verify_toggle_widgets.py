"""离屏点击真实 Qt 任务开关，使用内存 HTTP 回执，不启动服务或连接设备。"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication
from ui.app import MainWindow
from ui.resources import theme
from ui.widgets.task_list import TaskRow


class FakeHttp(QObject):
    json_ready = Signal(str, object)
    json_tagged = Signal(str, object, object)
    failed = Signal(str, str)
    failed_tagged = Signal(str, object, str)

    def __init__(self):
        super().__init__()
        self.requests = []
        self.reads = []

    def put(self, path, *, tag=None):
        self.requests.append((path, tag))

    def get(self, path, **kwargs):
        self.reads.append(path)

    def reply(self, index, error=""):
        path, tag = self.requests[index]
        if error:
            self.failed.emit(path, error)
            self.failed_tagged.emit(path, tag, error)
        else:
            result = {"ok": True, "synced": False}
            self.json_ready.emit(path, result)
            self.json_tagged.emit(path, tag, result)


class ToggleWidgetsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.set_palette("light")

    def setUp(self):
        self.window = MainWindow(demo=True)
        self.window.open_detail_demo(0)
        self.window.toast = Mock()
        self.page = self.window.account_detail
        self.page.load_tasks([TaskRow("任务A", enabled=False, status="disabled")])
        self.cid = self.window._detail_cid
        self.window._config_tasks[self.cid] = {"任务A": {"是否启用": False}}
        self.http = FakeHttp()
        self.window._http = self.http

    def tearDown(self):
        self.window.deleteLater()
        self.app.processEvents()

    def switch(self):
        return self.page._switches["任务A"]

    def test_rollback_then_retry(self):
        self.switch().click()
        self.assertTrue(self.switch().isChecked())
        self.assertEqual(self.page.task_model.rowCount(), 0)
        self.http.reply(0, "写入失败")
        self.assertFalse(self.switch().isChecked())
        self.assertIn("写入失败", self.window.toast.call_args.args[0])
        self.assertEqual(len(self.http.reads), 3)
        self.switch().click()
        self.http.reply(1)
        self.assertTrue(self.switch().isChecked())
        self.assertEqual(self.page.task_model.rowCount(), 1)
        self.assertTrue(self.window._config_tasks[self.cid]["任务A"]["是否启用"])

    def test_double_click_and_late_reply(self):
        self.switch().click()
        self.switch().click()
        self.assertEqual(len(self.http.requests), 1)
        self.http.reply(0)
        self.assertFalse(self.switch().isChecked())
        self.assertEqual(len(self.http.requests), 2)
        self.assertTrue(self.http.requests[1][0].endswith("state=false"))
        self.http.reply(1)
        self.http.reply(0)
        self.assertFalse(self.switch().isChecked())
        self.assertEqual(self.page.task_model.rowCount(), 0)


if __name__ == "__main__":
    unittest.main()
