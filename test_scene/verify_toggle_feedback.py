"""无 Qt、无网络：对真实任务开关回调注入离线 HTTP 和任务行。"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]


def callbacks(file, name, methods):
    """只加载指定的回调函数，不导入 Qt 或启动应用。"""
    path = ROOT / file
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)
    body = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in methods]
    namespace = {}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    return type(name, (), {key: namespace[key] for key in methods})


Window = callbacks("ui/app.py", "MainWindow", {
    "_on_toggle_task", "_untagged_task_toggle", "_finish_task_toggle",
    "_on_json", "_on_http_failed", "_on_json_tagged", "_on_http_failed_tagged",
    "_http_can_tag", "_notify_config", "_request_state",
})
Page = callbacks("ui/views/detail.py", "DetailPage", {"_on_tree_toggle", "apply_task_toggle"})


class ToggleFeedbackTest(unittest.TestCase):
    def setUp(self):
        win = self.win = Window()
        win.demo = False
        win._request_seq = 0
        win._toggle_pending = {}
        win._toggle_refresh = {}
        win._detail_cid = "C"
        win._http = SimpleNamespace(put=Mock(), get=Mock(), json_tagged=True, failed_tagged=True)
        win.toast, win._status = Mock(), Mock()
        win._config_tasks = {"C": {"A": {"是否启用": False}}}
        win._alerts = {"C": [{"scope": "task", "task_name": "A"}, {"scope": "system"}]}
        win._apply_alerts = lambda cid, alerts: win._alerts.update({cid: alerts})
        win._snapshots = {}
        page = win.account_detail = Page()
        page.card = SimpleNamespace(id="C")
        self.row = SimpleNamespace(name="A", enabled=False, status="failed", failed=True,
                                   failure_label="失败", failure_reason="未完成")
        page._all_tasks = [self.row]
        page._pending_switches = {}
        page._current_group = None
        page.filter_group = Mock()
        page._rebuild_tree = Mock()
        page.toggle_task = SimpleNamespace(emit=win._on_toggle_task)
        self.click = lambda enabled: page._on_tree_toggle("A", enabled)

    def request(self):
        call = self.win._http.put.call_args
        return call.args[0], call.kwargs["tag"]

    def test_http_failure_restores_switch_and_errors(self):
        win = self.win
        self.click(True)
        path, tag = self.request()
        self.assertFalse(self.row.enabled)
        self.assertTrue(self.row.failed)
        self.assertEqual(len(win._alerts["C"]), 2)
        self.assertNotIn("已启用", win._status.call_args.args[0])
        win._on_http_failed(path, "写入失败")  # HttpClient 总是先发无票据信号
        win.toast.assert_not_called()
        win._on_http_failed_tagged(path, tag, "写入失败")
        win.toast.assert_called_once()
        self.assertIn("写入失败", win.toast.call_args.args[0])
        self.assertFalse(win.account_detail._pending_switches)
        self.assertFalse(self.row.enabled)
        self.assertEqual(self.row.failure_reason, "未完成")
        self.assertEqual(len(win._alerts["C"]), 2)
        win._http.get.assert_any_call(f"/api/configs/C?toggle_refresh={tag[-1]}")

    def test_late_refresh_cannot_undo_successful_retry(self):
        win = self.win
        self.click(True)
        win._on_http_failed_tagged(*self.request(), "写入失败")
        win._on_config_detail = Mock()
        refresh = win._http.get.call_args_list[0].args[0]
        win._on_json(refresh, {"tasks": {}})
        win._on_config_detail.assert_called_once_with("C", {"tasks": {}})
        self.click(True)
        win._on_json_tagged(*self.request(), {"ok": True, "synced": False})
        for call in win._http.get.call_args_list:
            win._on_json(call.args[0], {"tasks": {}})
        win._on_config_detail.assert_called_once()
        self.assertTrue(self.row.enabled)

    def test_success_confirms_only_once_and_removes_only_matching_alert(self):
        win = self.win
        self.click(True)
        path, tag = self.request()
        data = {"ok": True, "synced": False}
        win._on_json(path, data)
        self.assertTrue(self.row.failed)
        win._on_json_tagged(path, tag, data)
        win._on_http_failed_tagged(path, tag, "重复回执")
        win.toast.assert_not_called()
        self.assertTrue(self.row.enabled)
        self.assertTrue(win._config_tasks["C"]["A"]["是否启用"])
        self.assertFalse(self.row.failed)
        self.assertEqual(win._alerts["C"], [{"scope": "system"}])
        self.assertIn("已启用", win._status.call_args.args[0])

    def test_rapid_changes_are_serialized_and_stale_reply_ignored(self):
        win = self.win
        self.click(True)
        path, tag = self.request()
        self.click(False)
        self.click(True)
        self.click(False)
        self.assertEqual(win._http.put.call_count, 1)
        win._on_json_tagged(path, tag, {"ok": True, "synced": False})
        new_path, new_tag = self.request()
        self.assertEqual(win._http.put.call_count, 2)
        self.assertIn("state=false", new_path)
        self.assertEqual(win.account_detail._pending_switches, {"A": False})
        win._on_http_failed_tagged(path, tag, "旧回执")
        win.toast.assert_not_called()
        win._on_json_tagged(new_path, new_tag, {"ok": False, "reason": "只读"})
        self.assertIn("只读", win.toast.call_args.args[0])
        self.assertTrue(self.row.enabled)  # 第二次失败，恢复第一次已确认值
        self.assertFalse(win.account_detail._pending_switches)

    def test_online_success_waits_for_scheduler_to_clear_alert(self):
        win = self.win
        self.click(True)
        win._on_json_tagged(*self.request(), {"ok": True, "synced": True})
        self.assertTrue(self.row.enabled)
        self.assertTrue(self.row.failed)
        self.assertEqual(len(win._alerts["C"]), 2)

    def test_other_task_reply_does_not_overwrite_pending_switch(self):
        win = self.win
        self.click(True)
        first = self.request()
        win._config_tasks["C"]["B"] = {"是否启用": True}
        win.account_detail._on_tree_toggle("B", False)
        second = self.request()
        win._on_json_tagged(*second, {"ok": True, "synced": False})
        self.assertFalse(win._config_tasks["C"]["B"]["是否启用"])
        self.assertEqual(win.account_detail._pending_switches, {"A": True})
        self.assertTrue(self.row.failed)
        win._on_http_failed_tagged(*first, "A 未保存")
        self.assertFalse(win._toggle_pending)
        self.assertFalse(win.account_detail._pending_switches)
        self.assertFalse(win._config_tasks["C"]["B"]["是否启用"])

    def test_disconnected_click_and_demo(self):
        win = self.win
        win._http = None
        self.click(True)
        self.assertFalse(win.account_detail._pending_switches)
        self.assertFalse(self.row.enabled)
        self.assertTrue(self.row.failed)
        self.assertIn("未连接后端", win.toast.call_args.args[0])
        win.demo = True
        self.click(True)
        self.assertTrue(self.row.enabled)
        self.assertFalse(self.row.failed)

    def test_old_client_and_other_config(self):
        win = self.win
        del win._http.json_tagged
        self.click(True)
        path = win._http.put.call_args.args[0]
        win._detail_cid = win.account_detail.card.id = "Other"
        win._on_json(path, {})
        self.assertNotIn(("C", "A"), win._toggle_pending)
        self.assertIn("保存失败", win._status.call_args.args[0])
        win.toast.assert_not_called()
        win.account_detail._rebuild_tree.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
