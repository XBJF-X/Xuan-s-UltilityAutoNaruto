# -*- coding: utf-8 -*-
"""任务预设执行顺序回归。

原则（2026-12-11）：任务执行顺序是每配置级字段；只有临时预设模式生效；
默认顺序按任务基础优先级；仅临时预设可修改。
"""
from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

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


def _config(tmp: Path, config_type: str = "临时",
            tasks: dict | None = None) -> Config:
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
        "任务执行顺序": [],
    }
    path = tmp / "Config_9.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    cfg = Config(_logger(), path)
    # 测试任务名不在 DefaultConfig 任务表中，合并时会被过滤；这里直接注入
    # 内存任务表，只验证 PresetRunner / 顺序写接口的行为。
    cfg.tasks = payload["任务"]
    return cfg


class PresetOrderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_default_order_uses_base_priority(self):
        cfg = _config(self.dir)
        service = SimpleNamespace(config=cfg, logger=_logger())
        runner = PresetRunner(service)
        runner.init_pending()
        self.assertEqual(runner.pending_tasks, ["任务B", "任务C", "任务A"],
                         "无显式顺序时按基础优先级升序，且跳过未启用任务")

    def test_explicit_order_first_then_priority_tail(self):
        cfg = _config(self.dir)
        cfg.setting_dics["任务执行顺序"] = ["任务A"]
        service = SimpleNamespace(config=cfg, logger=_logger())
        runner = PresetRunner(service)
        runner.init_pending()
        self.assertEqual(runner.pending_tasks, ["任务A", "任务B", "任务C"],
                         "显式顺序优先，未列出的启用任务按优先级补末尾")


class TaskOrderWriteTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _service(self, cfg):
        service = ConfigService.__new__(ConfigService)
        service.get_config = lambda _cid: cfg
        return service

    def test_only_temporary_preset_can_write(self):
        cfg = _config(self.dir, config_type="持久")
        ok = self._service(cfg).set_task_order("Config_9", ["任务A"])
        self.assertFalse(ok, "账号配置不允许写任务执行顺序")

    def test_generic_setting_api_cannot_write_task_order(self):
        cfg = _config(self.dir, config_type="临时")
        ok = self._service(cfg).set_config_value("Config_9", "任务执行顺序", ["任务A"])
        self.assertFalse(ok, "任务顺序只能走专用 task-order 接口")

    def test_temporary_filters_disabled_and_duplicates(self):
        cfg = _config(self.dir, config_type="临时")
        ok = self._service(cfg).set_task_order(
            "Config_9", ["任务A", "任务A", "任务D"])
        self.assertTrue(ok)
        self.assertEqual(cfg.get_config("任务执行顺序"), ["任务A"],
                         "只保留启用任务并去重")
        disk = json.loads(Path(cfg.config_path).read_text(encoding="utf-8"))
        self.assertEqual(disk.get("任务执行顺序"), ["任务A"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
