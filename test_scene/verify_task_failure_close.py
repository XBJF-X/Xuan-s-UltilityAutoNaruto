# -*- coding: utf-8 -*-
"""v0.18 错误分级与「失败即关闭 + 总览条幅」回归（纯离线：无设备/无网络）。

覆盖：
1. `core/task_failure.classify`：任务级 / 框架级 / 渲染 / 不算错误 的完整矩阵；
2. `TaskFailureStore`：任务条累计、系统条覆盖、单条 dismiss、重新启用 clear、reset
   （持久化到 Config 的跨启动行为见 `verify_persisted_task_alerts.py`）；
3. `SchedulerService._handle_task_failure`：
   - 任务级 → 记录条幅、**不写 `是否启用`**、不排期；
   - 框架级 → 系统条幅 + 通知 + `request_stop`（不阻塞、不直接 stop）；
   - `_take_framework_stop_request` 消费后清空；
4. 调度过滤：`ScanLoop.plan` 跳过错关闭任务；`execute_task_now` 拒绝直调；
5. `ActivationManager.ensure_runnable` 拒绝被关闭任务；`toggle(True)` 清条幅；
6. 快照：`TaskStateStore.push_snapshot` 带 `alerts`；`stop()` 不清空、`start()` 保留
   历史条幅并重置本轮 active；
7. API：`GET task-failures` / `POST .../dismiss` 的调度器运行/离线 Config 回退；
8. 前端接线：`TaskAlertBanner.vue`、Dashboard 过滤 + 重启按钮、schedulerApi 端点。
"""
from _factories import bare_new
import asyncio
import logging
import sys
import threading
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.core import task_failure as tf  # noqa: E402
from backend.core.legacy.Exceptions import (  # noqa: E402
    ConfigInvalidError,
    ElementNotDefinedError,
    SceneUnrenderableError,
    StepFailedError,
    Stop,
    TaskCompleted,
    TaskError,
    TaskExecutionError,
    TimeOutDeadLineError,
    TimeOutMaxDurationError,
    TooEarlyToRun,
    TransitionFailedError,
)
from backend.core.scheduler.planner import TaskPlanner  # noqa: E402
from backend.services.scheduler.activation_manager import ActivationManager  # noqa: E402
from backend.services.scheduler.failure_store import (  # noqa: E402
    SYSTEM_KEY,
    TaskFailureStore,
)
from backend.services.scheduler.scan_loop import ScanLoop  # noqa: E402
from backend.services.scheduler.task_state_store import TaskStateStore  # noqa: E402
from backend.services.scheduler.task_queue import TaskQueue  # noqa: E402
from backend.services.scheduler_service import SchedulerService  # noqa: E402


def _logger(name="verify.task_failure"):
    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    return logger


class ClassifyTest(unittest.TestCase):
    def test_neutral_has_no_scope(self):
        for exc in (TaskCompleted("x"), TooEarlyToRun("x"),
                    TimeOutDeadLineError("x"), Stop("x")):
            with self.subTest(exc=type(exc).__name__):
                self.assertEqual(tf.classify(exc), (tf.SCOPE_NONE, "", ""))
                self.assertIsNone(tf.build_failure(exc))

    def test_task_scope_matrix(self):
        cases = [
            (StepFailedError("元素未定义"), tf.KIND_DATA),
            (ElementNotDefinedError("元素未定义"), tf.KIND_DATA),
            (ConfigInvalidError("请检查二级密码！"), tf.KIND_CONFIG),
            (TimeOutMaxDurationError("超时"), tf.KIND_TIMEOUT),
            (TaskExecutionError(ValueError("boom")), tf.KIND_TASK_CODE),
        ]
        for exc, kind in cases:
            with self.subTest(exc=type(exc).__name__):
                scope, got_kind, label = tf.classify(exc)
                self.assertEqual(scope, tf.SCOPE_TASK)
                self.assertEqual(got_kind, kind)
                self.assertTrue(label)
                self.assertTrue(tf.is_task_scope(scope))

    def test_framework_scope_matrix(self):
        for exc in (TransitionFailedError("无路径"), ValueError("boom"),
                    RuntimeError("boom"), TaskError("未知任务异常")):
            with self.subTest(exc=type(exc).__name__):
                scope, kind, label = tf.classify(exc)
                self.assertEqual(scope, tf.SCOPE_FRAMEWORK)
                self.assertIn(kind, (tf.KIND_TRANSITION, tf.KIND_UNKNOWN))
                self.assertTrue(label)
                self.assertFalse(tf.is_task_scope(scope))

    def test_render_scope(self):
        scope, kind, _ = tf.classify(SceneUnrenderableError("无字符"))
        self.assertEqual((scope, kind), (tf.SCOPE_RENDER, tf.KIND_RENDER))
        self.assertTrue(tf.is_task_scope(scope))

    def test_build_failure_fields(self):
        failure = tf.build_failure(StepFailedError("元素 [X] 未定义"), "a.py:12")
        self.assertEqual(failure["scope"], "task")
        self.assertEqual(failure["kind"], "data")
        self.assertIn("StepFailedError", failure["reason"])
        self.assertEqual(failure["detail"], "a.py:12")
        self.assertRegex(failure["at"], r"^\d{2}:\d{2}:\d{2}$")


class FailureStoreTest(unittest.TestCase):
    def setUp(self):
        self.store = TaskFailureStore(SimpleNamespace(logger=_logger()))

    def test_task_entry_accumulates(self):
        self.store.record_task("A", "data", "元素缺失", "第一次")
        entry = self.store.record_task("A", "data", "元素缺失", "第二次")
        self.assertEqual(entry["count"], 2)
        self.assertEqual(entry["reason"], "第二次")
        self.assertTrue(self.store.is_failed("A"))
        self.assertFalse(self.store.is_failed("B"))

    def test_system_entry_single_row(self):
        self.store.record_system("transition", "跳转失败", "无路径")
        entry = self.store.record_system("transition", "跳转失败", "仍无路径")
        self.assertEqual(entry["count"], 2)
        alerts = self.store.snapshot()
        self.assertEqual(len(alerts), 1, "框架级条目同配置只保留一条")
        self.assertEqual(alerts[0]["key"], SYSTEM_KEY)

    def test_dismiss_and_clear(self):
        self.store.record_task("A", "data", "元素缺失", "x")
        self.store.record_system("transition", "跳转失败", "y")
        self.assertTrue(self.store.dismiss("A"))
        self.assertFalse(self.store.is_failed("A"))
        self.assertTrue(self.store.dismiss(SYSTEM_KEY))
        self.assertEqual(self.store.snapshot(), [])
        self.assertFalse(self.store.dismiss("不存在"))

        self.store.record_task("A", "data", "元素缺失", "x")
        self.assertTrue(self.store.clear("A"))
        self.assertFalse(self.store.is_failed("A"))

    def test_reset_clears_all(self):
        self.store.record_task("A", "data", "元素缺失", "x")
        self.store.record_system("transition", "跳转失败", "y")
        self.store.reset()
        self.assertEqual(self.store.snapshot(), [])

    def test_snapshot_system_first(self):
        self.store.record_task("A", "data", "元素缺失", "x")
        self.store.record_system("transition", "跳转失败", "y")
        alerts = self.store.snapshot()
        self.assertEqual(alerts[0]["scope"], "system")
        self.assertEqual(alerts[1]["scope"], "task")


def _make_scheduler_service():
    """最小 SchedulerService：只装配错误处置路径需要的属性。"""
    svc = bare_new(SchedulerService)
    svc.logger = _logger("verify.sched")
    svc.config = SimpleNamespace(config_type="持久")
    svc.run_once = False
    svc._lock = threading.Lock()
    svc._framework_stop_reason = ""
    svc.notifications = []
    svc._notify_user = lambda title, message: svc.notifications.append((title, message))
    svc.snapshots = []
    svc._push_snapshot = lambda: svc.snapshots.append(True)
    return svc


def _make_task(name="编号任务", failure=None):
    return SimpleNamespace(task_name=name, last_failure=failure, force_execute_now=False)


class SchedulerFailureTest(unittest.TestCase):
    def setUp(self):
        self.svc = _make_scheduler_service()

    def test_task_failure_records_without_disk_write(self):
        failure = tf.build_failure(StepFailedError("元素 [确定] 未定义"))
        task = _make_task(failure=failure)
        self.svc._handle_task_failure(task)
        alerts = self.svc.task_failure_store.snapshot()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["scope"], "task")
        self.assertEqual(alerts[0]["task_name"], "编号任务")
        self.assertTrue(self.svc.task_failure_store.is_failed("编号任务"))
        self.assertIsNone(getattr(task, "is_activated", None),
                          "关闭是内存标记，不应改任务/配置的启用状态")
        self.assertEqual(self.svc._take_framework_stop_request(), "",
                         "任务级失败不得请求停止调度器")

    def test_task_failure_preset_keeps_saved_queue(self):
        """预设队列改造：失败不删保存队列；本轮由 PresetRunner 关闭任务名并跳过后续同名。"""
        self.svc.run_once = True
        self.svc._preset_runner_instance = SimpleNamespace(
            pending_tasks=["A", "编号任务"], failed_names=set())
        failure = tf.build_failure(StepFailedError("x"))
        self.svc._handle_task_failure(_make_task(failure=failure))
        self.assertEqual(self.svc.preset_runner.pending_tasks,
                         ["A", "编号任务"],
                         "失败不直接从保存/当前队列删除；下一轮仍会重试")
        alerts = self.svc.task_failure_store.snapshot()
        self.assertEqual(alerts[0]["scope"], "task")
        self.assertEqual(alerts[0]["task_name"], "编号任务")

    def test_framework_failure_requests_stop_and_notifies(self):
        failure = tf.build_failure(TransitionFailedError("无 忍界指引 → 丰饶之间 的路径"))
        self.svc._handle_task_failure(_make_task(failure=failure))
        alerts = self.svc.task_failure_store.snapshot()
        self.assertEqual(alerts[0]["scope"], "system")
        self.assertIn("框架级错误", self.svc._take_framework_stop_request())
        self.assertEqual(len(self.svc.notifications), 1)
        self.assertIn("停止调度器", self.svc.notifications[0][0])
        self.assertEqual(self.svc._take_framework_stop_request(), "",
                         "停止请求只消费一次")

    def test_no_failure_is_noop(self):
        task = _make_task(failure=None)
        self.svc._handle_task_failure(task)
        self.assertEqual(self.svc.task_failure_store.snapshot(), [])
        self.assertEqual(self.svc._take_framework_stop_request(), "")

    def test_dismiss_updates_snapshot(self):
        failure = tf.build_failure(StepFailedError("x"))
        self.svc._handle_task_failure(_make_task(failure=failure))
        result = self.svc.dismiss_task_failure("编号任务")
        self.assertTrue(result["ok"])
        self.assertEqual(result["alerts"], [])
        self.assertTrue(self.svc.snapshots, "dismiss 后必须推送快照")


class ScanFilterTest(unittest.TestCase):
    def _make_scan_service(self, failed_names=()):
        store = TaskFailureStore(SimpleNamespace(logger=_logger()))
        for name in failed_names:
            store.record_task(name, "data", "元素缺失", "x")

        class _Task:
            def __init__(self, name):
                self.task_name = name
                self.current_status = 2
                self.is_activated = True
                self.next_execute_time = datetime(2020, 1, 1)
                self.force_execute_now = False
                self.base_priority = 0
                self.click_priority = 0

            def __lt__(self, other):
                return self.task_name < other.task_name

        class _Queue(TaskQueue):
            def __init__(self, tasks):
                super().__init__()
                for task in tasks:
                    self.enqueue(task)

        tasks = [_Task("A"), _Task("B")]
        svc = SimpleNamespace(
            logger=_logger("verify.scan"),
            task_queue=_Queue(tasks),
            planner=TaskPlanner(),
            task_failure_store=store,
        )
        return svc, tasks

    def test_plan_skips_failed_task(self):
        svc, _tasks = self._make_scan_service(failed_names=("A",))
        loop = ScanLoop(svc)
        commands = loop.plan(datetime(2026, 1, 1))
        started = [cmd[1].task_name for cmd in commands if cmd[0] in ("mark_ready", "start")]
        self.assertNotIn("A", started, "本次已关闭的任务不得被扫描执行")
        self.assertIn("B", started, "其它任务不受影响")

    def test_plan_runs_normal_task(self):
        svc, _tasks = self._make_scan_service()
        loop = ScanLoop(svc)
        commands = loop.plan(datetime(2026, 1, 1))
        started = [cmd[1].task_name for cmd in commands if cmd[0] in ("mark_ready", "start")]
        self.assertEqual(set(started), {"A", "B"})


class ActivationGuardTest(unittest.TestCase):
    def _make_service(self, store):
        svc = SimpleNamespace(
            logger=_logger("verify.activation"),
            config=SimpleNamespace(
                get_task_base_config=lambda name, key, default=None: False,
                set_task_base_config=lambda *a: None,
                config_type="持久",
            ),
            task_failure_store=store,
            task_queue=SimpleNamespace(get_task=lambda name: None),
            on_task_state_change=None,
            _update_task_status=lambda *a: True,
            _sync_task_state=lambda *a: None,
            _push_snapshot=lambda: None,
        )
        return svc

    def test_ensure_runnable_rejects_failed_task(self):
        store = TaskFailureStore(SimpleNamespace(logger=_logger()))
        store.record_task("A", "data", "元素缺失", "x")
        manager = ActivationManager(self._make_service(store))
        self.assertFalse(manager.ensure_runnable("A"))
        self.assertEqual(manager.temp_activated_tasks, {},
                         "被拒绝时不得登记临时启用")

    def test_toggle_true_clears_alert(self):
        store = TaskFailureStore(SimpleNamespace(logger=_logger()))
        store.record_task("A", "data", "元素缺失", "x")
        service = self._make_service(store)
        manager = ActivationManager(service)
        manager.toggle("A", True)
        self.assertFalse(store.is_failed("A"), "用户重新启用应清掉条幅")


class ManualExecuteClearsFailureTest(unittest.TestCase):
    """用户 2026-12-08：任务失败排查后，本次运行内手动执行应清除失败关闭状态。"""

    def _service(self, store):
        from backend.services.scheduler_service import SOURCE_ACTIVATION, SOURCE_MANUAL

        task = SimpleNamespace(task_name="购买体力", is_activated=True,
                               force_execute_now=False)
        task.schedule_execute_now = lambda: (True, datetime.now())
        svc = SchedulerService.__new__(SchedulerService)
        svc.logger = _logger("verify.manual_execute")
        svc.task_queue = SimpleNamespace(get_task=lambda name: task)
        # task_failure_store 是只读 property（惰性 _collaborator），这里直接塞实例
        svc._task_failure_store_instance = store
        svc._reject_manual_execute_outside_window = lambda task: None
        svc._ensure_task_runnable = lambda name: None
        svc._sync_task_state = lambda task: None
        svc._push_snapshot = lambda: None
        return svc, task, SOURCE_MANUAL, SOURCE_ACTIVATION

    def test_manual_execute_clears_task_failure_and_runs(self):
        store = TaskFailureStore(SimpleNamespace(logger=_logger()))
        store.record_task("购买体力", "data", "元素缺失", "x")
        svc, task, manual, _activation = self._service(store)
        result = svc.execute_task_now("购买体力", source=manual)
        self.assertTrue(result["ok"], "手动执行必须重新尝试，而不是被失败标记挡住")
        self.assertFalse(store.is_failed("购买体力"), "手动执行应清除本次运行的失败状态")
        self.assertTrue(task.force_execute_now, "应设置立即执行标记")

    def test_automatic_activation_still_respects_closed_task(self):
        store = TaskFailureStore(SimpleNamespace(logger=_logger()))
        store.record_task("购买体力", "data", "元素缺失", "x")
        svc, _task, _manual, activation = self._service(store)
        result = svc.execute_task_now("购买体力", source=activation)
        self.assertFalse(result["ok"], "自动激活不能绕过本次运行的失败关闭")
        self.assertTrue(store.is_failed("购买体力"))


class SnapshotAlertsTest(unittest.TestCase):
    def test_push_snapshot_contains_alerts(self):
        store = TaskFailureStore(SimpleNamespace(logger=_logger()))
        store.record_system("transition", "跳转失败", "无路径")
        received = []
        svc = SimpleNamespace(
            logger=_logger("verify.state"),
            task_failure_store=store,
            on_snapshot=received.append,
            on_task_state_change=None,
            on_status_change=None,
        )
        state = TaskStateStore(svc)
        state.push_snapshot()
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["alerts"][0]["scope"], "system")
        self.assertEqual(received[0]["tasks"], [])

    def test_snapshot_survives_stop(self):
        """框架级错误后调度器已停：条幅必须仍然推得出去（stop 不清空）。"""
        store = TaskFailureStore(SimpleNamespace(logger=_logger()))
        store.record_system("transition", "跳转失败", "无路径")
        received = []
        svc = SimpleNamespace(
            logger=_logger("verify.state"),
            task_failure_store=store,
            on_snapshot=received.append,
            on_task_state_change=None,
            on_status_change=None,
        )
        state = TaskStateStore(svc)
        state.state.mark_not_running()
        state.reset_tasks()
        state.push_snapshot()
        self.assertEqual(len(received[0]["alerts"]), 1,
                         "stop 后条幅仍要保留，用户才知道为什么停了")


class ApiTest(unittest.TestCase):
    @staticmethod
    def _saved_cfg(records=None):
        class _Cfg:
            def __init__(self, items):
                self.setting_dics = {"任务错误记录": list(items or [])}
                self.saved = 0

            def get_config(self, key, default=None):
                return self.setting_dics.get(key, default)

            def save_config_to_file(self):
                self.saved += 1
                return True

        return _Cfg(records)

    def test_get_failures_without_scheduler_reads_config(self):
        import backend.api.scheduler as api
        cfg = self._saved_cfg([{
            "scope": "task", "task_name": "A", "label": "元素缺失",
            "reason": "缺少元素", "count": 2,
        }])
        with mock.patch.object(api, "peek_scheduler", return_value=None), \
                mock.patch.object(api, "_config_service",
                                  SimpleNamespace(get_config=lambda _cid: cfg)):
            result = asyncio.run(api.get_task_failures("Config_1"))
        self.assertEqual(result["alerts"][0]["task_name"], "A")
        self.assertFalse(result["alerts"][0]["active"],
                         "调度器未运行时读取的历史条幅应标记 active=False")
        self.assertEqual(result["alerts"][0]["count"], 2)

    def test_get_failures_without_scheduler_missing_config(self):
        import backend.api.scheduler as api
        with mock.patch.object(api, "peek_scheduler", return_value=None), \
                mock.patch.object(api, "_config_service",
                                  SimpleNamespace(get_config=lambda _cid: None)):
            result = asyncio.run(api.get_task_failures("Config_1"))
        self.assertEqual(result, {"ok": True, "alerts": []})

    def test_get_failures_passes_alerts(self):
        import backend.api.scheduler as api
        fake = SimpleNamespace(task_failures=lambda: [{"scope": "task", "task_name": "A"}])
        with mock.patch.object(api, "peek_scheduler", return_value=fake):
            result = asyncio.run(api.get_task_failures("Config_1"))
        self.assertEqual(result["alerts"][0]["task_name"], "A")

    def test_dismiss_missing_scheduler_and_config_404(self):
        import backend.api.scheduler as api
        from fastapi import HTTPException
        with mock.patch.object(api, "peek_scheduler", return_value=None), \
                mock.patch.object(api, "_config_service",
                                  SimpleNamespace(get_config=lambda _cid: None)):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(api.dismiss_task_failure("Config_1", "A"))
        self.assertEqual(ctx.exception.status_code, 404)

    def test_dismiss_offline_removes_saved_alert(self):
        import backend.api.scheduler as api
        cfg = self._saved_cfg([
            {"scope": "task", "task_name": "A", "label": "元素缺失"},
            {"scope": "task", "task_name": "B", "label": "配置不可用"},
        ])
        with mock.patch.object(api, "peek_scheduler", return_value=None), \
                mock.patch.object(api, "_config_service",
                                  SimpleNamespace(get_config=lambda _cid: cfg)):
            result = asyncio.run(api.dismiss_task_failure("Config_1", "A"))
        self.assertTrue(result["ok"])
        self.assertEqual([a["task_name"] for a in result["alerts"]], ["B"])
        self.assertEqual(cfg.saved, 1, "离线关闭必须写回 Config")

    def test_dismiss_delegates(self):
        import backend.api.scheduler as api
        fake = SimpleNamespace(dismiss_task_failure=lambda key: {"ok": True, "key": key})
        with mock.patch.object(api, "peek_scheduler", return_value=fake):
            result = asyncio.run(api.dismiss_task_failure("Config_1", "编号任务"))
        self.assertEqual(result, {"ok": True, "key": "编号任务"})


class SourceGuardTest(unittest.TestCase):
    """关键接线用源码断言防回退（避免测试桩把行为改回去）。"""

    def test_no_cooldown_retry_in_base_task(self):
        src = (_PROJECT_ROOT / "backend/core/legacy/Task/BaseTask.py").read_text(encoding="utf-8")
        for removed in ("error_retry_delay", "_describe_retry", "on_stuck",
                        "schedule_next_on_stuck", "冷却重试="):
            self.assertNotIn(removed, src, f"v0.18 已取消冷却重试：{removed}")

    def test_start_begins_new_run_and_keeps_history(self):
        src = (_PROJECT_ROOT / "backend/services/scheduler_service.py").read_text(encoding="utf-8")
        start_src = src.split("def start(self) -> bool:", 1)[1].split("def stop(", 1)[0]
        self.assertIn("task_failure_store.begin_run()", start_src,
                      "调度器 start 应重载历史条幅为 active=False，而不是清空历史")
        self.assertNotIn("task_failure_store.reset()", start_src)

    def test_success_outcome_clears_history_wiring(self):
        base_src = (_PROJECT_ROOT / "backend/core/legacy/Task/BaseTask.py").read_text(
            encoding="utf-8")
        self.assertIn('last_execute_outcome = str(reason or "")', base_src,
                      "BaseTask 必须在回调和汇总前记录本轮显式结果")
        sched_src = (_PROJECT_ROOT / "backend/services/scheduler_service.py").read_text(
            encoding="utf-8")
        self.assertIn("last_execute_outcome", sched_src)
        self.assertIn("清除该任务的历史错误条幅", sched_src)

    def test_scan_consumes_framework_stop(self):
        src = (_PROJECT_ROOT / "backend/services/scheduler/scan_loop.py").read_text(encoding="utf-8")
        self.assertIn("_take_framework_stop_request", src,
                      "框架级错误必须由扫描线程消费后 stop()")

    def test_frontend_wiring(self):
        dashboard = (_PROJECT_ROOT / "frontend/src/views/Dashboard.vue").read_text(encoding="utf-8")
        banner = (_PROJECT_ROOT / "frontend/src/components/TaskAlertBanner.vue").read_text(encoding="utf-8")
        api_ts = (_PROJECT_ROOT / "frontend/src/api/endpoints/scheduler.ts").read_text(encoding="utf-8")
        self.assertIn("TaskAlertBanner", dashboard)
        self.assertIn("failedNames", dashboard, "已关闭任务必须从列表隐藏")
        self.assertIn("restartScheduler", dashboard, "系统条幅需要重启调度器按钮")
        self.assertIn("重启调度器", banner)
        self.assertIn("dismissTaskFailure", api_ts)
        self.assertIn("getTaskFailures", api_ts)



# v18：frontend/ 已停止跟踪（Qt-only，安装包不携带）；本地没有该目录时跳过旧前端接线用例
_FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
if not _FRONTEND_DIR.is_dir():
    import inspect as _inspect_skip
    import unittest as _unittest_skip
    for _name, _obj in list(globals().items()):
        if not (isinstance(_obj, type) and issubclass(_obj, _unittest_skip.TestCase)):
            continue
        try:
            _source = _inspect_skip.getsource(_obj).lower()
        except (OSError, TypeError):
            _source = ""
        if "frontend" in _source:
            globals()[_name] = _unittest_skip.skipUnless(
                False, "frontend/ 已停止跟踪（v18 Qt-only）")(_obj)

if __name__ == "__main__":
    unittest.main(verbosity=2)
