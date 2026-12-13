# -*- coding: utf-8 -*-
"""回归：预约启动（Todo B1，统一待办 T2）。

用户点「预约启动」→ 选时间 → 到点自动执行**一键启动链**（开模拟器 → 等 adb →
开火影），可选顺带启动调度器。原则不变：模拟器只能由本程序拉起。

锁住的行为：
* 时间解析：auto（未到就今天，过了就明天）/ today / tomorrow；
* 到点检查只触发一次，触发后条目移除；单条失败不影响其它预约；
* 取消（单条 / 按配置批量）与上限；
* 后台线程安全停止；
* API：POST 登记 / GET 列表 / DELETE 取消，参数错误 400、配置不存在 404；
* Qt 对话框：默认 5 分钟后、提交字段正确、列表渲染与取消、失败提示。
"""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from backend.services.start_schedule import (  # noqa: E402
    DAY_AUTO, DAY_TODAY, DAY_TOMORROW, MAX_ENTRIES, MODE_DAILY, MODE_ONCE,
    StartSchedule, parse_time, resolve_at,
)

try:
    from PySide6.QtCore import QObject, Signal

    import PySide6.QtWidgets  # noqa: F401

    _HAS_QT = True
except Exception:                                   # pragma: no cover
    _HAS_QT = False


class TimeParseTest(unittest.TestCase):
    def test_parse_ok(self):
        self.assertEqual(parse_time("07:30"), (7, 30))
        self.assertEqual(parse_time("7：05"), (7, 5), "全角冒号与单位数小时")

    def test_parse_invalid(self):
        for bad in ("", "7", "25:00", "12:60", "abc"):
            with self.assertRaises(ValueError):
                parse_time(bad)

    def test_auto_today_when_future(self):
        now = datetime(2026, 12, 7, 10, 0)
        at = resolve_at(now, "11:30", DAY_AUTO)
        self.assertEqual(at, datetime(2026, 12, 7, 11, 30))

    def test_auto_tomorrow_when_past(self):
        now = datetime(2026, 12, 7, 10, 0)
        at = resolve_at(now, "09:00", DAY_AUTO)
        self.assertEqual(at, datetime(2026, 12, 8, 9, 0), "已过时间点应顺延到明天")

    def test_today_and_tomorrow_explicit(self):
        now = datetime(2026, 12, 7, 10, 0)
        self.assertEqual(resolve_at(now, "09:00", DAY_TODAY),
                         datetime(2026, 12, 7, 9, 0), "today 允许过去时间（立即触发）")
        self.assertEqual(resolve_at(now, "11:00", DAY_TOMORROW),
                         datetime(2026, 12, 8, 11, 0))

    def test_unknown_day_falls_back_to_auto(self):
        now = datetime(2026, 12, 7, 10, 0)
        self.assertEqual(resolve_at(now, "11:00", "bogus"), resolve_at(now, "11:00", DAY_AUTO))


class ScheduleServiceTest(unittest.TestCase):
    def _make(self, fire=None):
        clock = {"now": datetime(2026, 12, 7, 10, 0)}
        schedule = StartSchedule(fire=fire, now_fn=lambda: clock["now"],
                                 check_interval=0.01)
        return schedule, clock

    def test_add_and_list_sorted(self):
        schedule, _clock = self._make()
        schedule.add("Config_1", datetime(2026, 12, 7, 11, 0))
        schedule.add("Config_2", datetime(2026, 12, 7, 10, 30))
        items = schedule.list()
        self.assertEqual([e["config_id"] for e in items], ["Config_2", "Config_1"])
        schedule.stop()

    def test_add_requires_config(self):
        schedule, _ = self._make()
        with self.assertRaises(ValueError):
            schedule.add("", datetime(2026, 12, 7, 11, 0))
        schedule.stop()

    def test_capacity_limit(self):
        schedule, _ = self._make()
        at = datetime(2026, 12, 7, 11, 0)
        for index in range(MAX_ENTRIES):
            schedule.add(f"Config_{index}", at)
        with self.assertRaises(ValueError):
            schedule.add("Config_overflow", at)
        schedule.stop()

    def test_cancel_single_and_by_config(self):
        schedule, _ = self._make()
        at = datetime(2026, 12, 7, 11, 0)
        first = schedule.add("Config_1", at)
        schedule.add("Config_1", at)
        second = schedule.add("Config_2", at)
        self.assertTrue(schedule.cancel(first["id"]))
        self.assertFalse(schedule.cancel(first["id"]), "重复取消返回 False")
        self.assertEqual(schedule.cancel_config("Config_1"), 1)
        self.assertEqual([e["id"] for e in schedule.list()], [second["id"]])
        schedule.stop()

    def test_check_due_fires_once_and_removes(self):
        fired = []
        schedule, clock = self._make(fired.append)
        schedule.add("Config_1", datetime(2026, 12, 7, 10, 5))
        self.assertEqual(schedule.check_due(), [], "没到点不触发")
        clock["now"] = datetime(2026, 12, 7, 10, 6)
        due = schedule.check_due()
        self.assertEqual(len(due), 1)
        self.assertEqual(fired[0]["config_id"], "Config_1")
        self.assertEqual(schedule.check_due(), [], "触发后条目移除，不会重复")
        schedule.stop()

    def test_fire_error_does_not_block_others(self):
        calls = []

        def fire(entry):
            calls.append(entry["config_id"])
            if entry["config_id"] == "Bad":
                raise RuntimeError("boom")

        schedule, clock = self._make(fire)
        at = datetime(2026, 12, 7, 10, 1)
        schedule.add("Bad", at)
        schedule.add("Good", at)
        clock["now"] = datetime(2026, 12, 7, 10, 2)
        schedule.check_due()
        self.assertEqual(calls, ["Bad", "Good"], "坏的一条不能挡住后面的")
        schedule.stop()

    def test_snapshot_serializes_datetimes(self):
        schedule, _ = self._make()
        schedule.add("Config_1", datetime(2026, 12, 7, 11, 0), start_scheduler=True)
        item = schedule.snapshot()[0]
        self.assertEqual(item["at"], "2026-12-07 11:00")
        self.assertIsInstance(item["created_at"], str)
        self.assertGreater(item["in_seconds"], 0)
        self.assertTrue(item["start_scheduler"])
        schedule.stop()

    def test_background_worker_fires(self):
        import time

        fired = []
        schedule, clock = self._make(fired.append)
        schedule.add("Config_1", datetime(2026, 12, 7, 10, 1))
        clock["now"] = datetime(2026, 12, 7, 10, 2)
        deadline = time.time() + 3.0
        while time.time() < deadline and not fired:
            time.sleep(0.02)
        schedule.stop()
        self.assertTrue(fired, "后台线程到点要真的触发")


class DailyScheduleTest(unittest.TestCase):
    """用户 2026-12-08：预约启动支持"一次 / 每天定时"两种模式。"""

    def _make(self, fire=None):
        clock = {"now": datetime(2026, 12, 7, 10, 0)}
        schedule = StartSchedule(fire=fire, now_fn=lambda: clock["now"],
                                 check_interval=0.01)
        return schedule, clock

    def test_once_is_default_and_removed_after_fire(self):
        fired = []
        schedule, clock = self._make(fired.append)
        schedule.add("Config_1", datetime(2026, 12, 7, 10, 5), mode=MODE_ONCE)
        clock["now"] = datetime(2026, 12, 7, 10, 6)
        schedule.check_due()
        self.assertEqual(len(fired), 1)
        self.assertEqual(schedule.list(), [], "一次模式触发后删除")
        schedule.stop()

    def test_daily_reschedules_next_day(self):
        fired = []
        schedule, clock = self._make(fired.append)
        schedule.add("Config_1", datetime(2026, 12, 7, 10, 5), mode=MODE_DAILY)
        clock["now"] = datetime(2026, 12, 7, 10, 6)
        due = schedule.check_due()
        self.assertEqual(len(due), 1)
        self.assertEqual(len(fired), 1)
        entries = schedule.list()
        self.assertEqual(len(entries), 1, "每天模式触发后仍保留")
        self.assertEqual(entries[0]["at"], datetime(2026, 12, 8, 10, 5))
        self.assertEqual(entries[0]["mode"], MODE_DAILY)

        clock["now"] = datetime(2026, 12, 8, 10, 6)
        schedule.check_due()
        self.assertEqual(len(fired), 2, "第二天同一时刻再次触发")
        self.assertEqual(schedule.list()[0]["at"], datetime(2026, 12, 9, 10, 5))
        schedule.stop()

    def test_daily_catches_up_after_long_sleep(self):
        fired = []
        schedule, clock = self._make(fired.append)
        schedule.add("Config_1", datetime(2026, 12, 7, 10, 5), mode=MODE_DAILY)
        clock["now"] = datetime(2026, 12, 10, 12, 0)
        schedule.check_due()
        self.assertEqual(len(fired), 1, "睡眠跨多天也只补触发一次")
        self.assertEqual(schedule.list()[0]["at"], datetime(2026, 12, 11, 10, 5))
        schedule.stop()


class ScheduleApiTest(unittest.TestCase):
    """API 层：登记 / 列表 / 取消。"""

    def setUp(self):
        from backend.services import start_schedule as module

        self.module = module
        self._old = module.start_schedule
        clock = {"now": datetime(2026, 12, 7, 10, 0)}
        self.clock = clock
        self.schedule = StartSchedule(fire=lambda entry: None,
                                      now_fn=lambda: clock["now"], check_interval=0.05)
        module.start_schedule = self.schedule
        self.addCleanup(self._restore)

    def _restore(self):
        self.module.start_schedule.stop()
        self.module.start_schedule = self._old

    def _api(self):
        from backend.api import device as device_api

        device_api.start_schedule = self.schedule
        return device_api

    def test_post_creates_entry(self):
        from unittest.mock import patch

        api = self._api()
        with patch.object(api.config_service, "get_config", return_value=object()):
            result = api.schedule_start("Config_1",
                                        api.ScheduleStartRequest(time="11:30",
                                                                 day="auto",
                                                                 start_scheduler=True))
        self.assertTrue(result["ok"])
        self.assertEqual(result["entry"]["at"], "2026-12-07 11:30")
        self.assertTrue(result["entry"]["start_scheduler"])
        self.assertEqual(len(self.schedule.list()), 1)

    def test_post_mode_daily(self):
        from unittest.mock import patch

        api = self._api()
        with patch.object(api.config_service, "get_config", return_value=object()):
            result = api.schedule_start("Config_1",
                                        api.ScheduleStartRequest(time="11:30",
                                                                 mode="daily"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["entry"]["mode"], "daily")
        self.assertEqual(self.schedule.list()[0]["mode"], "daily")

    def test_post_once_explicit_future_at(self):
        from unittest.mock import patch

        api = self._api()
        with patch.object(api.config_service, "get_config", return_value=object()):
            result = api.schedule_start(
                "Config_1", api.ScheduleStartRequest(
                    mode="once", at="2026-12-07T11:30", start_scheduler=True))
        self.assertTrue(result["ok"])
        self.assertEqual(result["entry"]["at"], "2026-12-07 11:30")
        self.assertEqual(result["entry"]["mode"], "once")

    def test_post_once_past_at_400(self):
        from fastapi import HTTPException
        from unittest.mock import patch

        api = self._api()
        with patch.object(api.config_service, "get_config", return_value=object()):
            with self.assertRaises(HTTPException) as ctx:
                api.schedule_start(
                    "Config_1", api.ScheduleStartRequest(
                        mode="once", at="2026-12-07T09:00"))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("晚于当前时间", ctx.exception.detail)

    def test_post_missing_config_404(self):
        from fastapi import HTTPException
        from unittest.mock import patch

        api = self._api()
        with patch.object(api.config_service, "get_config", return_value=None):
            with self.assertRaises(HTTPException) as ctx:
                api.schedule_start("Nope", api.ScheduleStartRequest(time="11:30"))
        self.assertEqual(ctx.exception.status_code, 404)

    def test_post_bad_time_400(self):
        from fastapi import HTTPException
        from unittest.mock import patch

        api = self._api()
        with patch.object(api.config_service, "get_config", return_value=object()):
            with self.assertRaises(HTTPException) as ctx:
                api.schedule_start("Config_1", api.ScheduleStartRequest(time="25:99"))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_list_and_delete(self):
        api = self._api()
        entry = self.schedule.add("Config_1", datetime(2026, 12, 7, 11, 0))
        listed = api.list_schedule_start()
        self.assertEqual(len(listed["items"]), 1)
        self.assertEqual(api.cancel_schedule_start(entry["id"])["ok"], True)
        self.assertEqual(api.list_schedule_start()["items"], [])
        self.assertFalse(api.cancel_schedule_start(999)["ok"])


class _FakeSignals(QObject):
    """对话框 connect 用的信号容器（必须在模块级，跳过 Qt 时定义也需要）。"""

    json_ready = Signal(str, object)
    failed = Signal(str, str)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class ScheduleDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app
        cls.app = build_app(["test"])

    class _FakeHttp:
        """对话框会 connect json_ready/failed，替身必须带可 connect 的信号。"""

        def __init__(self):
            self.calls = []
            self._signals = _FakeSignals()

        @property
        def json_ready(self):
            return self._signals.json_ready

        @property
        def failed(self):
            return self._signals.failed

        def get(self, path, timeout=None):
            self.calls.append(("GET", path))

        def post(self, path, payload=None, timeout=None):
            self.calls.append(("POST", path, payload))

        def delete(self, path, timeout=None):
            self.calls.append(("DELETE", path))

    def _dialog(self):
        from ui.dialogs.schedule import ScheduleStartDialog

        http = self._FakeHttp()
        dialog = ScheduleStartDialog(http, "Config_1", "账号一")
        self.addCleanup(dialog.deleteLater)
        return dialog, http

    def test_opens_and_fetches_list(self):
        from PySide6.QtWidgets import QLabel

        dialog, http = self._dialog()
        self.assertTrue(any(call[1] == "/api/device/schedule-start" for call in http.calls))
        title_texts = [label.text() for label in dialog.findChildren(QLabel)]
        self.assertTrue(any("账号一" in text for text in title_texts), title_texts)

    def test_default_time_is_about_5_minutes_later(self):
        from PySide6.QtCore import QTime

        dialog, _ = self._dialog()
        now = QTime.currentTime()
        target = dialog.time_edit.time()
        delta = (now.secsTo(target)) % 86400
        self.assertGreaterEqual(delta, 240, "默认应是稍后一点，而不是整点")
        self.assertLessEqual(delta, 400)

    def test_submit_payload_modes(self):
        dialog, http = self._dialog()
        self.assertEqual(dialog.mode_box.count(), 2, "只提供一次/每天两种")
        dialog.mode_box.setCurrentIndex(1)          # 每天
        dialog.start_scheduler.setChecked(True)
        dialog._on_submit()
        posts = [call for call in http.calls if call[0] == "POST"]
        self.assertEqual(len(posts), 1)
        _m, path, payload = posts[0]
        self.assertTrue(path.endswith("/schedule-start"))
        self.assertEqual(payload["mode"], "daily")
        self.assertTrue(payload["start_scheduler"])
        self.assertRegex(payload["time"], r"^\d{2}:\d{2}$")

    def test_once_mode_uses_datetime_and_width(self):
        from PySide6.QtCore import QDateTime

        dialog, _ = self._dialog()
        dialog.show()
        self.app.processEvents()
        self.assertEqual(dialog.mode_box.currentData() if hasattr(
            dialog.mode_box, "currentData") else None, None)
        self.assertIs(dialog.time_stack.currentWidget(), dialog.datetime_edit)
        self.assertGreaterEqual(dialog.datetime_edit.width(), 160)
        self.assertGreaterEqual(dialog.time_edit.width(), 100)
        from PySide6.QtCore import QPoint
        mode_y = dialog.mode_box.mapTo(dialog, QPoint(0, 0)).y()
        time_y = dialog.datetime_edit.mapTo(dialog, QPoint(0, 0)).y()
        self.assertLess(mode_y, time_y, "预约类型应排在时间前面")
        self.assertGreaterEqual(dialog.datetime_edit.minimumDateTime(),
                                QDateTime.currentDateTime().addSecs(-1))
        payload = dialog.payload()
        self.assertEqual(payload["mode"], "once")
        self.assertRegex(payload["at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")

    def test_once_rejects_past_before_post(self):
        from PySide6.QtCore import QDateTime

        dialog, http = self._dialog()
        dialog.datetime_edit.setMinimumDateTime(QDateTime.currentDateTime().addSecs(-3600))
        dialog.datetime_edit.setDateTime(QDateTime.currentDateTime().addSecs(-60))
        before = len([c for c in http.calls if c[0] == "POST"])
        dialog._on_submit()
        after = len([c for c in http.calls if c[0] == "POST"])
        self.assertEqual(before, after)
        self.assertIn("晚于当前时间", dialog.status.text())

    def test_daily_items_render_mode_and_countdown(self):
        dialog, _ = self._dialog()
        dialog._on_json("/api/device/schedule-start", {"ok": True, "items": [
            {"id": 8, "config_id": "Config_1", "at": "2026-12-08 10:05",
             "in_seconds": 86400, "mode": "daily"},
        ]})
        text = dialog.list_widget.item(0).text()
        self.assertIn("每天", text)
        self.assertIn("10:05", text)

    def test_apply_items_renders_and_ids_kept(self):
        dialog, _ = self._dialog()
        dialog._on_json("/api/device/schedule-start", {"ok": True, "items": [
            {"id": 7, "config_id": "Config_1", "at": "2026-12-07 11:30",
             "in_seconds": 5400, "start_scheduler": True},
        ]})
        self.assertEqual(dialog.list_widget.count(), 1)
        text = dialog.list_widget.item(0).text()
        self.assertIn("11:30", text)
        self.assertIn("还有", text)
        self.assertIn("启动调度器", text)
        self.assertEqual(dialog.list_widget.item(0).data(0x0100), 7)

    def test_cancel_selected_entry(self):
        dialog, http = self._dialog()
        dialog._on_json("/api/device/schedule-start", {"ok": True, "items": [
            {"id": 7, "config_id": "Config_1", "at": "2026-12-07 11:30",
             "in_seconds": 5400},
        ]})
        dialog.list_widget.setCurrentRow(0)
        dialog._on_cancel()
        deletes = [call for call in http.calls if call[0] == "DELETE"]
        self.assertEqual(len(deletes), 1)
        self.assertTrue(deletes[0][1].endswith("/schedule-start/7"))

    def test_cancel_without_selection_hints(self):
        dialog, http = self._dialog()
        dialog._on_cancel()
        self.assertIn("选中", dialog.status.text())
        self.assertFalse([c for c in http.calls if c[0] == "DELETE"])

    def test_entry_created_response_then_refresh(self):
        dialog, http = self._dialog()
        dialog._on_json("/api/device/Config_1/schedule-start",
                        {"ok": True, "entry": {"id": 3, "at": "2026-12-07 11:30"}})
        self.assertIn("已预约", dialog.status.text())
        self.assertTrue(dialog.submit_btn.isEnabled())
        self.assertTrue(any(call[0] == "GET" for call in http.calls[-1:]))

    def test_failed_request_reenables_button_and_hints(self):
        dialog, _ = self._dialog()
        dialog._on_submit()
        dialog._on_failed("/api/device/Config_1/schedule-start", "连接超时")
        self.assertTrue(dialog.submit_btn.isEnabled())
        self.assertIn("连接超时", dialog.status.text())


@unittest.skipUnless(_HAS_QT, "未安装 PySide6，跳过 Qt 测试")
class CardMenuEntryTest(unittest.TestCase):
    def test_schedule_action_in_both_menus(self):
        from ui.widgets.cards import ACCOUNT_ACTIONS, PRESET_ACTIONS

        for actions in (ACCOUNT_ACTIONS, PRESET_ACTIONS):
            keys = [item[0] for item in actions if item[0]]
            self.assertIn("schedule_start", keys)


if __name__ == "__main__":
    unittest.main(verbosity=2)
