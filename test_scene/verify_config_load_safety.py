# -*- coding: utf-8 -*-
"""配置加载安全性 + WS 日志 handler 防递归回归。

背景（2026-12-06 真机事故）：
1. ``WebSocketLogHandler.emit`` 的 except 里用 ``logger.debug`` 打日志，而该 handler
   就挂在同一批 logger 上 → emit 内再 emit，无限递归，最终每次加载配置都报
   ``加载用户配置失败，将使用默认配置: maximum recursion depth exceeded``。
2. ``load_and_merge_config`` 的 except 只打日志不赋值（声称回落默认配置却没做），
   而且 ``__init__`` 无条件 ``save_config_to_file()`` —— 一旦读失败就可能把空/默认
   配置写回用户文件（静默清空用户配置）。
"""
import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.core.config_model import Config, ConfigLoadState  # noqa: E402


def _logger() -> logging.Logger:
    logger = logging.getLogger("verify_config_load_safety")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    return logger


class ConfigSchemaFilesTest(unittest.TestCase):
    def test_user_params_are_declared_in_default_files(self):
        default = json.loads((_PROJECT_ROOT / "src" / "DefaultConfig.json")
                             .read_text(encoding="utf-8"))
        self.assertIn("保存截图", default)
        self.assertEqual(default["保存截图"], 0)
        self.assertIn("任务预设队列", default)
        self.assertEqual(default["任务预设队列"], [])
        self.assertIn("任务错误记录", default)
        self.assertEqual(default["任务错误记录"], [])
        self.assertNotIn("任务执行顺序", default,
                         "旧任务执行顺序已移除（只保留每配置的任务预设队列）")
        self.assertNotIn("扫描间隔", default,
                         "旧扫描间隔已移除（扫描周期硬编码 1000ms）")
        # 错误自动截图不再允许用户关闭：默认设置和 UI 都不应再声明
        default_setting = (_PROJECT_ROOT / "src" / "DefaultSetting.ini").read_text(
            encoding="utf-8")
        self.assertNotIn("错误自动截图", default_setting)
        self.assertNotIn("超时检测-", default_setting)


class ConfigLoadSafetyTest(unittest.TestCase):
    """读失败时：用默认配置兜底，但**绝不**覆盖用户文件。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "Config_9.json"

    def test_broken_config_falls_back_without_writing(self):
        # 执行参数 是字符串（应为 dict）→ 合并阶段抛异常
        broken = {
            "配置文件版本": "V3",
            "用户名": "测试用户",
            "任务": {"每日分享": {"执行参数": "oops"}},
        }
        self.path.write_text(json.dumps(broken, ensure_ascii=False), encoding="utf-8")
        before = self.path.read_text(encoding="utf-8")

        cfg = Config(parent_logger=_logger(), config_path=self.path)

        after = self.path.read_text(encoding="utf-8")
        self.assertEqual(before, after, "读失败时不该写盘（会把用户配置清空）")
        self.assertFalse(cfg._load_ok)
        self.assertIs(cfg.load_state, ConfigLoadState.INVALID)
        self.assertIn("任务", cfg.setting_dics, "应回落到默认配置（有任务表）")
        self.assertGreater(len(cfg.setting_dics.get("任务") or {}), 0)

    def test_unregistered_top_level_keys_are_pruned(self):
        """DefaultConfig 未声明的旧键不能继续留在内存/磁盘（含启动等待秒）。"""
        payload = {
            "配置文件版本": "V3",
            "用户名": "测试用户",
            "任务": {},
            "保存截图": 0,
            "任务执行顺序": [],
            "启动就绪等待秒": 5,
            "自动更新": False,
            "错误自动截图": True,
            "未知旧参数": 123,
            "扫描间隔": 500,
        }
        self.path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        cfg = Config(parent_logger=_logger(), config_path=self.path)
        for key in ("启动就绪等待秒", "自动更新", "错误自动截图", "未知旧参数",
                    "扫描间隔"):
            self.assertNotIn(key, cfg.setting_dics, f"未注册键 {key} 必须清除")
        disk = json.loads(self.path.read_text(encoding="utf-8"))
        for key in ("启动就绪等待秒", "自动更新", "错误自动截图", "未知旧参数",
                    "扫描间隔"):
            self.assertNotIn(key, disk)
        self.assertIn("保存截图", cfg.setting_dics)
        self.assertIn("任务预设队列", cfg.setting_dics)
        self.assertIn("任务错误记录", cfg.setting_dics)
        self.assertEqual(cfg.setting_dics.get("任务错误记录"), [],
                         "旧配置缺任务错误记录时应由默认配置补空列表")
        self.assertNotIn("任务执行顺序", cfg.setting_dics,
                         "旧任务执行顺序已不是已声明字段，应从内存/磁盘清除")
        self.assertNotIn("任务执行顺序", disk)

    def test_broken_config_recovers_from_backup(self):
        broken = {"配置文件版本": "V3", "用户名": "坏用户", "任务": {"每日分享": {"执行参数": "oops"}}}
        backup = {"配置文件版本": "V3", "用户名": "备份用户", "任务": {"每日分享": {"是否启用": False}}}
        self.path.write_text(json.dumps(broken, ensure_ascii=False), encoding="utf-8")
        backup_path = self.path.with_name(self.path.name + ".bak")
        backup_path.write_text(json.dumps(backup, ensure_ascii=False), encoding="utf-8")

        cfg = Config(parent_logger=_logger(), config_path=self.path)

        self.assertTrue(cfg._load_ok)
        self.assertIs(cfg.load_state, ConfigLoadState.RECOVERED)
        self.assertEqual(cfg.get_config("用户名"), "备份用户")
        self.assertTrue(backup_path.is_file(), "好备份不能被坏主文件覆盖")
        restored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(restored.get("用户名"), "备份用户", "恢复内容应写回主文件")

    def test_valid_config_still_writes(self):
        valid = {
            "配置文件版本": "V3",
            "用户名": "测试用户",
            "任务": {"每日分享": {"是否启用": False}},
        }
        self.path.write_text(json.dumps(valid, ensure_ascii=False), encoding="utf-8")
        cfg = Config(parent_logger=_logger(), config_path=self.path)
        self.assertTrue(cfg._load_ok)
        self.assertFalse(cfg.tasks["每日分享"]["是否启用"], "用户值应被合并且保留")
        # 写盘后 json 仍可解析
        json.loads(self.path.read_text(encoding="utf-8"))
        backup = self.path.with_name(self.path.name + ".bak")
        self.assertTrue(backup.is_file(), "正常保存前应保留上一份有效配置")
        json.loads(backup.read_text(encoding="utf-8"))


class TaskParamPersistenceTest(unittest.TestCase):
    """任务参数保存：配置里缺该参数时要补 schema 并真的写盘。

    用户 2026-12-08 反馈"提前多少秒进入界面改成 10，返回又变回 0"：旧实现
    `set_task_exe_param` 对缺失 key 静默 return，而 API 固定返回 True，界面回读后
    自然又显示默认 0。这里钉住补齐 + 返回真实 bool + 文件落盘。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "Config_9.json"
        valid = {"配置文件版本": "V3", "用户名": "测试用户", "任务": {}}
        self.path.write_text(json.dumps(valid, ensure_ascii=False), encoding="utf-8")
        self.cfg = Config(parent_logger=_logger(), config_path=self.path)

    def test_missing_task_param_is_added_from_default_schema(self):
        task = self.cfg.tasks["天地战场"]
        task["执行参数"].pop("提前多少秒进入界面", None)
        ok = self.cfg.set_task_exe_param("天地战场", "提前多少秒进入界面", 10)
        self.assertTrue(ok)
        self.assertEqual(self.cfg.get_task_exe_param("天地战场", "提前多少秒进入界面"), 10)
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(
            data["任务"]["天地战场"]["执行参数"]["提前多少秒进入界面"]["当前值"], 10,
            "必须真正写进配置文件，否则界面回读又会回到默认 0")

    def test_unknown_task_or_param_returns_false(self):
        self.assertFalse(self.cfg.set_task_exe_param("不存在任务", "参数", 1))
        self.assertFalse(self.cfg.set_task_exe_param("天地战场", "不存在参数", 1))


class WsLogHandlerReentryTest(unittest.TestCase):
    """emit 内的异常不能通过 logging 再次进入 emit（会无限递归）。"""

    def setUp(self):
        from backend.api.ws import WebSocketLogHandler

        self.handler = WebSocketLogHandler()
        self.handler._loop = _FakeLoop()

    def test_emit_skips_when_already_in_emit(self):
        self.handler._in_emit = True
        self.handler.emit(logging.LogRecord("x", logging.INFO, __file__, 1, "hi", None, None))
        self.assertEqual(self.handler._batch, [], "重入时应直接丢弃，不再入队")

    def test_emit_error_does_not_recurse(self):
        calls = []

        def _boom(_record):
            calls.append(1)
            raise RuntimeError("boom")

        self.handler._extract_config_id = _boom
        stderr = sys.stderr
        try:
            with tempfile.TemporaryFile("w+", encoding="utf-8") as buf:
                sys.stderr = buf
                for i in range(8):     # 前 5 条落 stderr，之后静默
                    self.handler.emit(logging.LogRecord(
                        "x", logging.INFO, __file__, i, "hi", None, None))
                buf.seek(0)
                text = buf.read()
        finally:
            sys.stderr = stderr
        self.assertEqual(len(calls), 8, "每次 emit 各失败一次，不该递归放大")
        self.assertEqual(text.count("[ws-log-handler]"), 5, "最多留 5 条痕迹")
        self.assertFalse(self.handler._in_emit, "异常后必须复位重入标志")


class _FakeLoop:
    def is_running(self) -> bool:
        return True


if __name__ == "__main__":
    unittest.main(verbosity=2)
