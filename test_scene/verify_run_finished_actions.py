# -*- coding: utf-8 -*-
"""回归：运行结束自动关闭模拟器 / 自动退出程序（Todo B5，统一待办 T1）。

判定复用已有的两个"运行结束"通知点（预设跑完 / 账号任务告一段落），避免再来一套口径：
* `IdleNotifier.notify_preset_finished()` / `notify_account_idle()` 现在**返回是否真的通知了**，
  服务侧只有在这两个返回 True 时才执行动作（不会每次扫描都触发）；
* 动作 = 先停调度器（非阻塞 + 等停稳）→ 再关模拟器 → 最后把 `exit_requested` 写进快照，
  由 Qt 前端负责关窗，launcher 收尾（后端不 os._exit，避免日志/设备未释放）。
"""

from __future__ import annotations

import os
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    import PySide6.QtWidgets  # noqa: F401

    _HAS_QT = True
except Exception:                                   # pragma: no cover
    _HAS_QT = False


class _Logger:
    def __init__(self):
        self.records = []

    def _add(self, level, msg, *args):
        try:
            text = msg % args if args else msg
        except Exception:
            text = str(msg)
        self.records.append((level, str(text)))

    def debug(self, m, *a, **k):
        self._add("DEBUG", m, *a)

    def info(self, m, *a, **k):
        self._add("INFO", m, *a)

    def warning(self, m, *a, **k):
        self._add("WARNING", m, *a)

    def error(self, m, *a, **k):
        self._add("ERROR", m, *a)

    def texts(self, level=None):
        return [t for lv, t in self.records if level is None or lv == level]


class _Device:
    def __init__(self, ok=True):
        self.ok = ok
        self.calls = []

    def stop_emulator(self):
        self.calls.append("stop_emulator")
        return self.ok


class _Service:
    """FinishActions 的最小宿主。"""

    def __init__(self, *, running=False, device=None):
        self.logger = _Logger()
        self.running = running
        self.device = device
        self.stop_requests = []
        self.exit_requests = []
        self.order = []

    def request_stop(self, reason):
        self.order.append("request_stop")
        self.stop_requests.append(reason)

    def request_exit(self, reason):
        self.order.append("request_exit")
        self.exit_requests.append(reason)


class SettingsKeysTest(unittest.TestCase):
    def test_defaults_present_and_off(self):
        from backend.core.settings_store import SettingsService

        service = SettingsService()
        self.assertFalse(service.getboolean("助手设置", "运行结束自动关闭模拟器",
                                            default=None))
        self.assertFalse(service.getboolean("助手设置", "运行结束自动关闭程序",
                                            default=None))


class FinishActionsTest(unittest.TestCase):
    def _actions(self, service, flags=(False, False)):
        from backend.services.scheduler.finish_actions import FinishActions

        actions = FinishActions(service)
        actions.flags = lambda: flags                     # type: ignore[assignment]
        # 同步执行"后台线程"，测试不需要真线程
        actions._thread_factory = lambda target: target()
        return actions

    def test_both_off_does_nothing(self):
        service = _Service(device=_Device())
        actions = self._actions(service, (False, False))
        self.assertFalse(actions.after_run_finished("预设任务全部执行完毕"))
        self.assertEqual(service.order, [])
        self.assertEqual(service.device.calls, [])

    def test_close_emulator_only(self):
        device = _Device()
        service = _Service(device=device)
        actions = self._actions(service, (True, False))
        self.assertTrue(actions.after_run_finished("任务告一段落"))
        self.assertEqual(device.calls, ["stop_emulator"])
        self.assertEqual(service.stop_requests, [], "没开自动退出就不该停调度器")
        self.assertEqual(service.exit_requests, [])
        self.assertTrue(any("自动关闭模拟器" in t for t in service.logger.texts("INFO")))

    def test_exit_only_stops_then_requests_exit(self):
        service = _Service(running=True)
        actions = self._actions(service, (False, True))
        # running 一直是 True 会等满超时，这里让等待立刻看到"已停"
        service.running = False
        self.assertTrue(actions.after_run_finished("预设任务全部执行完毕"))
        self.assertEqual(service.order, ["request_stop", "request_exit"])
        self.assertEqual(service.exit_requests, ["预设任务全部执行完毕"])
        self.assertEqual(service.device, None)

    def test_both_order_is_stop_emulator_exit(self):
        device = _Device()
        service = _Service(running=False, device=device)
        actions = self._actions(service, (True, True))
        self.assertTrue(actions.after_run_finished("任务告一段落"))
        self.assertEqual(service.order, ["request_stop", "request_exit"])
        self.assertEqual(device.calls, ["stop_emulator"])

    def test_waits_for_scheduler_stop(self):
        from backend.services.scheduler import finish_actions as fa

        service = _Service(running=True)

        def _stop(reason):
            service.order.append("request_stop")
            service.running = False

        service.request_stop = _stop
        actions = self._actions(service, (False, True))
        old = fa.STOP_POLL_INTERVAL
        fa.STOP_POLL_INTERVAL = 0.01
        try:
            self.assertTrue(actions.after_run_finished("任务告一段落"))
        finally:
            fa.STOP_POLL_INTERVAL = old
        self.assertEqual(service.order, ["request_stop", "request_exit"],
                         "必须先等调度器停稳，再请求退出")

    def test_wait_timeout_still_proceeds(self):
        from backend.services.scheduler import finish_actions as fa

        service = _Service(running=True)          # 永远不停止
        actions = self._actions(service, (False, True))
        old_timeout, old_poll = fa.STOP_WAIT_TIMEOUT, fa.STOP_POLL_INTERVAL
        fa.STOP_WAIT_TIMEOUT, fa.STOP_POLL_INTERVAL = 0.05, 0.01
        try:
            actions.after_run_finished("任务告一段落")
        finally:
            fa.STOP_WAIT_TIMEOUT, fa.STOP_POLL_INTERVAL = old_timeout, old_poll
        self.assertTrue(any("超时" in t for t in service.logger.texts("WARNING")))
        self.assertEqual(service.exit_requests, ["任务告一段落"],
                         "等不到停止也要继续退出，不能半路放弃")

    def test_emulator_failure_is_logged_not_raised(self):
        device = _Device(ok=False)
        service = _Service(device=device)
        actions = self._actions(service, (True, False))
        self.assertTrue(actions.after_run_finished("任务告一段落"))
        self.assertTrue(any("未响应关闭命令" in t
                            for t in service.logger.texts("WARNING")))

    def test_missing_device_is_safe(self):
        service = _Service(device=None)
        actions = self._actions(service, (True, False))
        self.assertTrue(actions.after_run_finished("任务告一段落"))
        self.assertTrue(any("设备未初始化" in t for t in service.logger.texts("WARNING")))


class SchedulerExitSignalTest(unittest.TestCase):
    """SchedulerService.request_exit / exit_requested / 快照字段。"""

    def _service(self):
        from backend.services.scheduler_service import SchedulerService

        service = SchedulerService.__new__(SchedulerService)
        service._lock = threading.RLock()
        service._exit_requested = ""
        service.logger = _Logger()
        service.pushes = []
        service._push_snapshot = lambda: service.pushes.append(1)
        return service

    def test_request_exit_sets_flag_and_pushes(self):
        service = self._service()
        self.assertEqual(service.exit_requested, "")
        service.request_exit("预设任务全部执行完毕")
        self.assertEqual(service.exit_requested, "预设任务全部执行完毕")
        self.assertEqual(len(service.pushes), 1, "要立刻推一次快照让前端看到")

    def test_empty_reason_falls_back(self):
        service = self._service()
        service.request_exit("")
        self.assertTrue(service.exit_requested)

    def test_snapshot_carries_exit_requested(self):
        from backend.services.scheduler.task_state_store import TaskStateStore

        service = _Service()
        service.exit_requested = "任务告一段落"
        service.logger = _Logger()
        store = TaskStateStore(service)
        captured = []
        store.subscribe_snapshot(captured.append)
        store.push_snapshot()
        self.assertEqual(captured[0]["exit_requested"], "任务告一段落")

    def test_snapshot_defaults_empty(self):
        from backend.services.scheduler.task_state_store import TaskStateStore

        service = _Service()
        service.logger = _Logger()
        store = TaskStateStore(service)
        self.assertEqual(store.state.get_snapshot().get("exit_requested", ""), "")
        store.push_snapshot()          # 缺属性也不能炸


class NotifierReturnsTest(unittest.TestCase):
    """两个通知方法必须返回"是否真的通知"，服务侧据此决定是否执行动作。"""

    def test_preset_finished_returns_true(self):
        from backend.services.scheduler.idle_notifier import IdleNotifier

        service = _Service()
        service.config = type("_C", (), {"get_config": lambda self, k, d=None: "用户"})()
        service._preset_total = 3
        notified = []
        service._notify_user = lambda title, msg: notified.append((title, msg))
        notifier = IdleNotifier(service)
        self.assertTrue(notifier.notify_preset_finished())
        self.assertEqual(len(notified), 1)

    def test_account_idle_early_returns_false(self):
        from backend.services.scheduler.idle_notifier import IdleNotifier

        class _Queue:
            def get_tasks_by_status(self, status):
                return []

        service = _Service()
        service.run_once = True                     # 预设模式不进空闲判定
        service.config = type("_C", (), {"get_config": lambda self, k, d=None: "用户"})()
        service.task_queue = _Queue()
        notifier = IdleNotifier(service)
        self.assertIs(notifier.notify_account_idle(__import__("datetime").datetime.now()),
                      False)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class UiExitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    def _window(self):
        from ui.app import MainWindow

        window = MainWindow(demo=True)
        self.addCleanup(window.deleteLater)
        return window

    def test_exit_requested_shows_toast_and_schedules_once(self):
        from unittest.mock import patch

        window = self._window()
        scheduled = []
        window._detail_cid = "Config_1"       # 二级页正在看该配置
        window.detail.logs.clear()
        window.main_logs.clear()
        # 注意：QTimer.singleShot 是**类方法**，toast 的自动消失也会走到这里，
        # 所以只统计「3000ms 且回调是退出函数」的那一次。
        with patch("ui.app.QTimer.singleShot",
                   side_effect=lambda ms, fn: scheduled.append((ms, fn))):
            window._maybe_exit_requested("Config_1", "预设任务全部执行完毕")
            window._maybe_exit_requested("Config_1", "预设任务全部执行完毕")   # 重复快照
        exits = [item for item in scheduled
                 if item[0] == 3000
                 and getattr(item[1], "__name__", "") == "_quit_after_run_finished"]
        self.assertEqual(len(exits), 1, f"同一原因只调度一次退出：{scheduled}")
        self.assertTrue(any("3 秒后退出" in toast.text
                            for toast in window.toast_mgr._items))
        # 2026-12-08 日志分流：配置级"运行结束"只进该配置日志，不进主程序日志
        self.assertTrue(any("运行结束" in r.message
                            for r in window.detail.logs.model._rows))
        self.assertFalse(any("运行结束" in r.message
                             for r in window.main_logs.model._rows),
                         "配置级运行结束不能进主程序日志")

    def test_empty_reason_ignored(self):
        from unittest.mock import patch

        window = self._window()
        with patch("ui.app.QTimer.singleShot") as single:
            window._maybe_exit_requested("Config_1", "")
        self.assertFalse(single.called)

    def test_quit_closes_window_and_app(self):
        from unittest.mock import patch

        window = self._window()
        closed = []
        window.close = lambda: closed.append(1)
        with patch("PySide6.QtWidgets.QApplication.quit") as quit_spy:
            window._quit_after_run_finished()
        self.assertTrue(closed, "退出前要关窗（launcher 靠 UI 退出感知）")
        self.assertTrue(quit_spy.called)


if __name__ == "__main__":
    unittest.main(verbosity=2)
