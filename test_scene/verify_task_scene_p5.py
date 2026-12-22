# -*- coding: utf-8 -*-
"""P5 回归：H-08 失败重试事务、M-22 worker ack、M-21 开发者底图、M-25/L-06
场景图同步与图片内存、M-26 条幅移除写失败回滚。"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _factories import bare_new  # noqa: E402

from backend.core.enums import ElementType  # noqa: E402
from backend.core.task_state import TaskRuntimeState, TaskStatus  # noqa: E402
from backend.core.legacy.Task.BaseTask import BaseTask  # noqa: E402
from backend.core.legacy.Task.schedule import Custom, Window  # noqa: E402
from backend.tools.resource_model import Element  # noqa: E402
from backend.services.scheduler.activation_manager import ActivationManager  # noqa: E402
from backend.services.scheduler.failure_persistence import (  # noqa: E402
    CONFIG_KEY, load_saved_alerts, remove_saved_alert, save_saved_alerts,
)
from backend.services.scheduler.failure_store import TaskFailureStore  # noqa: E402
from backend.services.scheduler.scan_loop import ScanLoop  # noqa: E402
from backend.services.scheduler.task_queue import TaskQueue  # noqa: E402
from backend.services.scheduler.task_state_store import TaskStateStore  # noqa: E402
from backend.services.scheduler_service import SchedulerService  # noqa: E402

_TZ = ZoneInfo("Asia/Shanghai")
EXPIRED = Custom(
    lambda base, ctx: [Window(base - timedelta(hours=2), base - timedelta(hours=1))],
    cycle=lambda base: base + timedelta(days=1), describe_text="已过期")
OPEN = Custom(
    lambda base, ctx: [Window(base - timedelta(minutes=1), base + timedelta(hours=1))],
    cycle=lambda base: base + timedelta(days=1), describe_text="开放中")


class _FakeConfig:
    def __init__(self, name="任务A", enabled=True, save_ok=True, alerts=None):
        self.setting_dics = {
            "配置类型": "持久",
            "任务": {name: {
                "是否启用": enabled, "下次执行时间": 0, "连点优先级": 0,
                "基础优先级": 0, "是否临时": False,
            }},
            CONFIG_KEY: list(alerts or []),
        }
        self.tasks = self.setting_dics["任务"]
        self.config_type = "持久"
        self.save_ok = save_ok
        self.saves = 0

    def get_config(self, key, default=None):
        return self.setting_dics.get(key, default)

    def set_config(self, key, value):
        self.setting_dics[key] = value
        return self.save_config_to_file()

    def save_config_to_file(self):
        self.saves += 1
        return self.save_ok

    def get_task_base_config(self, task_name, key, default=None):
        return self.tasks.get(task_name, {}).get(key, default)

    def set_task_base_config(self, task_name, key, value):
        if task_name not in self.tasks or key not in self.tasks[task_name]:
            return False
        self.tasks[task_name][key] = value
        return self.save_config_to_file()


def _make_task(config, name="任务A", window=OPEN):
    cls_schedule = window

    class _T(BaseTask):
        schedule = cls_schedule

    task = bare_new(_T)
    task.task_name = name
    task.logger = logging.getLogger("verify.p5.task")
    task.tz_info = _TZ
    task.config = config
    task.last_run_time = datetime.now(_TZ)
    task.create_time = datetime.now(_TZ)
    task.__dict__["_bound_schedule"] = _T.schedule.bind(
        task._build_schedule_context())
    task.status = TaskStatus.WAITING
    task.bool_click = False
    task.base_priority = 0
    task.click_priority = 0
    task.force_execute_now = False
    task.is_temp = False
    task.reset_runtime_status()
    return task


class _BareScheduler(SchedulerService):
    def __init__(self, config, task):
        self.config = config
        self.logger = logging.getLogger("verify.p5.sched")
        self.task_queue = TaskQueue()
        self.task_queue.enqueue(task)
        from backend.core.scheduler.planner import TaskPlanner
        self.planner = TaskPlanner()
        self.on_snapshot = None
        self.on_status_change = None
        self.on_task_state_change = None
        self.run_once = False
        self._task_failure_store_instance = TaskFailureStore(self)
        self._task_state_store_instance = TaskStateStore(self)
        self._activation_manager_instance = ActivationManager(self)
        self._sync_task_state = lambda t: self.task_state_store.sync_task_state(t)
        self._push_snapshot = lambda: None


class TaskRetryTransactionTest(unittest.TestCase):
    def _failed_setup(self, *, enabled=True, save_ok=True, window=OPEN):
        cfg = _FakeConfig(enabled=enabled, save_ok=save_ok, alerts=[{
            "scope": "task", "task_name": "任务A", "label": "元素缺失",
            "reason": "old", "count": 1, "last_at": "2026-12-17 05:00:00",
        }])
        task = _make_task(cfg, window=window)
        svc = _BareScheduler(cfg, task)
        failure = {"scope": "task", "kind": "data", "label": "元素缺失",
                   "reason": "old"}
        task.mark_failed(failure, "old error")
        svc.task_failure_store.record_task("任务A", "data", "元素缺失", "old",
                                           "old detail")
        svc.task_state_store.sync_task_state(task)
        self.assertTrue(svc.task_failure_store.is_failed("任务A"))
        return cfg, task, svc, failure

    def test_runtime_state_atomic_retry_reset_only_failed(self):
        rt = TaskRuntimeState(status=TaskStatus.RUNNING)
        self.assertFalse(rt.retry_reset())
        self.assertIs(rt.status, TaskStatus.RUNNING)
        rt.mark_failed({"reason": "x"}, "err")
        self.assertTrue(rt.retry_reset())
        self.assertIs(rt.status, TaskStatus.WAITING)
        self.assertIsNone(rt.failure)
        self.assertEqual(rt.last_error, "")
        self.assertFalse(rt.retry_reset())

    def test_manual_retry_window_reject_rolls_back_runtime_and_alert(self):
        cfg, task, svc, failure = self._failed_setup(window=EXPIRED)
        before_writes = list(cfg.tasks["任务A"].items())
        rv = svc.execute_task_now("任务A")
        self.assertFalse(rv["ok"])
        self.assertIn("窗口", rv["reason"])
        self.assertIs(task.status, TaskStatus.FAILED)
        self.assertEqual(task.last_failure, failure)
        self.assertEqual(task.last_execute_error, "old error")
        self.assertFalse(task.force_execute_now)
        self.assertTrue(svc.task_failure_store.is_failed("任务A"),
                        "窗口拒绝必须回滚条幅，不能先清后拒")
        self.assertFalse(load_saved_alerts(cfg)[0]["active"])
        self.assertEqual(list(cfg.tasks["任务A"].items()), before_writes,
                         "拒绝时不得写下次执行时间/启用状态")

    def test_manual_retry_disabled_reject_rolls_back(self):
        cfg, task, svc, _failure = self._failed_setup(enabled=False)
        rv = svc.execute_task_now("任务A")
        self.assertFalse(rv["ok"])
        self.assertIn("禁用", rv["reason"])
        self.assertIs(task.status, TaskStatus.FAILED)
        self.assertTrue(svc.task_failure_store.is_failed("任务A"))
        self.assertFalse(task.force_execute_now)

    def test_manual_retry_success_resets_and_scan_selects_again(self):
        cfg, task, svc, _failure = self._failed_setup()
        rv = svc.execute_task_now("任务A")
        self.assertTrue(rv["ok"], rv)
        self.assertIs(task.status, TaskStatus.WAITING)
        self.assertIsNone(task.last_failure)
        self.assertIsNone(task.last_execute_error)
        self.assertEqual(task._runtime_state.last_error, "")
        self.assertTrue(task.force_execute_now)
        self.assertFalse(svc.task_failure_store.is_failed("任务A"))
        self.assertEqual(load_saved_alerts(cfg), [])
        self.assertGreater(cfg.tasks["任务A"]["下次执行时间"], 0)
        snap = svc.task_state_store.get_tasks_status()
        self.assertEqual(snap[0]["status"], int(TaskStatus.WAITING))
        commands = ScanLoop(svc).plan(datetime.now(_TZ) + timedelta(seconds=5))
        self.assertTrue(any(c[0] == "start" and c[1] is task for c in commands),
                        f"重试后的任务应被下一轮扫描选中：{commands}")

    def test_persist_failure_during_retry_does_not_clear_state(self):
        cfg, task, svc, _failure = self._failed_setup(save_ok=False)
        rv = svc.execute_task_now("任务A")
        self.assertFalse(rv["ok"])
        self.assertIn("条幅", rv["reason"])
        self.assertIs(task.status, TaskStatus.FAILED)
        self.assertTrue(svc.task_failure_store.is_failed("任务A"))
        self.assertFalse(task.force_execute_now)

    def test_manual_retry_enable_if_needed_rolls_back_temp_enable_on_reject(self):
        cfg, task, svc, _failure = self._failed_setup(enabled=False, window=EXPIRED)
        rv = svc.execute_task_now("任务A", enable_if_needed=True)
        self.assertFalse(rv["ok"])
        self.assertIs(task.status, TaskStatus.FAILED)
        self.assertFalse(cfg.tasks["任务A"]["是否启用"])
        self.assertNotIn("任务A", svc.activation_manager.temp_activated_tasks)


class WorkerAckToggleTest(unittest.TestCase):
    class _Task:
        def __init__(self, name, status):
            self.task_name = name
            self.status = status
            self.current_priority = 0
            self.base_priority = 0
            self.next_execute_time = datetime.now(_TZ) - timedelta(minutes=1)
            self.is_activated = True
            self.force_execute_now = False

        def __lt__(self, other):
            return self.task_name < other.task_name

        def reset_runtime_status(self, status=TaskStatus.WAITING):
            self.status = status

    def _service(self, task, cfg=None):
        cfg = cfg or _FakeConfig(name=task.task_name, enabled=True)
        stop_calls = []
        updates = []
        svc = SimpleNamespace(
            logger=logging.getLogger("verify.p5.toggle"),
            config=cfg,
            run_once=False,
            task_queue=TaskQueue(),
            on_task_state_change=None,
            _update_task_status=lambda name, status: updates.append((name, status)),
            _sync_task_state=lambda t: None,
            _push_snapshot=lambda: None,
            executor=SimpleNamespace(stop_task=lambda t: stop_calls.append(t)),
        )
        svc.task_queue.enqueue(task)
        svc.task_failure_store = TaskFailureStore(svc)
        return svc, stop_calls, updates

    def test_disable_running_keeps_running_until_ack(self):
        task = self._Task("任务A", TaskStatus.RUNNING)
        svc, stops, updates = self._service(task)
        manager = ActivationManager(svc)
        manager.toggle("任务A", False)
        self.assertIs(task.status, TaskStatus.RUNNING,
                      "关闭开关请求停止后必须保持 RUNNING 等 worker ack")
        self.assertEqual(len(stops), 1)
        self.assertEqual(updates, [], "不得在停止请求时立刻写 WAITING")
        self.assertFalse(svc.config.tasks["任务A"]["是否启用"])
        ready = self._Task("任务B", TaskStatus.READY)
        ready.is_activated = True
        svc.task_queue.enqueue(ready)
        from backend.core.scheduler.planner import TaskPlanner
        svc.planner = TaskPlanner()
        cmds = ScanLoop(svc).plan(datetime.now(_TZ))
        self.assertFalse(any(c[0] == "start" for c in cmds),
                         f"RUNNING 未 ack 前不得并发拉起其它任务：{cmds}")
        task.status = TaskStatus.WAITING
        svc2 = SimpleNamespace(
            logger=svc.logger, config=svc.config, task_queue=svc.task_queue,
            planner=TaskPlanner(), task_failure_store=svc.task_failure_store,
            run_once=False)
        cmds2 = ScanLoop(svc2).plan(datetime.now(_TZ))
        self.assertTrue(any(c[0] in ("mark_ready", "start") for c in cmds2))

    def test_enable_running_does_not_reset_status_and_defers_alert_clear(self):
        task = self._Task("任务A", TaskStatus.RUNNING)
        svc, _stops, updates = self._service(task)
        svc.task_failure_store.record_task("任务A", "data", "元素缺失", "old")
        manager = ActivationManager(svc)
        manager.toggle("任务A", True)
        self.assertIs(task.status, TaskStatus.RUNNING)
        self.assertEqual(updates, [])
        self.assertTrue(svc.task_failure_store.is_failed("任务A"),
                        "RUNNING 时启用只记标记，不提前清条幅")
        self.assertTrue(manager.consume_pending_enable_clear("任务A"))
        self.assertFalse(manager.consume_pending_enable_clear("任务A"))

    def test_enable_waiting_resets_and_clears_immediately(self):
        task = self._Task("任务A", TaskStatus.FAILED)
        svc, _stops, updates = self._service(task)
        svc.task_failure_store.record_task("任务A", "data", "元素缺失", "old")
        manager = ActivationManager(svc)
        manager.toggle("任务A", True)
        self.assertIs(task.status, TaskStatus.WAITING)
        self.assertFalse(svc.task_failure_store.is_failed("任务A"))
        self.assertFalse(manager.consume_pending_enable_clear("任务A"))


def _png_bytes(color=(10, 20, 30)):
    import cv2
    import numpy as np
    img = np.zeros((6, 8, 4), dtype=np.uint8)
    img[:, :, 0] = color[0]
    img[:, :, 1] = color[1]
    img[:, :, 2] = color[2]
    img[:, :, 3] = 255
    ok, buf = cv2.imencode(".png", img)
    assert ok
    return buf.tobytes()


class SceneSyncAndImageMemoryTest(unittest.TestCase):
    def test_shared_graph_create_scene_then_sync_element_and_release_bgra(self):
        from backend.api import resource as api
        from backend.core.legacy.Scene import SceneIndex
        graph = SimpleNamespace(scenes={})
        db_scene = SimpleNamespace(id="scene-new", name="新场景", elements=[])
        fake_db = SimpleNamespace(
            add_scene=lambda name: True,
            get_scene_by_name=lambda name: db_scene,
            get_scene_by_id=lambda sid: db_scene if sid == "scene-new" else None,
        )
        updated = Element(
            id="el-new", scene_id="scene-new", name="标志", type=ElementType.IMG,
            symbol="1", threshold=0.8, ratio_x=0.5, ratio_y=0.5,
            match_type=0, roi_x=0, roi_y=0, roi_width=0, roi_height=0,
            ocr_min_score=0, coordinate_x=0, coordinate_y=0,
        )
        updated.bgra = _png_bytes()
        with mock.patch.object(api, "_db", fake_db), \
                mock.patch.object(api, "_invalidate_graph_edges", lambda: None), \
                mock.patch("backend.services.scheduler_service.peek_shared_scene_graph",
                           return_value=graph), \
                mock.patch("backend.services.scheduler_service.get_shared_scene_graph",
                           return_value=graph), \
                mock.patch.object(SceneIndex, "invalidate_scene_index",
                                  return_value=True):
            created = api.create_scene({"name": "新场景"})
            self.assertIn("新场景", graph.scenes)
            self.assertEqual(graph.scenes["新场景"].id, "scene-new")
            self.assertEqual(list(graph.scenes["新场景"].elements), [])
            self.assertTrue(api._sync_graph_element(updated, refresh_image=True))
        target = graph.scenes["新场景"].elements[0]
        self.assertIs(target, updated)
        self.assertIsNone(getattr(target, "bgra", None),
                          "L-06 上传同步后共享图元素不得持有 bgra")
        self.assertIsNotNone(target.gray)
        self.assertIsNotNone(target.mask)
        self.assertEqual(target.gray.shape, (6, 8))
        self.assertEqual(target.mask.shape, (6, 8))
        self.assertEqual(created["scene"]["id"], "scene-new")

    def test_sync_missing_scene_does_not_silent_fail(self):
        from backend.api import resource as api
        graph = SimpleNamespace(scenes={})
        fake_db = SimpleNamespace(get_scene_by_id=lambda sid: None)
        updated = Element(id="e1", scene_id="missing", name="x", type=ElementType.IMG)
        with mock.patch.object(api, "_db", fake_db), \
                mock.patch("backend.services.scheduler_service.get_shared_scene_graph",
                           return_value=graph):
            ok = api._sync_graph_element(updated)
        self.assertFalse(ok)
        self.assertEqual(graph.scenes, {})

    def test_refresh_element_image_releases_bgra_and_updates_gray_mask(self):
        from backend.api import resource as api
        target = SimpleNamespace(gray=None, mask=None, bgra=_png_bytes((100, 0, 0)))
        ok = api._refresh_graph_element_image(target, _png_bytes((0, 0, 200)))
        self.assertTrue(ok)
        self.assertIsNone(target.bgra)
        self.assertIsNotNone(target.gray)
        self.assertIsNotNone(target.mask)
        self.assertNotEqual(int(target.gray[0, 0]), 0)
        self.assertIsNotNone(target.mask)


class DeveloperTestSceneWriteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="xuan_dev_scene_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_source_layout_and_env_isolation_atomic_replace(self):
        from fastapi import HTTPException
        from backend.api import resource as api
        self.assertTrue(api._is_developer_source_layout())
        root = self.tmp / "scene_env"
        with mock.patch.dict(os.environ, {"XUAN_TEST_SCENE_DIR": str(root)}):
            name = api._store_scene_base_image("主场景", _png_bytes())
            self.assertEqual(name, "主场景")
            target = root / "主场景.png"
            self.assertTrue(target.is_file())
            self.assertEqual(list(root.iterdir()), [target],
                             "原子写后不得残留临时文件")
            original = target.read_bytes()
            with mock.patch.object(api.os, "replace",
                                   side_effect=OSError("replace boom")):
                with self.assertRaises(HTTPException) as cm:
                    api._store_scene_base_image("主场景", _png_bytes((9, 9, 9)))
            self.assertEqual(cm.exception.status_code, 500)
            self.assertEqual(target.read_bytes(), original,
                             "失败不得覆盖原图")
            self.assertEqual(list(root.iterdir()), [target],
                             "失败必须清理临时文件")
            with self.assertRaises(HTTPException) as cm:
                api._store_scene_base_image("主场景", b"not-an-image")
            self.assertEqual(cm.exception.status_code, 400)
            self.assertEqual(target.read_bytes(), original)
            self.assertEqual(list(root.iterdir()), [target])

    def test_packaged_layout_rejects_write_without_creating_any_file(self):
        from fastapi import HTTPException
        from backend.api import resource as api
        root = self.tmp / "must_not_exist"
        with mock.patch.dict(os.environ, {"XUAN_TEST_SCENE_DIR": str(root)}), \
                mock.patch.object(api.sys, "frozen", True, create=True):
            self.assertFalse(api._is_developer_source_layout())
            with self.assertRaises(HTTPException) as cm:
                api._store_scene_base_image("主场景", _png_bytes())
            self.assertEqual(cm.exception.status_code, 403)
            self.assertIn("仅开发者源码环境", cm.exception.detail)
            self.assertFalse(root.exists(), "打包布局不得创建 test_scene/slot 文件")
            fake_db = SimpleNamespace(get_scene_name_by_id=lambda _sid: "主场景")
            with mock.patch.object(api, "_db", fake_db):
                with self.assertRaises(HTTPException) as cm2:
                    api.delete_scene_base_image("scene-1")
            self.assertEqual(cm2.exception.status_code, 403)

    def test_delete_only_inside_dev_root(self):
        from backend.api import resource as api
        root = self.tmp / "dev_root"
        root.mkdir()
        inside = root / "主场景.png"
        inside.write_bytes(b"x")
        outside = self.tmp / "outside.png"
        outside.write_bytes(b"keep")
        with mock.patch.dict(os.environ, {"XUAN_TEST_SCENE_DIR": str(root)}):
            fake_db = SimpleNamespace(
                get_scene_name_by_id=lambda _sid: "../outside")
            with mock.patch.object(api, "_db", fake_db):
                result = api.delete_scene_base_image("scene-1")
            self.assertTrue(result["ok"])
            self.assertTrue(outside.is_file(), "越界目标绝不能删除")
            fake_db2 = SimpleNamespace(get_scene_name_by_id=lambda _sid: "主场景")
            with mock.patch.object(api, "_db", fake_db2):
                result2 = api.delete_scene_base_image("scene-1")
            self.assertIn("主场景.png", result2["removed"])
            self.assertFalse(inside.exists())


class FailurePersistenceRollbackTest(unittest.TestCase):
    def test_save_failure_restores_old_memory_no_partial_update(self):
        cfg = _FakeConfig(save_ok=False, alerts=[{
            "scope": "task", "task_name": "旧任务", "label": "旧",
            "reason": "old", "count": 1,
        }])
        before = json.dumps(cfg.setting_dics[CONFIG_KEY], ensure_ascii=False)
        new_alerts = [{
            "scope": "task", "task_name": "新任务", "label": "新",
            "reason": "new",
        }]
        self.assertFalse(save_saved_alerts(cfg, new_alerts))
        self.assertEqual(json.dumps(cfg.setting_dics[CONFIG_KEY],
                                    ensure_ascii=False), before)
        self.assertFalse(remove_saved_alert(cfg, "旧任务"))
        self.assertEqual(json.dumps(cfg.setting_dics[CONFIG_KEY],
                                    ensure_ascii=False), before,
                         "remove 写盘失败必须返回 False 且保留条幅")

    def test_mutate_failure_restores_memory(self):
        class _MutCfg(_FakeConfig):
            def mutate(self, fn):
                if not self.save_ok:
                    # 模拟不遵守契约的半更新后返回 False（脏内存）
                    fn(self.setting_dics)
                    return False
                fn(self.setting_dics)
                return True

        cfg = _MutCfg(save_ok=False, alerts=[{
            "scope": "task", "task_name": "旧任务", "label": "旧", "count": 1}])
        before = json.loads(json.dumps(cfg.setting_dics[CONFIG_KEY],
                                       ensure_ascii=False))
        self.assertFalse(save_saved_alerts(cfg, [{
            "scope": "task", "task_name": "新任务", "label": "新"}]))
        self.assertEqual(cfg.setting_dics[CONFIG_KEY], before)

    def test_offline_api_dismiss_and_toggle_write_failure_rejected(self):
        from fastapi import HTTPException
        from backend.api import scheduler as api
        cfg = _FakeConfig(save_ok=False, enabled=True, alerts=[{
            "scope": "task", "task_name": "任务A", "label": "元素缺失",
            "reason": "x", "count": 1,
        }])
        fake_service = SimpleNamespace(get_config=lambda _cid: cfg)
        with mock.patch.object(api, "peek_scheduler", return_value=None), \
                mock.patch.object(api, "_config_service", fake_service):
            with self.assertRaises(HTTPException) as cm:
                asyncio.run(api.dismiss_task_failure("Config_1", "任务A"))
            self.assertGreaterEqual(cm.exception.status_code, 400)
            self.assertEqual(len(load_saved_alerts(cfg)), 1)
            self.assertTrue(cfg.tasks["任务A"]["是否启用"])
            with mock.patch.object(api, "remove_saved_alert",
                                   return_value=False):
                with self.assertRaises(HTTPException) as cm2:
                    api.toggle_task_activation("Config_1", "任务A", True)
            self.assertGreaterEqual(cm2.exception.status_code, 400)
            self.assertEqual(len(load_saved_alerts(cfg)), 1)
            self.assertTrue(cfg.tasks["任务A"]["是否启用"],
                            "条幅移除失败必须回滚启用写入")

    def test_offline_api_dismiss_success_removes_and_persists(self):
        from backend.api import scheduler as api
        cfg = _FakeConfig(alerts=[{
            "scope": "task", "task_name": "任务A", "label": "元素缺失",
            "reason": "x", "count": 1,
        }])
        fake_service = SimpleNamespace(get_config=lambda _cid: cfg)
        with mock.patch.object(api, "peek_scheduler", return_value=None), \
                mock.patch.object(api, "_config_service", fake_service):
            result = asyncio.run(api.dismiss_task_failure("Config_1", "任务A"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["alerts"], [])
        self.assertEqual(load_saved_alerts(cfg), [])
        self.assertGreaterEqual(cfg.saves, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
