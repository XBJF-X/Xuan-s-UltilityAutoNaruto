# -*- coding: utf-8 -*-
"""Q2 回归：任务级“结束后关闭模拟器和调度器”及叛忍等待。"""
from __future__ import annotations

import sys
import threading
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.task_state import TaskStatus  # noqa: E402
from backend.services.scheduler.constants import TASK_FINISH_STOP_REASON  # noqa: E402
from backend.services.scheduler.task_finish_action import (  # noqa: E402
    WAITING_TARGET, TaskFinishAction,
)
from backend.services.scheduler.task_queue import TaskQueue  # noqa: E402
from backend.services.scheduler_service import SchedulerService  # noqa: E402
from _factories import bare_new  # noqa: E402


class _Logger:
    def __init__(self):
        self.records = []

    def _add(self, level, msg, *args):
        try:
            text = msg % args if args else msg
        except Exception:
            text = str(msg)
        self.records.append((level, text))

    def info(self, msg, *args):
        self._add("INFO", msg, *args)

    def warning(self, msg, *args):
        self._add("WARNING", msg, *args)

    def error(self, msg, *args):
        self._add("ERROR", msg, *args)

    def debug(self, msg, *args):
        self._add("DEBUG", msg, *args)


class _Task:
    def __init__(self, name, status=TaskStatus.WAITING, next_execute=None):
        self.task_name = name
        self.status = status
        tz = ZoneInfo("Asia/Shanghai")
        self.next_execute_time = next_execute or (
            datetime.now(tz) + timedelta(hours=1))
        self.force_execute_now = False
        self.current_priority = 0
        self.create_time = datetime(2026, 1, 1)

    def __lt__(self, other):
        return self.task_name < other.task_name


def _service():
    # 只测结束动作相关方法：用 SimpleNamespace 避免触发 SchedulerService 的
    # 完整属性/状态机依赖。
    svc = SimpleNamespace(
        logger=_Logger(),
        _lock=threading.RLock(),
        task_queue=TaskQueue(),
        _task_finish_action=None,
        _close_emulator_after_task_finish=False,
        running=True,
        stop_requests=[],
    )

    def _request_stop(reason):
        svc.stop_requests.append(reason)

    svc.request_stop = _request_stop
    svc._on_task_finish_request = (
        SchedulerService._on_task_finish_request.__get__(svc))
    svc._notify_task_finished_for_finish = (
        SchedulerService._notify_task_finished_for_finish.__get__(svc))
    svc._resolve_task_finish_action = (
        SchedulerService._resolve_task_finish_action.__get__(svc))
    svc._begin_task_finish_close = (
        SchedulerService._begin_task_finish_close.__get__(svc))
    svc._cancel_task_finish_action = (
        SchedulerService._cancel_task_finish_action.__get__(svc))
    svc._close_emulator_after_task_finish_if_needed = (
        SchedulerService._close_emulator_after_task_finish_if_needed.__get__(svc))
    return svc


class _CloseParamConfig:
    def __init__(self, enabled):
        self.enabled = enabled

    def get_task_exe_param(self, task_name, key, default=None):
        if key == "执行结束后关闭模拟器和调度器":
            return self.enabled
        return default


def _recovery_service(enabled=True):
    svc = SimpleNamespace(
        logger=_Logger(),
        config=_CloseParamConfig(enabled),
        _recovery_close_task="",
        _recovery_close_pending=False,
        _finished_naturally=False,
    )
    for name in ("_note_stuck_close_intent", "_clear_recovery_close_intent",
                 "_on_recovery_failed_stop_requested",
                 "_consume_recovery_close_before_stop", "_mark_active_again"):
        setattr(svc, name, getattr(SchedulerService, name).__get__(svc))
    return svc


class RecoveryFailureCloseTest(unittest.TestCase):
    def _task(self, reason="frozen"):
        task = _Task("要塞争夺战")
        task.stop_reason = reason
        return task

    def test_stuck_stop_records_intent_only_when_param_true(self):
        svc = _recovery_service(True)
        svc._note_stuck_close_intent(self._task("frozen"))
        self.assertEqual(svc._recovery_close_task, "要塞争夺战")

        svc2 = _recovery_service(False)
        svc2._note_stuck_close_intent(self._task("frozen"))
        self.assertEqual(svc2._recovery_close_task, "")

    def test_non_stuck_stop_does_not_record_intent(self):
        svc = _recovery_service(True)
        task = self._task("")
        svc._note_stuck_close_intent(task)
        self.assertEqual(svc._recovery_close_task, "")

    def test_recovery_failure_stop_closes_after_stop(self):
        svc = _recovery_service(True)
        svc._note_stuck_close_intent(self._task("frozen"))
        self.assertTrue(svc._on_recovery_failed_stop_requested(
            "自动恢复失败：输入通道不可用"))
        self.assertTrue(svc._consume_recovery_close_before_stop(
            "自动恢复失败：输入通道不可用"))
        self.assertEqual(svc._recovery_close_task, "")
        self.assertFalse(svc._recovery_close_pending)

    def test_manual_stop_does_not_close(self):
        svc = _recovery_service(True)
        svc._note_stuck_close_intent(self._task("frozen"))
        self.assertFalse(svc._on_recovery_failed_stop_requested("用户停止"))
        svc._clear_recovery_close_intent("用户停止")
        self.assertEqual(svc._recovery_close_task, "")
        self.assertFalse(svc._consume_recovery_close_before_stop("用户停止"))

    def test_stop_consumes_recovery_intent_and_closes(self):
        svc = _recovery_service(True)
        svc._task_finish_action = None
        svc._close_emulator_after_task_finish = False
        svc.closed = []
        svc.stop_sequence = SimpleNamespace(run=lambda reason: True)
        svc._cancel_task_finish_action = (
            SchedulerService._cancel_task_finish_action.__get__(svc))
        svc.stop = SchedulerService.stop.__get__(svc)
        def _close_if_needed():
            if svc._close_emulator_after_task_finish:
                svc.closed.append(True)
        svc._close_emulator_after_task_finish_if_needed = _close_if_needed
        svc._note_stuck_close_intent(self._task("frozen"))
        svc._on_recovery_failed_stop_requested("自动恢复失败：输入通道不可用")
        self.assertTrue(svc.stop("自动恢复失败：输入通道不可用"))
        self.assertEqual(svc.closed, [True])

    def test_manual_stop_clears_intent_without_close(self):
        svc = _recovery_service(True)
        svc._task_finish_action = None
        svc._close_emulator_after_task_finish = False
        svc.closed = []
        svc.stop_sequence = SimpleNamespace(run=lambda reason: True)
        svc._cancel_task_finish_action = (
            SchedulerService._cancel_task_finish_action.__get__(svc))
        svc.stop = SchedulerService.stop.__get__(svc)
        def _close_if_needed():
            if svc._close_emulator_after_task_finish:
                svc.closed.append(True)
        svc._close_emulator_after_task_finish_if_needed = _close_if_needed
        svc._note_stuck_close_intent(self._task("frozen"))
        svc.stop("用户停止")
        self.assertEqual(svc.closed, [])
        self.assertEqual(svc._recovery_close_task, "")

    def test_new_task_start_clears_stale_intent(self):
        svc = _recovery_service(True)
        svc._note_stuck_close_intent(self._task("frozen"))
        svc._mark_active_again()
        self.assertEqual(svc._recovery_close_task, "")


class TaskFinishActionTest(unittest.TestCase):
    def test_wait_target_transitions(self):
        action = TaskFinishAction("天地战场", wait_for_task="叛忍来袭")
        self.assertEqual(action.state, WAITING_TARGET)
        self.assertFalse(action.ready)
        self.assertTrue(action.mark_target_finished("叛忍来袭"))
        self.assertTrue(action.ready)
        self.assertFalse(action.mark_target_finished("其它任务"))

    def test_unavailable_target_becomes_ready(self):
        action = TaskFinishAction("要塞争夺战", wait_for_task="叛忍来袭")
        self.assertTrue(action.resolve_target_unavailable("窗口过期"))
        self.assertTrue(action.ready)
        self.assertEqual(action.reason, "窗口过期")

    def test_cancel(self):
        action = TaskFinishAction("天地战场", wait_for_task="叛忍来袭")
        action.cancel("用户停止")
        self.assertFalse(action.active)
        self.assertEqual(action.state, "cancelled")


class ServiceFinishActionTest(unittest.TestCase):
    def test_immediate_action_requests_stop(self):
        svc = _service()
        svc._on_task_finish_request("天地战场", "")
        self.assertEqual(svc.stop_requests, [])
        svc._resolve_task_finish_action(set())
        svc._begin_task_finish_close()
        self.assertEqual(svc.stop_requests, [TASK_FINISH_STOP_REASON])
        self.assertTrue(svc._close_emulator_after_task_finish)

    def test_waits_for_running_target(self):
        svc = _service()
        target = _Task("叛忍来袭", status=TaskStatus.RUNNING)
        svc.task_queue.enqueue(target)
        svc._on_task_finish_request("天地战场", "叛忍来袭")
        svc._resolve_task_finish_action(set())
        self.assertEqual(svc.stop_requests, [])
        svc._notify_task_finished_for_finish("叛忍来袭")
        svc._resolve_task_finish_action(set())
        svc._begin_task_finish_close()
        self.assertEqual(svc.stop_requests, [TASK_FINISH_STOP_REASON])

    def test_missing_target_closes_immediately(self):
        svc = _service()
        svc._on_task_finish_request("天地战场", "叛忍来袭")
        svc._resolve_task_finish_action(set())
        svc._begin_task_finish_close()
        self.assertEqual(svc.stop_requests, [TASK_FINISH_STOP_REASON])

    def test_skipped_activation_closes_immediately(self):
        svc = _service()
        target = _Task("叛忍来袭", status=TaskStatus.WAITING,
                       next_execute=datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(minutes=1))
        svc.task_queue.enqueue(target)
        svc._on_task_finish_request("天地战场", "叛忍来袭")
        svc._resolve_task_finish_action(set())
        svc._begin_task_finish_close()
        self.assertEqual(svc.stop_requests, [TASK_FINISH_STOP_REASON])

    def test_skipped_activation_with_future_schedule_still_closes(self):
        # 窗口跳过时目标可能仍保留一个未来排期；它不是本次激活排的，不能等。
        svc = _service()
        target = _Task("叛忍来袭", status=TaskStatus.WAITING,
                       next_execute=datetime.now(ZoneInfo("Asia/Shanghai"))
                       + timedelta(days=7))
        svc.task_queue.enqueue(target)
        svc._on_task_finish_request("天地战场", "叛忍来袭")
        svc._resolve_task_finish_action(set())
        svc._begin_task_finish_close()
        self.assertEqual(svc.stop_requests, [TASK_FINISH_STOP_REASON])

    def test_scheduled_future_target_waits(self):
        svc = _service()
        target = _Task("叛忍来袭", status=TaskStatus.WAITING,
                       next_execute=datetime.now(ZoneInfo("Asia/Shanghai")) + timedelta(minutes=30))
        svc.task_queue.enqueue(target)
        svc._delayed_activation_tasks = {"叛忍来袭"}
        svc._on_task_finish_request("天地战场", "叛忍来袭")
        svc._resolve_task_finish_action(set())
        self.assertEqual(svc.stop_requests, [])
        self.assertEqual(svc._task_finish_action.state, WAITING_TARGET)

    def test_manual_cancel_clears_action(self):
        svc = _service()
        svc._on_task_finish_request("天地战场", "叛忍来袭")
        svc._cancel_task_finish_action("用户停止")
        self.assertIsNone(svc._task_finish_action)
        self.assertFalse(svc._close_emulator_after_task_finish)

    def test_close_emulator_after_stop(self):
        svc = _service()
        action = TaskFinishAction("天地战场")
        svc._task_finish_action = action
        action.mark_executing()
        svc._close_emulator_after_task_finish = True
        svc.config = SimpleNamespace()
        emulator = mock.Mock()
        emulator.supported = True
        emulator.describe.return_value = "fake"
        emulator.stop.return_value = (True, "ok")
        with mock.patch(
                "backend.services.emulator_control.EmulatorController.from_config",
                return_value=emulator):
            svc._close_emulator_after_task_finish_if_needed()
        emulator.stop.assert_called_once()
        self.assertFalse(svc._close_emulator_after_task_finish)
        self.assertEqual(action.state, "done")


class _TaskConfig:
    def __init__(self, params):
        self.params = params

    def get_task_exe_param(self, task_name, key, default=None):
        return self.params.get(key, default)


class SourceTaskHookTest(unittest.TestCase):
    def _task(self, cls, params):
        task = bare_new(cls, task_name=cls.__name__, config=_TaskConfig(params),
                        logger=_Logger())
        task.activations = []
        task.finish_requests = []
        task._activate_another_task = lambda name, **kw: task.activations.append(
            (name, kw))
        task._request_task_finish = lambda wait_for_task="": task.finish_requests.append(
            wait_for_task)
        task.get_cycle_execute_time = lambda current, completed=True: current
        task._panren_delay = None
        return task

    def test_tiandi_close_without_panren(self):
        from backend.core.legacy.Task.TianDiZhanChang import TianDiZhanChang
        task = self._task(TianDiZhanChang, {
            "执行结束后是否有叛忍": False,
            "执行结束后关闭模拟器和调度器": True,
        })
        task.on_complete(datetime.now())
        self.assertEqual(task.activations, [])
        self.assertEqual(task.finish_requests, [""])

    def test_tiandi_close_waits_panren(self):
        from backend.core.legacy.Task.TianDiZhanChang import TianDiZhanChang
        task = self._task(TianDiZhanChang, {
            "执行结束后是否有叛忍": True,
            "执行结束后关闭模拟器和调度器": True,
        })
        task.on_complete(datetime.now())
        self.assertEqual(task.activations, [("叛忍来袭", {})])
        self.assertEqual(task.finish_requests, ["叛忍来袭"])

    def test_tiandi_close_disabled(self):
        from backend.core.legacy.Task.TianDiZhanChang import TianDiZhanChang
        task = self._task(TianDiZhanChang, {
            "执行结束后是否有叛忍": True,
            "执行结束后关闭模拟器和调度器": False,
        })
        task.on_complete(datetime.now())
        self.assertEqual(task.finish_requests, [])

    def test_yaosai_close_waits_panren(self):
        from backend.core.legacy.Task.YaoSaiZhengDuoZhan import YaoSaiZhengDuoZhan
        task = self._task(YaoSaiZhengDuoZhan, {
            "执行结束后是否有叛忍": True,
            "执行结束后关闭模拟器和调度器": True,
        })
        task._panren_delay = timedelta(minutes=30)
        task.on_complete(datetime.now())
        self.assertEqual(task.activations,
                         [("叛忍来袭", {"delay": timedelta(minutes=30)})])
        self.assertEqual(task.finish_requests, ["叛忍来袭"])


class ConfigParamTest(unittest.TestCase):
    def test_default_config_has_new_param(self):
        import json
        data = json.loads((ROOT / "src" / "DefaultConfig.json").read_text(
            encoding="utf-8"))
        for name in ("天地战场", "要塞争夺战"):
            params = data["任务"][name]["执行参数"]
            self.assertIn("执行结束后关闭模拟器和调度器", params)
            self.assertIs(params["执行结束后关闭模拟器和调度器"]["当前值"], False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
