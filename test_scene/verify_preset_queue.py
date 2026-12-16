# -*- coding: utf-8 -*-
"""任务预设队列（2026-12-16 改造）回归：配置迁移、队列读写、运行时计划、
运行中实时编辑、失败语义、窗口校验、禁用跨任务互动/立即执行/时间写入。

不触生产配置/任务计划；全部用临时目录 + 离线替身。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from unittest import mock

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_TMP_ROOT = tempfile.mkdtemp(prefix="xuan_preset_queue_")
for _k, _sub in (("XUAN_LOG_ROOT", "log"), ("XUAN_SCREENSHOTS_ROOT", "shots"),
                 ("XUAN_STATE_DIR", "state"), ("XUAN_CACHE_DIR", "cache")):
    os.environ.setdefault(_k, os.path.join(_TMP_ROOT, _sub))
os.environ.setdefault("XUAN_TEST_ISOLATION", "1")

from _factories import bare_new  # noqa: E402
from backend.core.config_model import Config  # noqa: E402
from backend.core.config_schema import CONFIG_FIELDS, validate_config_setting  # noqa: E402
from backend.core.legacy.Task.BaseTask import BaseTask  # noqa: E402
from backend.core.task_state import TaskStatus  # noqa: E402
from backend.services.config_service import ConfigService  # noqa: E402
from backend.services.scheduler.failure_store import TaskFailureStore  # noqa: E402
from backend.services.scheduler.preset_runner import (  # noqa: E402
    ENTRY_DONE, ENTRY_FAILED, ENTRY_RUNNING, ENTRY_SKIPPED, ENTRY_WAITING,
    PresetRunner,
)
from backend.services.scheduler.scan_loop import ScanLoop  # noqa: E402
from backend.services.scheduler_service import SchedulerService  # noqa: E402
from backend.utils import get_real_path  # noqa: E402


def _logger(name="verify.preset_queue"):
    logger = logging.getLogger(name)
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    return logger


def _tmpdir(case: unittest.TestCase) -> Path:
    td = tempfile.TemporaryDirectory(prefix="xuan_pq_")
    case.addCleanup(td.cleanup)
    return Path(td.name)


def _write_cfg(path: Path, *, config_type="临时", queue=None, old_order=None,
               tasks=None) -> None:
    payload = {
        "配置文件版本": "V3",
        "用户名": "预设测试",
        "配置类型": config_type,
        "任务": tasks or {
            "任务A": {"是否启用": True, "基础优先级": 5, "类型": 0,
                      "执行参数": {}, "执行进度": {}, "下次执行时间": 123},
            "任务B": {"是否启用": True, "基础优先级": 1, "类型": 0,
                      "执行参数": {}, "执行进度": {}, "下次执行时间": 456},
            "任务C": {"是否启用": False, "基础优先级": 3, "类型": 0,
                      "执行参数": {}, "执行进度": {}, "下次执行时间": 789},
        },
    }
    if queue is not None:
        payload["任务预设队列"] = list(queue)
    if old_order is not None:
        payload["任务执行顺序"] = list(old_order)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _load_config(case: unittest.TestCase, **kwargs) -> tuple[Config, Path]:
    tmp = _tmpdir(case)
    path = tmp / "Config_9.json"
    _write_cfg(path, **kwargs)
    cfg = Config(_logger(), path)
    # 测试任务名不在 DefaultConfig 任务表中：直接注入内存任务表
    raw = json.loads(path.read_text(encoding="utf-8"))
    cfg.tasks = raw.get("任务", {})
    return cfg, path


def _service(cfg) -> SimpleNamespace:
    return SimpleNamespace(config=cfg, logger=_logger("verify.pq.svc"),
                           run_once=True, running=True)


class SchemaAndMigrationTest(unittest.TestCase):
    def test_default_config_has_queue_not_old_order(self):
        default = json.loads((Path(_PROJECT_ROOT) / "src" / "DefaultConfig.json")
                             .read_text(encoding="utf-8"))
        self.assertIn("任务预设队列", default)
        self.assertEqual(default["任务预设队列"], [])
        self.assertNotIn("任务执行顺序", default)
        for name in ("一乐外卖", "天地战场", "要塞争夺战", "叛忍来袭", "赛季胜场"):
            self.assertIn(name, default["任务"], f"{name} 属于有窗口约束的特殊任务")

    def test_schema_read_only_and_generic_setting_rejected(self):
        fields = {f.key: f for f in CONFIG_FIELDS}
        self.assertIn("任务预设队列", fields)
        self.assertFalse(fields["任务预设队列"].writable)
        self.assertNotIn("任务执行顺序", fields)
        with self.assertRaises(ValueError):
            validate_config_setting("任务预设队列", ["任务A"])
        with self.assertRaises(ValueError):
            validate_config_setting("任务执行顺序", ["任务A"])

    def test_old_order_and_enabled_migrated_to_queue(self):
        cfg, path = _load_config(self, old_order=["任务A"])
        self.assertEqual(cfg.get_config("任务预设队列"), ["任务A", "任务B"],
                         "旧顺序中启用的 A 优先，其余启用的 B 按优先级补末尾；禁用的 C 不进队列")
        disk = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(disk["任务预设队列"], ["任务A", "任务B"])
        self.assertNotIn("任务执行顺序", disk)
        self.assertTrue((path.parent / (path.name + ".bak")).exists(),
                        "迁移写回前必须保留 .bak")

    def test_existing_empty_queue_is_not_overwritten(self):
        cfg, _path = _load_config(self, old_order=["任务A"], queue=[])
        self.assertEqual(cfg.get_config("任务预设队列"), [],
                         "显式空队列是用户选择，不得再按旧启用状态补回")

    def test_duplicates_preserved_on_load(self):
        cfg, _path = _load_config(self, queue=["任务A", "任务A", "任务C"])
        self.assertEqual(cfg.get_config("任务预设队列"),
                         ["任务A", "任务A", "任务C"])


class PresetQueueServiceTest(unittest.TestCase):
    def setUp(self):
        self.dir = _tmpdir(self)
        self.svc = ConfigService(config_dir=str(self.dir / "config"))
        # 清掉默认环境可能带来的单例副作用；只使用本临时目录
        self.cid = self.svc.create_config("队列测试", "临时")

    def test_create_temp_has_empty_queue_and_no_old_order(self):
        cfg = self.svc.get_config(self.cid)
        self.assertEqual(cfg.get_config("任务预设队列"), [])
        self.assertNotIn("任务执行顺序", cfg.setting_dics)
        data = self.svc.get_config_full(self.cid)
        self.assertEqual(data["preset_queue"], [])

    def test_write_preserves_duplicates_and_disabled_tasks(self):
        cfg = self.svc.get_config(self.cid)
        names = list(cfg.tasks.keys())
        queue = [names[0], names[0], names[1]]
        self.assertTrue(self.svc.set_preset_queue(self.cid, queue))
        self.assertEqual(self.svc.get_preset_queue(self.cid), queue)
        disk = json.loads(Path(cfg.config_path).read_text(encoding="utf-8"))
        self.assertEqual(disk["任务预设队列"], queue)
        self.assertEqual(self.svc.get_config_full(self.cid)["preset_queue"], queue)
        summaries = {item["id"]: item for item in self.svc.list_configs()}
        self.assertEqual(summaries[self.cid]["preset_queue_count"], 3)

    def test_unknown_or_non_string_rejected(self):
        with self.assertRaises(ValueError):
            self.svc.set_preset_queue(self.cid, ["不存在的任务"])
        with self.assertRaises(ValueError):
            self.svc.set_preset_queue(self.cid, [1])  # type: ignore[list-item]
        self.assertEqual(self.svc.get_preset_queue(self.cid), [])

    def test_persistent_config_cannot_write_queue(self):
        cid = self.svc.create_config("账号测试", "持久")
        with self.assertRaises(ValueError):
            self.svc.set_preset_queue(cid, ["任务A"])
        with self.assertRaises(ValueError):
            self.svc.validate_preset_queue(self.svc.get_config(cid), "x")  # type: ignore[arg-type]

    def test_generic_setting_rejects_queue(self):
        self.assertFalse(self.svc.set_config_value(self.cid, "任务预设队列", ["任务A"]))

    def test_save_failure_rolls_back_memory(self):
        cfg = self.svc.get_config(self.cid)
        before = self.svc.get_preset_queue(self.cid)
        task_name = next(iter(cfg.tasks))
        with mock.patch.object(cfg, "save_config_to_file", return_value=False):
            self.assertFalse(self.svc.set_preset_queue(self.cid, [task_name]))
        self.assertEqual(self.svc.get_preset_queue(self.cid), before,
                         "写盘失败必须回滚内存队列")

    def test_duplicate_config_copies_queue(self):
        names = list(self.svc.get_config(self.cid).tasks.keys())
        queue = [names[0], names[0], names[2]]
        self.svc.set_preset_queue(self.cid, queue)
        new_id = self.svc.duplicate_config(self.cid)
        self.assertTrue(new_id)
        self.assertEqual(self.svc.get_preset_queue(new_id), queue)


class PresetRunnerTest(unittest.TestCase):
    def _runner(self, queue=None) -> tuple[PresetRunner, Config, SimpleNamespace]:
        if queue is None:
            queue = ["任务B", "任务A", "任务B"]
        cfg, _path = _load_config(self, queue=queue)
        svc = _service(cfg)
        runner = PresetRunner(svc)
        return runner, cfg, svc

    def test_init_uses_only_queue_order_with_duplicates(self):
        runner, _cfg, _svc = self._runner(["任务B", "任务A", "任务B", "任务C"])
        runner.init_pending()
        self.assertEqual(runner.pending_tasks,
                         ["任务B", "任务A", "任务B", "任务C"])
        self.assertEqual(runner.preset_total, 4)
        self.assertEqual([e["status"] for e in runner.entries],
                         [ENTRY_WAITING] * 4)

    def test_empty_queue_is_empty_plan(self):
        runner, _cfg, _svc = self._runner([])
        runner.init_pending()
        self.assertFalse(runner.has_pending())
        self.assertEqual(runner.snapshot()["progress"]["total"], 0)

    def test_on_task_finished_marks_failure_and_blocks_name(self):
        runner, _cfg, _svc = self._runner(["任务A", "任务B", "任务A"])
        runner.init_pending()
        task_a = SimpleNamespace(task_name="任务A", last_failure=None, failed=False,
                                 status=TaskStatus.RUNNING)
        entry0 = runner.next_waiting_entry()
        runner.mark_running(entry0)
        task_a.last_failure = {"scope": "task", "label": "元素缺失",
                               "reason": "StepFailedError: boom"}
        task_a.failed = True
        task_a.status = TaskStatus.FAILED
        runner.on_task_finished(task_a)
        self.assertEqual(entry0["status"], ENTRY_FAILED)
        self.assertEqual(entry0["label"], "元素缺失")
        self.assertIn("boom", entry0["error"])
        self.assertTrue(runner.is_name_failed("任务A"))
        # 后续同名条目在本轮被跳过
        entry2 = runner.entries[2]
        runner.mark_skipped(entry2, "同名任务本轮已失败关闭")
        self.assertEqual(entry2["status"], ENTRY_SKIPPED)
        # 进度：总 3，失败 1，跳过 1，剩余等待 1
        progress = runner.snapshot()["progress"]
        self.assertEqual((progress["total"], progress["failed"],
                          progress["skipped"], progress["waiting"]),
                         (3, 1, 1, 1))
        # 保存队列不因失败变化
        self.assertEqual(runner.saved_queue, ["任务A", "任务B", "任务A"])

    def test_on_task_finished_done(self):
        runner, _cfg, _svc = self._runner(["任务A", "任务B"])
        runner.init_pending()
        entry = runner.next_waiting_entry()
        runner.mark_running(entry)
        runner.on_task_finished(SimpleNamespace(task_name="任务A", last_failure=None,
                                                failed=False,
                                                status=TaskStatus.WAITING))
        self.assertEqual(entry["status"], ENTRY_DONE)
        self.assertEqual(runner.snapshot()["progress"]["completed"], 1)

    def test_live_edit_pending_suffix_and_insert_after_current(self):
        runner, cfg, _svc = self._runner(["任务A", "任务B", "任务C", "任务A"])
        runner.init_pending()
        # A 执行中：前缀（A 当前）+ B/C/A 待执行
        a_entry = runner.next_waiting_entry()
        runner.mark_running(a_entry)
        # 只调整待执行段：B,C,A -> A,C,B，前置当前 A 不变
        status, _ = runner.apply_queue(["任务A", "任务A", "任务C", "任务B"])
        self.assertEqual(status, "ok")
        self.assertEqual([e["name"] for e in runner.entries],
                         ["任务A", "任务A", "任务C", "任务B"])
        self.assertEqual(runner.entries[0]["status"], ENTRY_RUNNING)
        self.assertTrue(all(e["status"] == ENTRY_WAITING
                            for e in runner.entries[1:]))
        self.assertEqual(cfg.get_config("任务预设队列"),
                         ["任务A", "任务A", "任务C", "任务B"])
        self.assertEqual(runner.snapshot()["progress"]["current_index"], 0)
        # 当前之后插入新任务
        status, _ = runner.apply_queue(["任务A", "任务D", "任务A", "任务C", "任务B"])
        self.assertEqual(status, "ok")
        self.assertEqual([e["name"] for e in runner.entries],
                         ["任务A", "任务D", "任务A", "任务C", "任务B"])

    def test_live_edit_rejects_prefix_change(self):
        runner, cfg, _svc = self._runner(["任务A", "任务B", "任务C"])
        runner.init_pending()
        runner.mark_running(runner.next_waiting_entry())
        before = cfg.get_config("任务预设队列")
        status, _ = runner.apply_queue(["任务B", "任务A", "任务C"])
        self.assertEqual(status, "conflict")
        self.assertEqual(cfg.get_config("任务预设队列"), before)
        self.assertEqual([e["name"] for e in runner.entries],
                         ["任务A", "任务B", "任务C"])

    def test_live_edit_remove_pending_and_save_failure_rollback(self):
        runner, cfg, _svc = self._runner(["任务A", "任务B", "任务C"])
        runner.init_pending()
        runner.mark_running(runner.next_waiting_entry())
        status, _ = runner.apply_queue(["任务A", "任务C"])
        self.assertEqual(status, "ok")
        self.assertEqual([e["name"] for e in runner.entries],
                         ["任务A", "任务C"])
        with mock.patch.object(cfg, "save_config_to_file", return_value=False):
            status, _ = runner.apply_queue(["任务A", "任务B"])
        self.assertEqual(status, "save_failed")
        self.assertEqual([e["name"] for e in runner.entries],
                         ["任务A", "任务C"], "保存失败不得改动运行时计划")
        self.assertEqual(cfg.get_config("任务预设队列"), ["任务A", "任务C"])

    def test_reset_progress_does_not_touch_next_time(self):
        default = json.loads((Path(_PROJECT_ROOT) / "src" / "DefaultConfig.json")
                             .read_text(encoding="utf-8"))
        candidate = next((name for name, info in default["任务"].items()
                          if info.get("执行进度")), None)
        self.assertIsNotNone(candidate, "DefaultConfig 至少有一个带执行进度的任务")
        runner, cfg, _svc = self._runner([candidate])
        progress_key = next(iter(default["任务"][candidate]["执行进度"]))
        default_progress = cfg.tasks[candidate]["执行进度"][progress_key]
        cfg.tasks[candidate]["执行进度"][progress_key] = "dirty"
        cfg.tasks[candidate]["下次执行时间"] = 777
        other = "每日分享" if candidate != "每日分享" else "金币招财"
        cfg.tasks[other]["下次执行时间"] = 888
        runner.reset_progress()
        self.assertEqual(cfg.tasks[candidate]["下次执行时间"], 777,
                         "预设模式不写/不重置下次执行时间")
        self.assertEqual(cfg.tasks[other]["下次执行时间"], 888)
        self.assertEqual(cfg.tasks[candidate]["执行进度"][progress_key],
                         default_progress, "执行进度重置为默认值")


# ---------------------------------------------------------------- 扫描/失败/窗口
class _FakeTask:
    def __init__(self, name: str, *, window=(True, ""), enabled=True):
        self.task_name = name
        self.status = TaskStatus.WAITING
        self.last_failure = None
        self.force_execute_now = True
        self.ignore_time_window = False
        self.enabled = enabled
        self.window = window
        self.started = 0
        self.failed_calls = 0
        self.tz_info = None

    @property
    def failed(self) -> bool:
        return self.status is TaskStatus.FAILED

    def mark_failed(self, failure=None, error=""):
        self.status = TaskStatus.FAILED
        self.last_failure = dict(failure or {})
        self.failed_calls += 1

    def probe_execute_window(self, now=None):
        return self.window

    def run(self):
        self.started += 1

    def __lt__(self, other):
        return self.task_name < other.task_name


class _FakeQueue:
    def __init__(self, tasks):
        self.tasks = {t.task_name: t for t in tasks}

    def get_task(self, name):
        return self.tasks.get(name)

    def get_tasks_by_status(self, status):
        return [t for t in self.tasks.values() if int(t.status) == int(status)]


class _FakeExecutor:
    def __init__(self):
        self.started = []

    def start_task(self, task):
        self.started.append(task.task_name)


def _make_scan_service(queue_names, task_specs):
    """装配一个最小「扫描循环 + 失败处置」服务替身（绑定真实方法）。"""
    tasks = [_FakeTask(name, **task_specs.get(name, {})) for name in task_specs]
    store = TaskFailureStore(SimpleNamespace(logger=_logger("verify.pq.store")))
    stopped = []
    svc = SimpleNamespace(
        logger=_logger("verify.pq.scan"), config=SimpleNamespace(config_type="临时"),
        run_once=True, running=True,
        task_queue=_FakeQueue(tasks),
        task_failure_store=store,
        executor=_FakeExecutor(),
        on_task_state_change=None,
        snapshots=[],
        stop_events=[],
        stop_calls=[],
        _push_snapshot=lambda: svc.snapshots.append(True),
        _system_sample=lambda tag: None,
        _sync_task_state=lambda task: None,
        _mark_active_again=lambda: None,
        _notify_preset_finished=lambda: svc.stop_events.append("finished"),
        stop=lambda **kw: (svc.stop_calls.append(kw),
                           svc.stop_events.append("stopped")),
    )
    svc.preset_runner = PresetRunner(svc)
    svc.preset_runner.pending_tasks = list(queue_names)
    svc.preset_runner.saved_queue = list(queue_names)

    def _update_status(name, status):
        task = svc.task_queue.get_task(name)
        if task is None:
            return False
        task.status = TaskStatus.from_value(status)
        if task.status is not TaskStatus.FAILED:
            task.last_failure = None
        return True

    svc._update_task_status = _update_status
    svc._close_failed_task = types.MethodType(SchedulerService._close_failed_task, svc)
    svc.fail_preset_entry = types.MethodType(SchedulerService.fail_preset_entry, svc)
    svc._handle_task_failure = types.MethodType(SchedulerService._handle_task_failure, svc)
    svc._on_task_finish_request = types.MethodType(
        SchedulerService._on_task_finish_request, svc)
    svc._take_framework_stop_request = lambda: ""
    svc.request_stop = lambda reason: svc.stop_calls.append(("request_stop", reason))
    return svc, tasks


def _finish_task(svc, task, *, failure=None):
    """模拟任务完成回调里与预设计划相关的部分。"""
    if failure:
        task.status = TaskStatus.FAILED
        task.last_failure = dict(failure)
        svc._handle_task_failure(task)
    else:
        task.status = TaskStatus.WAITING
    svc.preset_runner.on_task_finished(task)
    svc._update_task_status(task.task_name, 2)


class PresetScanTest(unittest.TestCase):
    def test_order_duplicates_and_disabled_tasks_run(self):
        svc, tasks = _make_scan_service(
            ["任务B", "任务A", "任务B"],
            {"任务A": {"enabled": False}, "任务B": {}})
        loop = ScanLoop(svc)
        started = []
        # 逐轮扫描 + 模拟完成
        for _ in range(3):
            loop.scan_once()
            self.assertEqual(len(svc.executor.started), 1)
            started.append(svc.executor.started[-1])
            task = svc.task_queue.get_task(started[-1])
            _finish_task(svc, task)
            svc.executor.started.clear()
        loop.scan_once()
        self.assertEqual(started, ["任务B", "任务A", "任务B"],
                         "严格按队列顺序执行并允许重复；不看是否启用")
        self.assertEqual(svc.preset_runner.progress()["completed"], 3)
        self.assertTrue(svc.stop_events, "队列耗尽后应通知并自动停止")
        # 通知/停止在后台线程执行，等待其落地
        deadline = time.time() + 2.0
        while not svc.stop_calls and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(svc.stop_calls)

    def test_window_failure_records_alert_recommends_account_and_continues(self):
        svc, _tasks = _make_scan_service(
            ["天地战场", "每日分享", "天地战场"],
            {"天地战场": {"window": (False, "窗口已过期")},
             "每日分享": {"window": (True, "窗口内")}})
        loop = ScanLoop(svc)
        loop.scan_once()
        # 窗口外任务不启动；失败条幅 + 任务失败；继续执行下一个
        window_task = svc.task_queue.get_task("天地战场")
        self.assertEqual(window_task.started, 0, "窗口外任务不得启动")
        self.assertTrue(window_task.failed)
        alerts = svc.task_failure_store.snapshot()
        self.assertEqual(alerts[0]["task_name"], "天地战场")
        self.assertEqual(alerts[0]["scope"], "task")
        self.assertEqual(alerts[0]["label"], "不在可执行窗口")
        self.assertIn("账号配置模式", alerts[0]["reason"])
        self.assertIn("窗口已过期", alerts[0]["reason"])
        self.assertEqual(svc.executor.started, ["每日分享"])
        # 后续同名条目跳过；正常任务完成后队列耗尽
        normal = svc.task_queue.get_task("每日分享")
        _finish_task(svc, normal)
        svc.executor.started.clear()
        loop.scan_once()
        self.assertEqual(svc.executor.started, [], "同名后续条目应跳过")
        entries = svc.preset_runner.entries
        self.assertEqual([e["status"] for e in entries],
                         [ENTRY_FAILED, ENTRY_DONE, ENTRY_SKIPPED])
        self.assertEqual(svc.preset_runner.progress()["skipped"], 1)

    def test_window_probe_exception_fails_entry(self):
        svc, _tasks = _make_scan_service(
            ["一乐外卖", "任务B"],
            {"一乐外卖": {}, "任务B": {"window": (True, "窗口内")}})
        task = svc.task_queue.get_task("一乐外卖")

        def _boom(now=None):
            raise ValueError("排期参数坏了")

        task.probe_execute_window = _boom
        ScanLoop(svc).scan_once()
        self.assertEqual(task.started, 0)
        alerts = svc.task_failure_store.snapshot()
        self.assertEqual(alerts[0]["label"], "窗口校验失败")
        self.assertIn("账号配置模式", alerts[0]["reason"])
        self.assertEqual(svc.executor.started, ["任务B"])

    def test_unknown_task_in_queue_fails_and_continues(self):
        svc, _tasks = _make_scan_service(
            ["不存在的任务", "任务B"], {"任务B": {"window": (True, "窗口内")}})
        ScanLoop(svc).scan_once()
        alerts = svc.task_failure_store.snapshot()
        self.assertEqual(alerts[0]["label"], "任务不存在")
        self.assertEqual(svc.executor.started, ["任务B"])

    def test_failure_marks_failed_and_skips_duplicate_same_run(self):
        svc, _tasks = _make_scan_service(
            ["任务A", "任务B", "任务A"], {"任务A": {}, "任务B": {}})
        loop = ScanLoop(svc)
        loop.scan_once()
        svc.executor.started.clear()
        task_a = svc.task_queue.get_task("任务A")
        _finish_task(svc, task_a, failure={
            "scope": "task", "kind": "data", "label": "元素缺失",
            "reason": "StepFailedError: boom", "detail": ""})
        loop.scan_once()
        self.assertEqual(svc.executor.started, ["任务B"])
        self.assertEqual(svc.preset_runner.entries[0]["status"], ENTRY_FAILED)
        normal = svc.task_queue.get_task("任务B")
        _finish_task(svc, normal)
        svc.executor.started.clear()
        loop.scan_once()
        self.assertEqual(svc.executor.started, [], "同名后续条目跳过")
        self.assertEqual(svc.preset_runner.entries[2]["status"], ENTRY_SKIPPED)

    def test_framework_failure_in_preset_is_task_alert_no_stop(self):
        svc, _tasks = _make_scan_service(["任务A"], {"任务A": {}})
        task = svc.task_queue.get_task("任务A")
        failure = {"scope": "framework", "kind": "transition",
                   "label": "跳转失败", "reason": "TransitionFailedError: no path",
                   "detail": ""}
        task.status = TaskStatus.FAILED
        task.last_failure = dict(failure)
        svc._handle_task_failure(task)
        alerts = svc.task_failure_store.snapshot()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["scope"], "task",
                         "预设模式框架级错误按任务级关闭并继续")
        self.assertEqual(alerts[0]["label"], "跳转失败")
        self.assertEqual(svc.stop_calls, [], "不得因单任务框架错误停止整轮预设")
        self.assertEqual(svc._take_framework_stop_request(), "")

    def test_task_finish_request_ignored_in_preset(self):
        svc, _tasks = _make_scan_service(["任务A"], {"任务A": {}})
        svc._on_task_finish_request("任务A", "叛忍来袭")
        self.assertEqual(svc.stop_calls, [])
        self.assertFalse(hasattr(svc, "_task_finish_action"))


class SpecialWindowTaskTest(unittest.TestCase):
    """一乐外卖/天地战场/要塞争夺战/叛忍来袭/赛季胜场：真实排期窗口探针回归。

    预设执行前统一用 BaseTask.probe_execute_window() 校验；不在窗口内由
    ScanLoop 记失败条幅并建议账号配置模式。同时验证这些任务在预设模式下
    构造/初始化不写 下次执行时间。
    """

    @classmethod
    def setUpClass(cls):
        cls.tz = ZoneInfo("Asia/Shanghai")
        cls.writes = []
        cls.logger = _logger("verify.pq.win")

        class _Cfg:
            config_type = "临时"

            def get_task_base_config(self, name, key, empty=None):
                if key == "下次执行时间":
                    return 0
                return {"基础优先级": 0, "连点优先级": 0, "类型": 0,
                        "是否临时": False}.get(key, empty)

            def get_task_exe_param(self, name, key, empty=None):
                return empty

            def set_task_base_config(self, *args):
                cls.writes.append(args)

            def get_config(self, *args, **kwargs):
                return {}

        from backend.core.scheduler.runtime import RuntimeContext
        from backend.core.legacy.Task import TASK_TYPE_MAP
        cls.tasks = {}
        for name in ("一乐外卖", "天地战场", "要塞争夺战", "叛忍来袭", "赛季胜场"):
            cls_name = TASK_TYPE_MAP[name]
            ctx = RuntimeContext(
                task_name=name, config=_Cfg(), transition_manager=None,
                operationer=None, activate_another_task_func=lambda *a, **k: None,
                callback=lambda *a, **k: None, parent_logger=cls.logger)
            cls.tasks[name] = cls_name(ctx)

    def _at(self, month, day, hour, minute=0):
        return datetime(2026, month, day, hour, minute, tzinfo=self.tz)

    def test_constructing_tasks_does_not_write_next_time(self):
        self.assertEqual(self.writes, [],
                         "预设模式下任务构造不得写入下次执行时间")

    def test_yile_waimai_window(self):
        task = self.tasks["一乐外卖"]
        self.assertEqual(task.probe_execute_window(self._at(12, 16, 6)),
                         (False, "窗口未开始"))
        self.assertTrue(task.probe_execute_window(self._at(12, 16, 12))[0])
        self.assertTrue(task.probe_execute_window(self._at(12, 16, 21))[0])
        # 11:00:20 前不在窗口
        self.assertFalse(task.probe_execute_window(self._at(12, 16, 11, 0))[0])
        self.assertTrue(task.probe_execute_window(self._at(12, 16, 11, 1))[0])

    def test_tiandi_and_yaosai_weekly_slots(self):
        tiandi = self.tasks["天地战场"]
        self.assertTrue(tiandi.probe_execute_window(self._at(12, 16, 21, 10))[0])
        self.assertEqual(tiandi.probe_execute_window(self._at(12, 16, 22)),
                         (False, "窗口已过期"))
        self.assertFalse(tiandi.probe_execute_window(self._at(12, 17, 21, 10))[0])
        yaosai = self.tasks["要塞争夺战"]
        self.assertTrue(yaosai.probe_execute_window(self._at(12, 19, 20, 10))[0])
        self.assertEqual(yaosai.probe_execute_window(self._at(12, 20, 20, 10)),
                         (False, "窗口已过期"))
        self.assertFalse(yaosai.probe_execute_window(self._at(12, 16, 20, 10))[0])

    def test_panren_windows(self):
        panren = self.tasks["叛忍来袭"]
        self.assertTrue(panren.probe_execute_window(self._at(12, 16, 21, 10))[0])
        self.assertEqual(panren.probe_execute_window(self._at(12, 16, 22)),
                         (False, "窗口已过期"))
        self.assertFalse(panren.probe_execute_window(self._at(12, 16, 20))[0])
        self.assertFalse(panren.probe_execute_window(self._at(12, 19, 20, 10))[0])

    def test_season_wins_month_end_window(self):
        season = self.tasks["赛季胜场"]
        self.assertFalse(season.probe_execute_window(self._at(12, 29, 12))[0])
        self.assertTrue(season.probe_execute_window(self._at(12, 30, 12))[0])
        self.assertTrue(season.probe_execute_window(self._at(12, 31, 12))[0])


class PresetStartFailureResetTest(unittest.TestCase):
    """启动失败（设备未就绪等）也清理上一轮进度；下次执行时间不写/不清。"""

    def test_start_failure_resets_progress_only(self):
        from backend.core.scheduler.state import SchedulerState
        cfg, _path = _load_config(
            self, queue=["金币招财"],
            tasks={"金币招财": {
                "是否启用": False, "基础优先级": 0, "类型": 0,
                "执行参数": {}, "执行进度": {"已招财次数": 2},
                "下次执行时间": 123456,
            }})
        # 测试辅助 _load_config 会替换 cfg.tasks；让 setting_dics 指向同一任务表，
        # 才能验证 reset_progress 落盘（真实运行二者本来就是同一对象）。
        cfg.setting_dics["任务"] = cfg.tasks

        class _Store:
            def __init__(self):
                self.state = SchedulerState()

            def push_snapshot(self):
                pass

            def get_status(self):
                return self.state.get_status()

        svc = bare_new(
            SchedulerService, config=cfg, run_once=True,
            logger=_logger("verify.pq.startfail"),
            _lock=threading.Lock(), _start_thread=None, _stop_thread=None,
            notify_run_state=lambda *a, **k: None,
            _framework_stop_reason="", on_task_state_change=None,
            _push_snapshot=lambda: None,
            _set_phase=lambda *a, **k: None,
            _init_device_with_retry=lambda: None,
        )
        svc._task_state_store_instance = _Store()
        svc._task_failure_store_instance = SimpleNamespace(reset=lambda: None)
        svc._device_readiness_instance = SimpleNamespace(
            snapshot=lambda: {"error": "设备未就绪"})
        outcome = svc.start_with_outcome()
        self.assertFalse(outcome.ok)
        self.assertNotEqual(outcome.code, "")
        disk = json.loads(Path(cfg.config_path).read_text(encoding="utf-8"))
        self.assertEqual(disk["任务"]["金币招财"]["执行进度"]["已招财次数"], 0,
                         "启动失败后上一轮进度应已重置")
        self.assertEqual(disk["任务"]["金币招财"]["下次执行时间"], 123456,
                         "预设模式清理进度不得改写下次执行时间")


class PresetCallbackTest(unittest.TestCase):
    """真实 SchedulerService._execute_done_callback × PresetRunner 联动。"""

    def _svc(self, queue):
        cfg, _path = _load_config(self, queue=queue)
        svc = bare_new(
            SchedulerService, run_once=True, config=cfg,
            logger=_logger("verify.pq.callback"), _running_compat=True,
            _lock=threading.Lock(), on_task_state_change=None,
            _push_snapshot=lambda: None, _system_sample=lambda tag: None,
            _sync_task_state=lambda task: None,
            _update_task_status=lambda name, status: True,
            _restore_temp_activation=lambda task: None,
            _notify_task_finished_for_finish=lambda name: None,
            _process_pending_activations=lambda: set(),
            _resolve_task_finish_action=lambda activated=None: None,
            _notify_account_idle=lambda now: None,
            _notify_preset_finished=lambda: None,
            stop=lambda **kwargs: None,
            _task_finish_action=None,
            executor=SimpleNamespace(finish_task=lambda task: None),
        )
        svc._preset_runner_instance = PresetRunner(svc)
        svc.preset_runner.init_pending()
        return svc

    @staticmethod
    def _task(name, status=TaskStatus.RUNNING):
        class _T:
            def __init__(self):
                self.task_name = name
                self.force_execute_now = True
                self.last_failure = None
                self.last_execute_error = None
                self.is_temp = False
                self.base_priority = 0
                self.last_run_time = None
                self.failed = False
                self.status = status

            def mark_failed(self, failure=None, error=""):
                self.failed = True
                self.last_failure = dict(failure or {})
                self.status = TaskStatus.FAILED

        return _T()

    def test_callback_marks_success_and_failure_entries(self):
        svc = self._svc(["任务A", "任务B", "任务A"])
        runner = svc.preset_runner
        task_a = self._task("任务A")
        task_a.status = TaskStatus.WAITING
        task_a.failed = False
        runner.mark_running(runner.next_waiting_entry())
        svc._execute_done_callback(task_a)
        self.assertEqual(runner.entries[0]["status"], ENTRY_DONE)
        self.assertEqual(runner.entries[0]["name"], "任务A")
        self.assertEqual(runner.completed_count, 1)
        # 第二个任务失败（框架级）也按任务失败关闭并继续；不请求停止
        task_b = self._task("任务B")
        task_b.last_failure = {
            "scope": "framework", "kind": "transition", "label": "跳转失败",
            "reason": "TransitionFailedError: no path", "detail": "x.py:1"}
        task_b.failed = True
        task_b.status = TaskStatus.FAILED
        runner.mark_running(runner.next_waiting_entry())
        svc._execute_done_callback(task_b)
        self.assertEqual(runner.entries[1]["status"], ENTRY_FAILED)
        self.assertEqual(runner.entries[1]["label"], "跳转失败")
        self.assertTrue(runner.is_name_failed("任务B"))
        alerts = svc.task_failure_store.snapshot()
        self.assertEqual(alerts[0]["scope"], "task")
        self.assertEqual(alerts[0]["task_name"], "任务B")
        self.assertEqual(svc._take_framework_stop_request(), "")

    def test_callback_failure_then_same_name_skipped(self):
        svc = self._svc(["任务A", "任务A"])
        runner = svc.preset_runner
        task_a = self._task("任务A")
        task_a.last_failure = {"scope": "task", "kind": "data",
                               "label": "元素缺失", "reason": "boom"}
        task_a.failed = True
        task_a.status = TaskStatus.FAILED
        runner.mark_running(runner.next_waiting_entry())
        svc._execute_done_callback(task_a)
        self.assertEqual(runner.entries[0]["status"], ENTRY_FAILED)
        self.assertEqual(runner.entries[1]["status"], ENTRY_WAITING,
                         "同名后续条目在轮到它时才跳过")
        svc.task_queue = _FakeQueue([])
        ScanLoop(svc).scan_once()
        self.assertEqual(runner.entries[1]["status"], ENTRY_SKIPPED)


class PresetStateStoreTest(unittest.TestCase):
    def test_status_and_snapshot_include_preset_plan_only_when_active(self):
        from backend.services.scheduler.task_state_store import TaskStateStore
        service = SimpleNamespace(
            logger=_logger("verify.pq.store2"),
            preset_snapshot=lambda: {
                "entries": [{"index": 0, "name": "任务A", "status": "running",
                             "error": "", "label": ""}],
                "progress": {"total": 1, "processed": 0},
            },
        )
        store = TaskStateStore(service)
        status = store.get_status()
        self.assertIn("preset_queue", status)
        self.assertIn("preset_progress", status)
        self.assertEqual(status["preset_queue"][0]["name"], "任务A")
        snap = store.get_snapshot()
        self.assertIn("preset_progress", snap)
        service.preset_snapshot = lambda: None
        self.assertNotIn("preset_queue", store.get_status())


class PresetGuardsTest(unittest.TestCase):
    def test_base_task_time_activation_finish_guards(self):
        writes = []
        config = SimpleNamespace(
            config_type="临时",
            set_task_base_config=lambda *a: writes.append(a),
        )
        task = bare_new(
            BaseTask, config=config, logger=_logger("verify.pq.task"),
            task_name="任务A",
            activate_another_task_func=lambda *a, **k: writes.append(
                ("activate", a, k)),
            request_task_finish_func=lambda *a, **k: writes.append(
                ("finish", a, k)),
        )
        self.assertEqual(task._save_next_execute_time(datetime.now()),
                         (False, None))
        self.assertEqual(writes, [], "预设模式不得写入下次执行时间")
        task._activate_another_task("叛忍来袭")
        task._request_task_finish("叛忍来袭")
        self.assertEqual(writes, [], "预设模式忽略跨任务激活与任务级结束关闭")

    def test_execute_task_now_and_toggle_reject_in_preset(self):
        svc = SimpleNamespace(run_once=True, logger=_logger("verify.pq.guard"),
                              execute_task_now=None)
        svc.execute_task_now = types.MethodType(SchedulerService.execute_task_now, svc)
        result = svc.execute_task_now("任务A")
        self.assertFalse(result["ok"])
        self.assertIn("不支持立即执行", result["reason"])

    def test_activation_manager_ignores_requests_in_preset(self):
        from backend.services.scheduler.activation_manager import ActivationManager
        svc = SimpleNamespace(
            run_once=True, logger=_logger("verify.pq.act"),
            config=SimpleNamespace(set_task_base_config=lambda *a: None),
            task_queue=SimpleNamespace(get_task=lambda name: None),
            scan=lambda: None, _push_snapshot=lambda: None,
            _sync_task_state=lambda task: None,
            on_task_state_change=None,
            execute_task_now=lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("预设模式不应调用 execute_task_now")),
        )
        manager = ActivationManager(svc)
        manager.on_task_activate_request("任务A")
        manager.schedule_task_activation("任务A", datetime.now())
        self.assertEqual(manager.pending_activate_tasks, [])
        self.assertEqual(manager.process_pending_activations(), set())


# ---------------------------------------------------------------- API 层
class PresetQueueApiTest(unittest.TestCase):
    def setUp(self):
        from backend.api import config as config_api
        self.api = config_api
        self.dir = _tmpdir(self)
        self.svc = ConfigService(config_dir=str(self.dir / "config"))
        self.api.config_service = self.svc

    def test_put_and_get_queue_preserve_duplicates(self):
        cid = self.svc.create_config("API预设", "临时")
        names = list(self.svc.get_config(cid).tasks.keys())
        queue = [names[0], names[0], names[1]]
        req = self.api.UpdatePresetQueueRequest(queue=queue)
        with mock.patch("backend.services.scheduler_manager.get_scheduler_manager") as gm:
            gm.return_value.peek.return_value = None
            resp = asyncio.run(self.api.update_preset_queue(cid, req))
            self.assertTrue(resp["ok"])
            self.assertEqual(resp["queue"], queue)
            self.assertEqual(resp["count"], 3)
            got = asyncio.run(self.api.get_preset_queue(cid))
            self.assertEqual(got["queue"], queue)
            self.assertIsNone(got["runtime"])
        disk = json.loads(Path(self.svc.get_config(cid).config_path).read_text(
            encoding="utf-8"))
        self.assertEqual(disk["任务预设队列"], queue)

    def test_put_rejects_persistent_and_unknown(self):
        from fastapi import HTTPException
        persistent = self.svc.create_config("API账号", "持久")
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.api.update_preset_queue(
                persistent, self.api.UpdatePresetQueueRequest(queue=["任务A"])))
        self.assertEqual(ctx.exception.status_code, 400)
        temp = self.svc.create_config("API预设2", "临时")
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.api.update_preset_queue(
                temp, self.api.UpdatePresetQueueRequest(queue=["不存在"])))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_put_running_conflict_returns_409(self):
        from fastapi import HTTPException
        cid = self.svc.create_config("API运行", "临时")
        name = next(iter(self.svc.get_config(cid).tasks))

        class _Sched:
            run_once = True
            running = True

            def apply_preset_queue(self, queue):
                return False, "conflict"

            def preset_snapshot(self):
                return None

        with mock.patch("backend.services.scheduler_manager.get_scheduler_manager") as gm:
            gm.return_value.peek.return_value = _Sched()
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(self.api.update_preset_queue(
                    cid, self.api.UpdatePresetQueueRequest(queue=[name])))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_execute_and_toggle_reject_preset_before_scheduler_creation(self):
        from fastapi import HTTPException
        from backend.api import scheduler as scheduler_api
        cid = self.svc.create_config("API执行", "临时")
        fake_cfg = self.svc.get_config(cid)
        task_name = next(iter(fake_cfg.tasks))
        self.assertFalse(fake_cfg.get_task_base_config(task_name, "是否启用", False))
        with mock.patch.object(scheduler_api, "_config_service") as cs, \
                mock.patch.object(scheduler_api, "peek_scheduler", return_value=None), \
                mock.patch.object(scheduler_api, "_get_scheduler") as get_sched:
            cs.get_config.return_value = fake_cfg
            with self.assertRaises(HTTPException) as ctx:
                scheduler_api.execute_task(cid, task_name)
            self.assertEqual(ctx.exception.status_code, 400)
            with self.assertRaises(HTTPException) as ctx:
                scheduler_api.toggle_task_activation(cid, task_name, True)
            self.assertEqual(ctx.exception.status_code, 400)
            get_sched.assert_not_called()
            self.assertFalse(fake_cfg.get_task_base_config(
                task_name, "是否启用", False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
