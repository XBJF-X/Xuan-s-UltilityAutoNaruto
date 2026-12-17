# -*- coding: utf-8 -*-
"""回归：任务错误条幅持久化到 Config「任务错误记录」（2026-12-17 用户确认）。

覆盖：
1. 持久化层清洗/截断/去重、读回 active=False、离线移除；
2. TaskFailureStore 写入/累计/重启加载/begin_run 保留历史且不阻塞调度；
   dismiss/clear 同步写回配置；
3. 调度器成功完成自动清除该任务历史条幅，中性结果（停止/窗口截止）不清；
4. API 离线关闭条幅、离线重新启用任务清除历史条幅。
"""
from __future__ import annotations

import atexit
import copy
import json
import logging
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 单独运行本脚本时也隔离日志/状态，禁止写生产 log/ 或 config/
_TMP_ENV = tempfile.mkdtemp(prefix="xuan_persisted_alerts_")
os.environ.setdefault("XUAN_LOG_ROOT", os.path.join(_TMP_ENV, "log"))
os.environ.setdefault("XUAN_SCREENSHOTS_ROOT", os.path.join(_TMP_ENV, "screenshots"))
os.environ.setdefault("XUAN_STATE_DIR", os.path.join(_TMP_ENV, "state"))
os.environ.setdefault("XUAN_CACHE_DIR", os.path.join(_TMP_ENV, "cache"))
os.environ.setdefault("XUAN_TEST_ISOLATION", "1")
atexit.register(shutil.rmtree, _TMP_ENV, True)

from backend.services.scheduler.failure_persistence import (
    CONFIG_KEY,
    load_saved_alerts,
    normalize_alert_records,
    remove_saved_alert,
    save_saved_alerts,
)
from backend.services.scheduler.failure_store import SYSTEM_KEY, TaskFailureStore

def _logger():
    logger = logging.getLogger("verify.persisted_alerts")
    logger.propagate = False
    return logger


class _FakeConfig:
    """最小 Config 桩：setting_dics + 原子保存计数。"""

    config_type = "持久"

    def __init__(self, records=None, *, save_ok=True):
        self.setting_dics = {CONFIG_KEY: copy.deepcopy(records or [])}
        self.saves = 0
        self.save_ok = save_ok
        self.tasks_saved = []

    def get_config(self, key, default=None):
        return self.setting_dics.get(key, default)

    def save_config_to_file(self):
        self.saves += 1
        return self.save_ok

    def set_task_base_config(self, task_name, key, value):
        self.tasks_saved.append((task_name, key, value))
        self.save_config_to_file()

    def set_config(self, key, value):
        self.setting_dics[key] = value
        self.save_config_to_file()


def _alerts(cfg):
    return [a for a in copy.deepcopy(cfg.setting_dics.get(CONFIG_KEY, []))
            if isinstance(a, dict)]


class PersistenceHelperTest(unittest.TestCase):
    def test_normalize_dedupes_sorts_and_strips_runtime_fields(self):
        raw = [
            {"scope": "task", "task_name": "A", "label": "元素缺失",
             "reason": "旧", "active": True, "first_at": "2026-12-17 05:00:00",
             "last_at": "2026-12-17 05:00:00", "count": 1},
            {"scope": "task", "task_name": "B", "label": "配置不可用",
             "reason": "x", "last_at": "2026-12-17 05:10:00", "count": 1},
            {"scope": "task", "task_name": "A", "label": "元素缺失",
             "reason": "新", "last_at": "2026-12-17 05:20:00", "count": 3},
            {"scope": "system", "label": "跳转失败", "reason": "无路径",
             "last_at": "2026-12-17 05:30:00", "count": 1},
            {"scope": "task", "task_name": "", "label": "无任务名"},
            "bad-entry",
        ]
        result = normalize_alert_records(raw)
        self.assertEqual([a["scope"] for a in result], ["system", "task", "task"])
        self.assertEqual(result[1]["task_name"], "A")
        self.assertEqual(result[1]["reason"], "新")
        self.assertEqual(result[1]["count"], 3)
        self.assertEqual(result[1]["key"], "A")
        self.assertNotIn("active", result[0])
        self.assertNotIn("active", result[1])

    def test_normalize_drops_invalid_and_truncates(self):
        result = normalize_alert_records([{
            "scope": "task", "task_name": "T" * 500, "label": "L" * 500,
            "reason": "R" * 3000, "detail": "D" * 3000, "count": "bad",
        }])
        self.assertEqual(len(result), 1)
        record = result[0]
        self.assertLessEqual(len(record["task_name"]), 120)
        self.assertLessEqual(len(record["label"]), 120)
        self.assertLessEqual(len(record["reason"]), 1000)
        self.assertLessEqual(len(record["detail"]), 1000)
        self.assertEqual(record["count"], 1)
        self.assertEqual(normalize_alert_records("not-list"), [])
        self.assertEqual(normalize_alert_records(None), [])

    def test_load_saved_alerts_marks_historical_inactive(self):
        cfg = _FakeConfig([{
            "scope": "task", "task_name": "A", "label": "元素缺失",
            "reason": "x", "active": True,
        }])
        loaded = load_saved_alerts(cfg)
        self.assertEqual(len(loaded), 1)
        self.assertFalse(loaded[0]["active"])
        self.assertEqual(load_saved_alerts(None), [])
        self.assertEqual(load_saved_alerts(SimpleNamespace()), [])

    def test_save_saves_only_when_changed_and_strips_active(self):
        cfg = _FakeConfig()
        alert = {"scope": "task", "task_name": "A", "label": "元素缺失",
                 "reason": "x", "active": True, "count": 1,
                 "last_at": "2026-12-17 05:00:00"}
        self.assertTrue(save_saved_alerts(cfg, [alert]))
        self.assertEqual(cfg.saves, 1)
        saved = _alerts(cfg)
        self.assertEqual(saved[0]["task_name"], "A")
        self.assertNotIn("active", saved[0])
        self.assertTrue(save_saved_alerts(cfg, saved))
        self.assertEqual(cfg.saves, 1, "内容一致时不应重复写盘")

    def test_remove_saved_alert(self):
        cfg = _FakeConfig([
            {"scope": "task", "task_name": "A", "label": "x"},
            {"scope": "system", "label": "跳转失败"},
        ])
        self.assertTrue(remove_saved_alert(cfg, "A"))
        self.assertEqual(_alerts(cfg)[0]["scope"], "system")
        self.assertFalse(remove_saved_alert(cfg, "不存在"))
        self.assertTrue(remove_saved_alert(cfg, SYSTEM_KEY))
        self.assertEqual(_alerts(cfg), [])


class StorePersistenceTest(unittest.TestCase):
    def _service(self, cfg):
        return SimpleNamespace(logger=_logger(), config=cfg)

    def test_record_persists_and_reload_is_historical(self):
        cfg = _FakeConfig()
        store = TaskFailureStore(self._service(cfg))
        entry = store.record_task("A", "data", "元素缺失", "缺少元素", "a.py:1")
        self.assertTrue(entry["active"])
        self.assertGreaterEqual(cfg.saves, 1)
        saved = _alerts(cfg)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["task_name"], "A")
        self.assertNotIn("active", saved[0])
        self.assertEqual(saved[0]["count"], 1)

        # 模拟 XUAN 重启：新 store 从 Config 读取，历史条幅不阻塞调度
        reloaded = TaskFailureStore(self._service(cfg))
        alerts = reloaded.snapshot()
        self.assertEqual(len(alerts), 1)
        self.assertFalse(alerts[0]["active"])
        self.assertFalse(reloaded.is_failed("A"),
                         "历史持久化条幅不能把新轮任务判为已关闭")

        # 新一轮开始仍保留历史条幅；再次失败才转为 active 并累计
        reloaded.begin_run()
        self.assertEqual(len(reloaded.snapshot()), 1)
        self.assertFalse(reloaded.is_failed("A"))
        again = reloaded.record_task("A", "data", "元素缺失", "再次失败")
        self.assertEqual(again["count"], 2)
        self.assertTrue(reloaded.is_failed("A"))
        self.assertTrue(reloaded.snapshot()[0]["active"])
        self.assertEqual(len(_alerts(cfg)), 1)

    def test_begin_run_reloads_offline_cleared_history(self):
        cfg = _FakeConfig([{"scope": "task", "task_name": "A", "label": "x"}])
        store = TaskFailureStore(self._service(cfg))
        self.assertEqual(len(store.snapshot()), 1)
        self.assertTrue(remove_saved_alert(cfg, "A"))
        store.begin_run()
        self.assertEqual(store.snapshot(), [],
                         "调度器 stop 期间离线关闭的条幅，新一轮 start 不得复活")

    def test_dismiss_clear_and_system_persist(self):
        cfg = _FakeConfig()
        store = TaskFailureStore(self._service(cfg))
        store.record_task("A", "data", "元素缺失", "x")
        store.record_task("B", "data", "元素缺失", "y")
        store.record_system("transition", "跳转失败", "无路径")
        self.assertEqual(len(_alerts(cfg)), 3)
        self.assertTrue(store.dismiss("A"))
        self.assertEqual({a.get("task_name") for a in _alerts(cfg)},
                         {"B", ""})
        self.assertTrue(store.clear("B"))
        self.assertEqual([a["scope"] for a in _alerts(cfg)], ["system"])
        self.assertTrue(store.dismiss(SYSTEM_KEY))
        self.assertEqual(_alerts(cfg), [])
        self.assertFalse(store.is_failed("A"))

    def test_persistence_failure_keeps_memory_without_raising(self):
        cfg = _FakeConfig(save_ok=False)
        store = TaskFailureStore(self._service(cfg))
        entry = store.record_task("A", "data", "元素缺失", "x")
        self.assertEqual(entry["count"], 1)
        self.assertEqual(len(store.snapshot()), 1,
                         "写盘失败也要保留内存条幅，不能影响任务回调")
        self.assertTrue(store.is_failed("A"))

    def test_no_persistence_config_is_safe(self):
        store = TaskFailureStore(SimpleNamespace(logger=_logger()))
        store.record_task("A", "data", "元素缺失", "x")
        self.assertEqual(len(store.snapshot()), 1)
        self.assertTrue(store.dismiss("A"))
        self.assertEqual(store.snapshot(), [])


class SchedulerSuccessClearTest(unittest.TestCase):
    """任务下一次成功完成 → 自动清除该任务历史条幅（失败/中性不清）。"""

    class _FakeTask:
        def __init__(self, name, outcome="完成"):
            self.task_name = name
            self.current_status = 0
            self.is_activated = True
            self.is_temp = False
            self.current_priority = 0
            self.base_priority = 0
            self.next_execute_time = None
            self.force_execute_now = False
            self.last_run_time = None
            self.last_failure = None
            self.last_execute_outcome = outcome

        def __lt__(self, other):
            return self.task_name < other.task_name

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="xuan_verify_persisted_")
        cfg_path = Path(self.tmp) / "Config_Test.json"
        cfg_path.write_text(json.dumps({
            "配置文件版本": "V3",
            "用户名": "verify_user",
            "配置类型": "持久",
            "任务": {"一乐外卖": {
                "是否启用": True, "下次执行时间": 0, "是否临时": False,
                "基础优先级": 0, "连点优先级": 0, "类型": 0,
                "执行参数": {}, "执行进度": {},
            }},
        }, ensure_ascii=False), encoding="utf-8")
        from backend.core.config_model import Config
        from backend.services.scheduler_service import SchedulerService
        self.cfg = Config(parent_logger=logging.getLogger("verify.persisted"),
                          config_path=cfg_path)
        self.sched = SchedulerService(config=self.cfg)
        self.sched.running = True
        self.sched._notify_user = lambda *_a, **_k: None

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed_history(self, name="一乐外卖"):
        save_saved_alerts(self.cfg, [{
            "scope": "task", "task_name": name, "kind": "data",
            "label": "元素缺失", "reason": "old", "detail": "",
            "count": 1, "first_at": "2026-12-17 05:00:00",
            "last_at": "2026-12-17 05:00:00",
        }])

    def test_success_clears_history_and_persists(self):
        self._seed_history()
        task = self._FakeTask("一乐外卖", outcome="完成")
        self.sched.task_queue.enqueue(task)
        self.sched._execute_done_callback(task)
        self.assertEqual(self.sched.task_failure_store.snapshot(), [])
        self.assertEqual(_alerts(self.cfg), [],
                         "成功完成必须同步清除 Config 中的历史条幅")

    def test_neutral_outcome_does_not_clear_history(self):
        self._seed_history()
        task = self._FakeTask("一乐外卖", outcome="被停止")
        self.sched.task_queue.enqueue(task)
        self.sched._execute_done_callback(task)
        alerts = self.sched.task_failure_store.snapshot()
        self.assertEqual(len(alerts), 1, "停止/截止等中性结果不能清历史条幅")
        self.assertEqual(len(_alerts(self.cfg)), 1)


class DuplicateConfigTest(unittest.TestCase):
    def test_duplicate_clears_error_records(self):
        from backend.services.config_service import ConfigService

        tmp = Path(tempfile.mkdtemp(prefix="xuan_persisted_dup_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "Config_1.json").write_text(json.dumps({
            "配置文件版本": "V3",
            "用户名": "源配置",
            "配置类型": "持久",
            "任务": {},
            "任务错误记录": [{
                "scope": "task", "task_name": "一乐外卖",
                "label": "元素缺失", "reason": "x",
            }],
        }, ensure_ascii=False), encoding="utf-8")
        svc = ConfigService(config_dir=str(tmp))
        new_id = svc.duplicate_config("Config_1")
        self.assertTrue(new_id)
        copied = json.loads((tmp / f"{new_id}.json").read_text(encoding="utf-8"))
        self.assertEqual(copied.get("任务错误记录"), [],
                         "复制配置不应继承原配置的历史错误条幅")


class OfflineApiToggleTest(unittest.TestCase):
    def test_offline_reenable_clears_saved_alert(self):
        import backend.api.scheduler as api

        cfg = _FakeConfig([{
            "scope": "task", "task_name": "一乐外卖", "label": "元素缺失",
        }])
        with mock.patch.object(api, "peek_scheduler", return_value=None), \
                mock.patch.object(api, "_config_service",
                                  SimpleNamespace(get_config=lambda _cid: cfg)):
            result = api.toggle_task_activation("Config_1", "一乐外卖", True)
        self.assertTrue(result["ok"])
        self.assertFalse(result["synced"])
        self.assertEqual([x for x in cfg.tasks_saved
                          if x[0] == "一乐外卖"], [("一乐外卖", "是否启用", True)])
        self.assertEqual(_alerts(cfg), [],
                         "离线重新启用任务应清除 Config 中该任务的历史错误条幅")


if __name__ == "__main__":
    unittest.main(verbosity=2)
