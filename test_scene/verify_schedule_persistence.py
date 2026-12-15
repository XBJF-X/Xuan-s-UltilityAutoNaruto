# -*- coding: utf-8 -*-
"""预约启动持久化 + Windows 任务计划状态/失败语义回归。

覆盖：
* 预约字段在各配置的 DefaultConfig/Config_N.json「预约启动」中，每配置独立；
* 旧配置合并自动补 []；复制配置清空预约；删除配置清理任务；
* 新增先注册任务、失败不落盘；写盘失败回滚任务；取消失败保留条目；
* 重启加载/迟到补跑/每天顺延/任务计划状态；
* API 错误与任务状态、配置删除接线；
* 全程使用临时 config + FakeTaskSchedulerBackend，不触碰真实配置/任务计划。
"""
from __future__ import annotations

import asyncio
import atexit
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 测试隔离：日志/截图走临时目录；任务计划强制 fake，绝不调用 schtasks/PowerShell
_TMP_ENV = tempfile.mkdtemp(prefix="xuan_sched_iso_")
os.environ.setdefault("XUAN_LOG_ROOT", os.path.join(_TMP_ENV, "log"))
os.environ.setdefault("XUAN_SCREENSHOTS_ROOT", os.path.join(_TMP_ENV, "shots"))
os.environ["XUAN_SCHEDULE_TASK_BACKEND"] = "fake"
os.environ.setdefault("XUAN_TEST_ISOLATION", "1")
atexit.register(shutil.rmtree, _TMP_ENV, True)

from backend.services.config_service import ConfigService  # noqa: E402
from backend.services.schedule_store import (  # noqa: E402
    ConfigScheduleStore, ScheduleStoreError,
)
from backend.services.start_schedule import StartSchedule  # noqa: E402
from backend.services.task_scheduler import (  # noqa: E402
    FakeTaskSchedulerBackend, TaskSchedulerError, TaskSchedulerService,
    task_name_for,
)


class _BrokenStore(ConfigScheduleStore):
    def save_config(self, config_id: str, entries: list[dict]) -> None:
        raise ScheduleStoreError("模拟写盘失败：disk full")


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.svc = ConfigService(config_dir=self._tmp.name)
        self.c1 = self.svc.create_config("账号A")
        self.c2 = self.svc.create_config("账号B")
        self.store = ConfigScheduleStore(self.svc)
        self.fake = FakeTaskSchedulerBackend()
        self.ts = TaskSchedulerService(self.fake, cache_seconds=0)
        self.clock = {"now": datetime(2026, 12, 15, 10, 0)}
        self.fired: list[dict] = []
        self._scheds: list[StartSchedule] = []
        self.sched = self._new_sched()

    def _new_sched(self, *, store="default", ts="default", fire=None):
        s = StartSchedule(
            fire=(self.fired.append if fire is None else fire),
            now_fn=lambda: self.clock["now"],
            check_interval=3600.0,
            store=(self.store if store == "default" else store),
            task_scheduler=(self.ts if ts == "default" else ts),
        )
        self._scheds.append(s)
        return s

    def tearDown(self):
        for s in self._scheds:
            try:
                s.stop()
            except Exception:
                pass

    def _field(self, cid: str) -> list:
        data = json.loads((Path(self._tmp.name) / f"{cid}.json")
                          .read_text(encoding="utf-8"))
        return data.get("预约启动")

    def _raw(self, cid: str) -> str:
        return (Path(self._tmp.name) / f"{cid}.json").read_text(encoding="utf-8")

    def _add(self, cid="", at=None, mode="once", start_scheduler=False):
        cid = cid or self.c1
        at = at or datetime(2026, 12, 15, 11, 30)
        return self.sched.add(cid, at, mode=mode, start_scheduler=start_scheduler)


class ConfigStorageTest(_Base):
    def test_default_config_and_existing_config_merge(self):
        default = json.loads((ROOT / "src" / "DefaultConfig.json")
                             .read_text(encoding="utf-8"))
        self.assertEqual(default.get("预约启动"), [], "DefaultConfig 必须声明预约启动字段")
        self.assertEqual(self._field(self.c1), [], "新配置默认空列表")

        # 模拟旧配置：不含 预约启动 字段；加载合并后自动补 [] 并落盘
        old = json.loads((ROOT / "src" / "DefaultConfig.json")
                         .read_text(encoding="utf-8"))
        old.pop("预约启动", None)
        old["用户名"] = "旧配置"
        old_path = Path(self._tmp.name) / "Config_90.json"
        old_path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
        cfg = self.svc.get_config("Config_90")
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg.get_config("预约启动"), [])
        disk = json.loads(old_path.read_text(encoding="utf-8"))
        self.assertEqual(disk.get("预约启动"), [], "合并结果应随 Config 保存写回（含 .bak）")

    def test_add_persists_only_owning_config_and_schema_fields(self):
        e1 = self._add(self.c1, datetime(2026, 12, 15, 11, 30))
        e2 = self._add(self.c2, datetime(2026, 12, 15, 10, 45),
                       mode="daily", start_scheduler=True)
        f1 = self._field(self.c1)
        f2 = self._field(self.c2)
        self.assertEqual(len(f1), 1)
        self.assertEqual(len(f2), 1)
        self.assertEqual(set(f1[0]), {"id", "mode", "at", "start_scheduler", "created_at"})
        self.assertEqual(f1[0]["id"], e1["id"])
        self.assertEqual(f1[0]["mode"], "once")
        self.assertEqual(f1[0]["at"], "2026-12-15 11:30")
        self.assertFalse(f1[0]["start_scheduler"])
        self.assertEqual(f1[0]["created_at"], "2026-12-15 10:00:00")
        self.assertEqual(f2[0]["mode"], "daily")
        self.assertTrue(f2[0]["start_scheduler"])
        self.assertNotIn("config_id", f1[0], "config_id 由所属配置隐式确定")
        self.assertNotIn("task_name", f1[0], "任务名由 id 派生，不落盘")
        self.assertEqual(e1["task_name"], f"Xuan-ScheduleStart-{e1['id']}")
        self.assertIn(e1["task_name"], self.fake.tasks)
        self.assertIn(e2["task_name"], self.fake.tasks)
        # 不产生额外 state 文件
        self.assertFalse(any(p.name.startswith("schedule") and p.suffix == ".json"
                             for p in Path(self._tmp.name).glob("*.json")))

    def test_duplicate_config_clears_schedule(self):
        self._add(self.c1)
        new_id = self.svc.duplicate_config(self.c1)
        self.assertTrue(new_id)
        self.assertEqual(self._field(new_id), [], "复制配置不得复制预约/任务")
        self.assertEqual(len(self._field(self.c1)), 1)
        self.assertEqual(len(self.fake.tasks), 1)

    def test_restart_loads_and_fires_late_catchup(self):
        self._add(self.c1, datetime(2026, 12, 15, 10, 5), mode="once")
        self._add(self.c2, datetime(2026, 12, 15, 10, 6), mode="daily")
        self.sched.stop()

        restarted = self._new_sched()
        self.assertEqual(restarted.load_from_store(), 2)
        self.assertEqual({e["config_id"] for e in restarted.list()}, {self.c1, self.c2})
        self.clock["now"] = datetime(2026, 12, 15, 10, 8)
        due = restarted.check_due()
        self.assertEqual(len(due), 2)
        self.assertEqual([e["config_id"] for e in self.fired], [self.c1, self.c2])
        self.assertEqual(self._field(self.c1), [], "once 触发后从配置删除")
        daily = self._field(self.c2)
        self.assertEqual(daily[0]["at"], "2026-12-16 10:06", "daily 触发后顺延并落盘")
        tasks = self.fake.tasks
        self.assertEqual(list(tasks), [task_name_for(self._field(self.c2)[0]["id"])],
                         "once 任务删除，daily 任务保留")
        self.assertEqual(restarted.check_due(), [], "同一轮不会重复触发")

    def test_restart_keeps_updated_daily_next_at(self):
        self._add(self.c2, datetime(2026, 12, 15, 10, 6), mode="daily")
        self.clock["now"] = datetime(2026, 12, 15, 10, 7)
        self.sched.check_due()
        self.assertEqual(self._field(self.c2)[0]["at"], "2026-12-16 10:06")
        fresh = self._new_sched()
        fresh.load_from_store()
        self.assertEqual(fresh.list()[0]["at"], datetime(2026, 12, 16, 10, 6))

    def test_invalid_entries_are_skipped(self):
        raw = {
            "id": "good12345678", "mode": "once",
            "at": "2026-12-15 11:00", "start_scheduler": False,
            "created_at": "2026-12-15 09:00:00",
        }
        data = json.loads(self._raw(self.c1))
        data["预约启动"] = [
            {"id": "", "mode": "once", "at": "2026-12-15 11:00"},
            {"id": "badtime", "mode": "once", "at": "not-a-date"},
            {"id": "badmode", "mode": "weekly", "at": "2026-12-15 11:00"},
            raw,
            dict(raw),  # 重复 id，跳过
        ]
        (Path(self._tmp.name) / f"{self.c1}.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")
        # 用新的 ConfigService 读盘（模拟重启；旧的 Config 对象仍缓存旧字段）
        fresh = StartSchedule(now_fn=lambda: self.clock["now"],
                              store=ConfigScheduleStore(ConfigService(
                                  config_dir=self._tmp.name)),
                              task_scheduler=self.ts)
        self.assertEqual(fresh.load_from_store(), 1)
        self.assertEqual(fresh.list()[0]["id"], "good12345678")


class FailureSemanticsTest(_Base):
    def test_registration_failure_blocks_persist_and_memory(self):
        before = self._raw(self.c1)
        self.fake.fail_create = "Access is denied."
        with self.assertRaises(TaskSchedulerError) as ctx:
            self._add(self.c1)
        self.assertIn("注册 Windows 任务计划失败", str(ctx.exception))
        self.assertIn("Access is denied", str(ctx.exception))
        self.assertEqual(self._raw(self.c1), before, "注册失败不得写配置")
        self.assertEqual(self.sched.list(), [])
        self.assertEqual(self.fake.tasks, {})

    def test_persist_failure_rolls_back_task_and_memory(self):
        broken = self._new_sched(store=_BrokenStore(self.svc), ts=self.ts)
        before = self._raw(self.c1)
        with self.assertRaises(ScheduleStoreError):
            broken.add(self.c1, datetime(2026, 12, 15, 11, 30))
        self.assertEqual(self._raw(self.c1), before)
        self.assertEqual(broken.list(), [])
        self.assertEqual(self.fake.tasks, {}, "写盘失败后应删除刚注册的任务")
        self.assertEqual(set(self.fake.created), set(self.fake.deleted),
                         "注册失败回滚应删除刚创建的任务")

    def test_cancel_task_delete_failure_keeps_entry_and_persisted(self):
        e = self._add(self.c1)
        self.fake.fail_delete = "Access is denied."
        with self.assertRaises(TaskSchedulerError):
            self.sched.cancel(e["id"])
        self.assertEqual(len(self.sched.list()), 1)
        self.assertEqual(len(self._field(self.c1)), 1)
        self.assertIn(e["task_name"], self.fake.tasks)
        self.fake.fail_delete = ""
        self.assertTrue(self.sched.cancel(e["id"]))
        self.assertEqual(self.sched.list(), [])
        self.assertEqual(self._field(self.c1), [])
        self.assertEqual(self.fake.tasks, {})

    def test_cancel_config_removes_tasks_and_leaves_other_config(self):
        self._add(self.c1, datetime(2026, 12, 15, 11, 0))
        self._add(self.c1, datetime(2026, 12, 15, 11, 5), mode="daily")
        e2 = self._add(self.c2, datetime(2026, 12, 15, 11, 10))
        self.assertEqual(self.sched.cancel_config(self.c1), 2)
        self.assertEqual(self._field(self.c1), [])
        self.assertEqual(len(self._field(self.c2)), 1)
        self.assertEqual(list(self.fake.tasks), [e2["task_name"]])
        self.assertEqual(len(self.sched.list()), 1)

    def test_reconcile_creates_missing_and_removes_orphan(self):
        e = self._add(self.c1)
        # 模拟任务计划里任务被外部删除 + 存在孤儿任务
        self.fake.tasks.pop(e["task_name"])
        self.fake.tasks["Xuan-ScheduleStart-orphan000001"] = {
            "name": "Xuan-ScheduleStart-orphan000001", "state": "Ready",
            "last_run": "", "last_task_result": None, "next_run": "", "missed_runs": 0,
        }
        report = self.sched.reconcile_tasks()
        self.assertIn(e["task_name"], self.fake.tasks)
        self.assertNotIn("Xuan-ScheduleStart-orphan000001", self.fake.tasks)
        self.assertIn(e["task_name"], report["created"])
        self.assertIn("Xuan-ScheduleStart-orphan000001", report["deleted"])


class ApiPersistenceTest(_Base):
    def _api(self):
        from backend.api import device as device_api
        return device_api

    def test_post_list_delete_with_task_status_and_persist(self):
        api = self._api()
        with mock.patch.object(api, "start_schedule", self.sched), \
                mock.patch.object(api.config_service, "get_config",
                                  return_value=object()):
            result = api.schedule_start(
                self.c1, api.ScheduleStartRequest(
                    time="11:30", day="auto", start_scheduler=True))
            self.assertTrue(result["ok"])
            entry = result["entry"]
            self.assertEqual(entry["at"], "2026-12-15 11:30")
            self.assertTrue(entry["task"]["registered"])
            self.assertTrue(entry["task"]["name"].startswith("Xuan-ScheduleStart-"))
            listed = api.list_schedule_start()
            self.assertEqual(len(listed["items"]), 1)
            item = listed["items"][0]
            self.assertEqual(item["config_id"], self.c1)
            self.assertTrue(item["task"]["registered"])
            self.assertEqual(item["task"]["state"], "Ready")
            self.assertEqual(len(self._field(self.c1)), 1)
            self.assertFalse(api.cancel_schedule_start(entry["id"])["ok"] is False)
            self.assertEqual(self._field(self.c1), [])
            self.assertEqual(self.fake.tasks, {})

    def test_registration_failure_returns_500_without_persisting(self):
        from fastapi import HTTPException

        api = self._api()
        before = self._raw(self.c1)
        self.fake.fail_create = "Access is denied."
        with mock.patch.object(api, "start_schedule", self.sched), \
                mock.patch.object(api.config_service, "get_config",
                                  return_value=object()):
            with self.assertRaises(HTTPException) as ctx:
                api.schedule_start(self.c1, api.ScheduleStartRequest(time="11:30"))
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertIn("注册 Windows 任务计划失败", str(ctx.exception.detail))
        self.assertEqual(self._raw(self.c1), before)
        self.assertEqual(self.sched.list(), [])
        self.assertEqual(self.fake.tasks, {})

    def test_cancel_failure_returns_500_and_keeps_entry(self):
        from fastapi import HTTPException

        api = self._api()
        e = self._add(self.c1)
        self.fake.fail_delete = "Access is denied."
        with mock.patch.object(api, "start_schedule", self.sched):
            with self.assertRaises(HTTPException) as ctx:
                api.cancel_schedule_start(e["id"])
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(len(self.sched.list()), 1)
        self.assertEqual(len(self._field(self.c1)), 1)

    def test_config_delete_cancels_schedule_tasks(self):
        from backend.api import config as config_api

        api = self._api()
        with mock.patch.object(api, "start_schedule", self.sched), \
                mock.patch.object(api.config_service, "get_config",
                                  return_value=object()):
            result = api.schedule_start(
                self.c1, api.ScheduleStartRequest(time="11:30"))
        entry = result["entry"]
        self.assertIn(entry["task_name"], self.fake.tasks)
        with mock.patch("backend.services.scheduler_manager.get_scheduler_manager") as gm, \
                mock.patch.object(config_api, "config_service") as cs, \
                mock.patch("backend.services.system_monitor.get_system_monitor") as sm, \
                mock.patch("backend.services.start_schedule.start_schedule", self.sched):
            res = asyncio.run(config_api.delete_config(self.c1))
        self.assertTrue(res["ok"])
        gm.return_value.destroy.assert_called_once_with(self.c1)
        cs.delete_config.assert_called_once_with(self.c1)
        sm.return_value.unregister_writer.assert_called_once_with(self.c1)
        self.assertEqual(self.sched.list(), [])
        self.assertEqual(self.fake.tasks, {})
        self.assertEqual(self._field(self.c1), [])

    def test_list_status_query_failure_is_reported_not_faked(self):
        self._add(self.c1)
        self.fake.fail_list = "PowerShell missing"
        api = self._api()
        with mock.patch.object(api, "start_schedule", self.sched):
            listed = api.list_schedule_start()
        task = listed["items"][0]["task"]
        self.assertIsNone(task["registered"], "查询失败不能伪装成已登记/未登记")
        self.assertIn("PowerShell missing", task["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
