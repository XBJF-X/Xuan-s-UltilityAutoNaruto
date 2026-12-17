# -*- coding: utf-8 -*-
"""回归：过期 WeeklySlot / 不在可执行窗口的到期任务 → 警告顺延，不记失败。

2026-12-17 Config_1 现场：
- 天地战场（周三 21:00~21:30）配置里残留 next_exec=2026-12-16 21:00；
- 周四 05:05 启动时 `_handle_initialization` 没有重算，扫描按正常排期启动；
- 进入执行阶段才抛 TimeOutDeadLineError，产生 ERROR 日志/错误截图/失败条幅。

本脚本覆盖：
1. 启动初始化：已过期且当前不在窗口 → 顺延下一未来窗口，WARNING，无异常/失败；
2. 当前仍在窗口内的过期任务保持补跑语义；
3. Daily 任务过期仍在窗口内 → 仍重排到当天窗口起点（旧行为不变）；
4. Daily 限时窗口（19:00~20:00）过期 → 顺延今天 19:00，不跳到明天；
5. 运行中扫描：到期但 probe 返回不可执行 → 只发 reschedule 命令，不进入就绪/执行；
6. 护栏不误伤：立即执行 / 跳过窗口 / 旧测试桩 / probe 异常 → 保持旧行为。
"""
from __future__ import annotations

import logging
import sys
import types
import unittest
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _factories import bare_new  # noqa: E402
from backend.core.legacy.Task.BaseTask import BaseTask  # noqa: E402
from backend.core.legacy.Task.TianDiZhanChang import TianDiZhanChang  # noqa: E402
from backend.core.legacy.Task.schedule import (  # noqa: E402
    Daily,
    Weekday,
    WeeklySlot,
)
from backend.services.scheduler.scan_loop import ScanLoop  # noqa: E402

logging.basicConfig(level=logging.CRITICAL)
_TZ = ZoneInfo("Asia/Shanghai")
_LOG = logging.getLogger("verify.weekly_slot")


def _at(year, month, day, hour=0, minute=0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=_TZ)


# 2026-12-16 周三；2026-12-17 周四
WED_2100 = _at(2026, 12, 16, 21, 0)
WED_2110 = _at(2026, 12, 16, 21, 10)
THU_0505 = _at(2026, 12, 17, 5, 5)
NEXT_WED_2100 = _at(2026, 12, 23, 21, 0)


class _FakeConfig:
    def __init__(self, next_dt: datetime | None):
        self.values = {
            "是否启用": True,
            "下次执行时间": int(next_dt.timestamp()) if next_dt else 0,
        }
        self.writes = 0

    def get_task_base_config(self, task_name, key, default=None):
        return self.values.get(key, default)

    def set_task_base_config(self, task_name, key, value):
        self.values[key] = value
        self.writes += 1

    def get_task_exe_param(self, task_name, name, default=None):
        return default

    def get_config(self, key, default=None):
        return default


class _WeeklyTask(BaseTask):
    """等价于天地战场/巅峰对决的周三 21:00~21:30 固定周窗口。"""
    schedule = WeeklySlot(Weekday.WED, time(21, 0), time(21, 30))


class _DailyTask(BaseTask):
    schedule = Daily()


class _DailyEveningTask(BaseTask):
    schedule = Daily(at=time(19, 0), until=time(20, 0))


def _make_task(cls, next_dt, now, logger=_LOG):
    task = bare_new(cls)
    task.task_name = "天地战场"
    task.config = _FakeConfig(next_dt)
    task.tz_info = _TZ
    task.logger = logger
    task.last_run_time = now
    task.__dict__["_bound_schedule"] = type(task).schedule.bind(
        task._build_schedule_context())
    return task


class StaleInitializationTest(unittest.TestCase):
    def test_missed_weekly_slot_reschedules_to_next_week(self):
        """周四 05:05 启动：周三窗口已过期 → 直接顺延下周三 21:00，警告不报错。"""
        task = _make_task(_WeeklyTask, WED_2100, THU_0505)
        with self.assertLogs("verify.weekly_slot", level="WARNING") as cm:
            result = task._handle_initialization(THU_0505)
        self.assertEqual(result, NEXT_WED_2100)
        self.assertTrue(any("已过期且当前不在可执行窗口" in m for m in cm.output),
                        cm.output)
        self.assertTrue(any("2026-12-23 21:00:00" in m for m in cm.output),
                        cm.output)

    def test_real_tiandizhanchang_missed_slot_reschedules_next_week(self):
        """真实任务 TianDiZhanChang（Custom 周窗口）同样顺延，不进入执行报错。"""
        task = _make_task(TianDiZhanChang, WED_2100, THU_0505)
        with self.assertLogs("verify.weekly_slot", level="WARNING") as cm:
            result = task._handle_initialization(THU_0505)
        self.assertEqual(result, NEXT_WED_2100)
        self.assertTrue(any("已过期且当前不在可执行窗口" in m for m in cm.output),
                        cm.output)

    def test_weekly_slot_inside_window_keeps_catchup(self):
        """周三 21:10 仍在窗口内：保持补跑（不跳到下周）。"""
        task = _make_task(_WeeklyTask, WED_2100, WED_2110)
        self.assertEqual(task._handle_initialization(WED_2110), WED_2100)

    def test_daily_stale_in_window_still_catches_up_today(self):
        """每日任务旧值 12-16 05:01，周四 05:05 仍在今天日窗口内 → 今天 05:01 补跑。"""
        yesterday_0501 = _at(2026, 12, 16, 5, 1)
        today_0501 = _at(2026, 12, 17, 5, 1)
        task = _make_task(_DailyTask, yesterday_0501, THU_0505)
        with self.assertLogs("verify.weekly_slot", level="WARNING") as cm:
            result = task._handle_initialization(THU_0505)
        self.assertEqual(result, today_0501)
        self.assertTrue(any("超前或已过期" in m for m in cm.output), cm.output)

    def test_daily_limited_window_reschedules_to_today_not_tomorrow(self):
        """每日 19:00~20:00 旧值昨天：今天 19:00 尚未到 → 顺延今天，不跳明天。"""
        yesterday_1900 = _at(2026, 12, 16, 19, 0)
        today_1900 = _at(2026, 12, 17, 19, 0)
        task = _make_task(_DailyEveningTask, yesterday_1900, THU_0505)
        with self.assertLogs("verify.weekly_slot", level="WARNING") as cm:
            result = task._handle_initialization(THU_0505)
        self.assertEqual(result, today_1900)
        self.assertTrue(any("已过期且当前不在可执行窗口" in m for m in cm.output),
                        cm.output)
        self.assertTrue(any("2026-12-17 19:00:00" in m for m in cm.output),
                        cm.output)

    def test_reschedule_missed_window_warns_saves_without_failure(self):
        """运行中扫描护栏可直接调用：警告 + 写回下一窗口，不写失败事实。"""
        task = _make_task(_WeeklyTask, WED_2100, THU_0505)
        with self.assertLogs("verify.weekly_slot", level="WARNING") as cm:
            result = task.reschedule_missed_window(THU_0505)
        self.assertEqual(result, NEXT_WED_2100)
        self.assertEqual(task.config.values["下次执行时间"],
                         int(NEXT_WED_2100.timestamp()))
        self.assertEqual(task.config.writes, 1)
        self.assertTrue(any("本次不执行" in m for m in cm.output), cm.output)
        self.assertIsNone(getattr(task, "last_failure", None))
        self.assertFalse(bool(getattr(task, "failed", False)))


NOW = _at(2026, 12, 17, 5, 5)


class _Task:
    def __init__(self, name="天地战场", *, status=2, priority=10,
                 activated=True, next_execute_time=NOW - timedelta(days=1),
                 force_execute_now=False):
        self.task_name = name
        self.current_status = status
        self.current_priority = priority
        self.base_priority = priority
        self.is_activated = activated
        self.next_execute_time = next_execute_time
        self.force_execute_now = force_execute_now
        self.ignore_time_window = False
        self.rescheduled = []
        self.probe_calls = []

    def __repr__(self):
        return f"<Task {self.task_name} st={self.current_status}>"


class _MissedTask(_Task):
    def probe_execute_window(self, now=None):
        self.probe_calls.append(now)
        return False, "窗口已过期"

    def reschedule_missed_window(self, now=None):
        self.rescheduled.append(now)
        self.next_execute_time = NEXT_WED_2100
        return NEXT_WED_2100


class _RunnableTask(_Task):
    def probe_execute_window(self, now=None):
        return True, "窗口内"

    def reschedule_missed_window(self, now=None):
        raise AssertionError("窗口内不应顺延")


class _SkipWindowTask(_MissedTask):
    def _should_skip_window_check(self):
        return True


class _BrokenProbeTask(_Task):
    def probe_execute_window(self, now=None):
        raise RuntimeError("probe boom")

    def reschedule_missed_window(self, now=None):
        raise AssertionError("探测异常按旧行为放行，不应顺延")


class _Queue:
    def __init__(self, tasks):
        self.tasks = {t.task_name: t for t in tasks}
        self.status_updates = []

    def get_tasks_by_status(self, status):
        return [t for t in self.tasks.values() if t.current_status == status]

    def update_task_status(self, task_name, new_status):
        task = self.tasks.get(task_name)
        if task is None:
            return False
        task.current_status = new_status
        self.status_updates.append((task_name, new_status))
        return True

    def get_task(self, task_name):
        return self.tasks.get(task_name)


class _Planner:
    def is_due(self, task, now):
        return bool(task.is_activated and task.next_execute_time
                    and task.next_execute_time <= now)

    def pick_next(self, ready_tasks):
        if not ready_tasks:
            return None
        return min(ready_tasks, key=lambda t: t.current_priority)

    def should_preempt(self, running_task, next_task):
        return False


class _Executor:
    def __init__(self):
        self.started = []

    def start_task(self, task):
        self.started.append(task.task_name)


def _service(tasks):
    svc = types.SimpleNamespace()
    svc.logger = _LOG
    svc.running = True
    svc.run_once = False
    svc.task_queue = _Queue(tasks)
    svc.planner = _Planner()
    svc.executor = _Executor()
    svc.on_task_state_change = None
    svc._notify_account_idle = lambda now: None
    svc._push_snapshot = lambda: None
    svc._update_task_status = svc.task_queue.update_task_status
    return svc


class ScanMissedWindowGuardTest(unittest.TestCase):
    def test_missed_due_task_rescheduled_not_started(self):
        task = _MissedTask()
        svc = _service([task])
        loop = ScanLoop(svc)
        commands = loop.plan(NOW)
        self.assertEqual([c[0] for c in commands],
                         ["reschedule_missed_window", "notify_idle"])
        loop.execute(commands)
        self.assertEqual(task.rescheduled, [NOW])
        self.assertEqual(task.current_status, 2, "仍留在等待队列，不进入执行")
        self.assertEqual(svc.executor.started, [])
        self.assertEqual(svc.task_queue.status_updates, [])
        self.assertFalse(bool(getattr(task, "failed", False)))

    def test_runnable_task_still_starts(self):
        task = _RunnableTask()
        svc = _service([task])
        loop = ScanLoop(svc)
        commands = loop.plan(NOW)
        self.assertEqual([c[0] for c in commands],
                         ["mark_ready", "start", "notify_idle"])
        loop.execute(commands)
        self.assertEqual(svc.executor.started, ["天地战场"])

    def test_force_execute_now_bypasses_window_guard(self):
        task = _MissedTask(force_execute_now=True)
        svc = _service([task])
        commands = ScanLoop(svc).plan(NOW)
        self.assertEqual([c[0] for c in commands],
                         ["mark_ready", "start", "notify_idle"])
        self.assertEqual(task.rescheduled, [])

    def test_skip_window_task_bypasses_guard(self):
        task = _SkipWindowTask()
        svc = _service([task])
        commands = ScanLoop(svc).plan(NOW)
        self.assertEqual([c[0] for c in commands],
                         ["mark_ready", "start", "notify_idle"])

    def test_legacy_task_without_probe_keeps_old_behavior(self):
        task = _Task()
        svc = _service([task])
        commands = ScanLoop(svc).plan(NOW)
        self.assertEqual([c[0] for c in commands],
                         ["mark_ready", "start", "notify_idle"])

    def test_probe_exception_keeps_old_behavior(self):
        task = _BrokenProbeTask()
        svc = _service([task])
        commands = ScanLoop(svc).plan(NOW)
        self.assertEqual([c[0] for c in commands],
                         ["mark_ready", "start", "notify_idle"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
