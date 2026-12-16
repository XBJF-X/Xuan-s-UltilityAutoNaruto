# -*- coding: utf-8 -*-
"""任务预设顺序（2026-12-16 改造：旧「任务执行顺序」→「任务预设队列」）。

旧模型（启用任务 + 任务执行顺序 + 优先级补尾 + /task-order）已直接移除；
预设执行顺序只来自每份临时配置的「任务预设队列」（允许重复、禁用任务也可入队）。
详细队列/运行/实时编辑回归见 verify_preset_queue.py；本脚本守住旧字段/接口
不再存在 + 迁移语义。
"""
from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

from backend.core.config_model import Config  # noqa: E402
from backend.services.config_service import ConfigService  # noqa: E402
from backend.services.scheduler.preset_runner import PresetRunner  # noqa: E402


def _logger():
    logger = logging.getLogger("verify_task_order")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    return logger


def _config(tmp: Path, config_type: str = "临时", tasks: dict | None = None,
            queue=None, old_order=None) -> Config:
    payload = {
        "配置文件版本": "V3",
        "用户名": "顺序测试",
        "配置类型": config_type,
        "任务": tasks or {
            "任务A": {"是否启用": True, "基础优先级": 5},
            "任务B": {"是否启用": True, "基础优先级": 1},
            "任务C": {"是否启用": True, "基础优先级": 3},
            "任务D": {"是否启用": False, "基础优先级": 0},
        },
    }
    if queue is not None:
        payload["任务预设队列"] = list(queue)
    if old_order is not None:
        payload["任务执行顺序"] = list(old_order)
    path = tmp / "Config_9.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    cfg = Config(_logger(), path)
    # 测试任务名不在 DefaultConfig 任务表中，合并时会被过滤；这里直接注入
    # 内存任务表，只验证 PresetRunner / 队列迁移行为。
    cfg.tasks = payload["任务"]
    return cfg


class PresetOrderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_queue_order_is_execution_order_with_duplicates(self):
        cfg = _config(self.dir, queue=["任务D", "任务A", "任务D"])
        from types import SimpleNamespace
        runner = PresetRunner(SimpleNamespace(config=cfg, logger=_logger()))
        runner.init_pending()
        self.assertEqual(runner.pending_tasks, ["任务D", "任务A", "任务D"],
                         "严格按队列顺序；未启用任务也可入队；重复保留")

    def test_legacy_old_order_only_relevant_for_migration(self):
        cfg = _config(self.dir, old_order=["任务C"])
        self.assertEqual(cfg.get_config("任务预设队列"), ["任务C", "任务B", "任务A"],
                         "旧顺序中启用的 C 优先，其余启用任务按基础优先级补末尾")
        self.assertNotIn("任务执行顺序", cfg.setting_dics)
        self.assertNotIn("任务执行顺序", json.loads(
            Path(cfg.config_path).read_text(encoding="utf-8")))


class TaskOrderWriteTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _service(self, cfg):
        service = ConfigService.__new__(ConfigService)
        service.get_config = lambda _cid: cfg
        return service

    def test_old_task_order_api_removed(self):
        cfg = _config(self.dir, config_type="临时")
        svc = self._service(cfg)
        self.assertFalse(hasattr(svc, "set_task_order"),
                         "旧 set_task_order 已随 /task-order 直接移除")
        self.assertTrue(hasattr(svc, "set_preset_queue"))

    def test_generic_setting_cannot_write_preset_queue(self):
        cfg = _config(self.dir, config_type="临时")
        ok = self._service(cfg).set_config_value("Config_9", "任务预设队列", ["任务A"])
        self.assertFalse(ok, "任务预设队列只能走专用 /preset-queue 接口")

    def test_queue_write_preserves_duplicates_and_disabled(self):
        cfg = _config(self.dir, config_type="临时")
        ok = self._service(cfg).set_preset_queue(
            "Config_9", ["任务A", "任务A", "任务D"])
        self.assertTrue(ok)
        self.assertEqual(cfg.get_config("任务预设队列"),
                         ["任务A", "任务A", "任务D"],
                         "允许重复、不按是否启用过滤")
        disk = json.loads(Path(cfg.config_path).read_text(encoding="utf-8"))
        self.assertEqual(disk.get("任务预设队列"), ["任务A", "任务A", "任务D"])
        self.assertNotIn("任务执行顺序", disk)


if __name__ == "__main__":
    unittest.main(verbosity=2)
