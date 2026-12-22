# -*- coding: utf-8 -*-
"""启动链/独立启动接口的配置级日志回归（2026-12-21）。

覆盖：
1. ``launch-chain``（含预约启动共用的 ``_run_launch_chain``）失败写一条配置级
   ERROR（config/action/result/step/elapsed/原始消息）；成功写一条 INFO；不写 Main；
2. 独立 ``/game/start``、``/emulator/start`` 失败 ERROR / 成功或已在运行 INFO，
   HTTP 状态码与原响应不变；
3. 配置不存在时回退 Main.log；副本/中文配置 ID 写入对应用户目录的 Xuan.log；
4. 不依赖真模拟器/ADB，日志根目录隔离到临时目录。
"""
from __future__ import annotations

import logging
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend import log_setup  # noqa: E402
from backend.api import device as device_api  # noqa: E402
from backend.runtime import log_paths  # noqa: E402
from backend.services.emulator_control import EmulatorController  # noqa: E402


class _CaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []
        self.messages = []
        self._fmt = logging.Formatter("%(levelname)s %(message)s")

    def emit(self, record):
        self.records.append(record)
        self.messages.append(record.getMessage())

    @property
    def formatted(self) -> str:
        return "\n".join(self._fmt.format(r) for r in self.records)


class _FakeCfg:
    def __init__(self, logger=None):
        self.logger = logger
        self.setting_dics = {}

    def get_config(self, key, default=None):
        return default


class _FakeController:
    def __init__(self, ok=True, message="已启动"):
        self.ok = ok
        self.message = message
        self.start_calls = 0

    def describe(self):
        return "MuMu 实例 3"

    def start(self):
        self.start_calls += 1
        return self.ok, self.message


class _Target:
    def __init__(self, *, running=True, conflict="", family="mumu"):
        self.conflict = conflict
        self.note = ""
        self.family = family
        self.family_label = "MuMu"
        self.index = 3
        self.expected_serial = "emulator-5560"
        self.actual_serial = "127.0.0.1:5561"
        self.usable_serial = "127.0.0.1:5561"
        self.running = running
        self.adb_online = bool(running)
        self.online_serial = self.actual_serial if self.adb_online else ""


class _BaseLogTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._log_patch = mock.patch.object(
            log_paths, "log_root", return_value=Path(self._tmp.name) / "log")
        self._log_patch.start()
        self.addCleanup(self._log_patch.stop)
        self.addCleanup(self._clear_log_handlers)

        self.main = _CaptureHandler()
        orig_level = device_api.logger.level
        device_api.logger.setLevel(logging.DEBUG)
        device_api.logger.addHandler(self.main)
        self.addCleanup(device_api.logger.removeHandler, self.main)
        self.addCleanup(device_api.logger.setLevel, orig_level)
        device_api._LAUNCH_STATE.clear()
        self.addCleanup(device_api._LAUNCH_STATE.clear)

    @staticmethod
    def _clear_log_handlers():
        for cache in (log_setup._config_file_handler_cache,
                      log_setup._program_handler_cache):
            for handler in list(cache.values()):
                handler.close()
            cache.clear()

    def _config_with_log(self, config_id="Config_1",
                         username="日志测试用户"):
        handler = log_setup.get_config_file_handler(username)
        logger = logging.getLogger(
            f"verify.launch_failure.{config_id}.{uuid.uuid4().hex[:8]}")
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        return _FakeCfg(logger), handler

    @staticmethod
    def _read(handler):
        handler.flush()
        return Path(handler.baseFilename).read_text(encoding="utf-8",
                                                    errors="replace")

    def _assert_common_line(self, text, *, prefix, config_id, action, result,
                            step, elapsed=True):
        needle = (f"[{prefix}] ")
        self.assertIn(needle, text)
        self.assertIn(f"config={config_id}", text)
        self.assertIn(f"action={action}", text)
        self.assertIn(f"result={result}", text)
        self.assertIn(f"step={step}", text)
        if elapsed:
            self.assertRegex(text, r"elapsed=\d+\.\ds")

    def _patch_chain(self, cfg, target, controller, game, serials,
                     config_id="Config_1"):
        # 统一就绪快照：序列为空表示 ADB 离线（用于超时路径），否则在线别名可用。
        if hasattr(target, "adb_online"):
            target.adb_online = bool(serials)
            target.online_serial = target.actual_serial if target.adb_online else ""
        return [
            mock.patch.object(device_api.config_service, "get_config",
                              side_effect=lambda cid: cfg if cid == config_id else None),
            mock.patch.object(device_api, "_resolved_target", lambda c: target),
            mock.patch.object(device_api, "_launch_game",
                              lambda c, serial="": game),
            mock.patch.object(
                EmulatorController, "from_config",
                new=staticmethod(lambda c: controller)),
            mock.patch.object(
                EmulatorController, "adb_serials",
                new=staticmethod(lambda timeout=8: list(serials))),
        ]


class LaunchChainFailureLogTest(_BaseLogTest):
    def _run_chain(self, config_id, cfg, target, controller, game,
                   serials=None, launch_wait=None):
        if serials is None:
            serials = ["127.0.0.1:5561"]
        patches = self._patch_chain(cfg, target, controller, game, serials,
                                    config_id=config_id)
        if launch_wait is not None:
            patches.append(mock.patch.object(
                device_api, "LAUNCH_WAIT_DEVICE_SECONDS", launch_wait))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        device_api._run_launch_chain(config_id)

    def test_game_failure_writes_config_error_not_main(self):
        cfg, handler = self._config_with_log()
        self._run_chain("Config_1", cfg, _Target(), _FakeController(),
                        (False, "启动火影失败: 包名不存在"))
        text = self._read(handler)
        self._assert_common_line(
            text, prefix="launch-chain", config_id="Config_1",
            action="launch-chain", result="fail", step="game")
        self.assertIn("启动火影失败: 包名不存在", text)
        state = device_api._launch_snapshot("Config_1")
        self.assertEqual(state["phase"], "error")
        self.assertFalse(state["ok"])
        self.assertEqual(state["step"], "game")
        self.assertIn("启动火影失败", state["message"])
        self.assertEqual(self.main.messages, [],
                         "配置级日志不得同时写入 Main（DeviceAPI logger）")

    def test_success_writes_config_info_not_main(self):
        cfg, handler = self._config_with_log()
        self._run_chain("Config_1", cfg, _Target(), _FakeController(),
                        (True, "已启动 com.tencent.KiHan"))
        text = self._read(handler)
        self._assert_common_line(
            text, prefix="launch-chain", config_id="Config_1",
            action="launch-chain", result="ok", step="done")
        self.assertIn("启动链完成", text)
        state = device_api._launch_snapshot("Config_1")
        self.assertEqual(state["phase"], "done")
        self.assertTrue(state["ok"])
        self.assertEqual(state["step"], "done")
        self.assertEqual(self.main.messages, [])

    def test_emulator_failure_step(self):
        cfg, handler = self._config_with_log()
        ctl = _FakeController(ok=False, message="未找到模拟器控制台程序")
        self._run_chain("Config_1", cfg, _Target(running=False), ctl,
                        (True, "不会走到"))
        text = self._read(handler)
        self._assert_common_line(
            text, prefix="launch-chain", config_id="Config_1",
            action="launch-chain", result="fail", step="emulator")
        self.assertIn("启动模拟器失败：未找到模拟器控制台程序", text)
        self.assertEqual(ctl.start_calls, 1)
        self.assertEqual(device_api._launch_snapshot("Config_1")["step"],
                         "emulator")
        self.assertEqual(self.main.messages, [])

    def test_adb_timeout_step(self):
        cfg, handler = self._config_with_log()
        self._run_chain("Config_1", cfg, _Target(running=True),
                        _FakeController(), (True, "不会走到"),
                        serials=[], launch_wait=0.0)
        text = self._read(handler)
        self._assert_common_line(
            text, prefix="launch-chain", config_id="Config_1",
            action="launch-chain", result="fail", step="adb")
        self.assertIn("等待 adb 超时", text)
        self.assertIn("127.0.0.1:5561", text)
        self.assertEqual(self.main.messages, [])

    def test_preflight_conflict_step(self):
        cfg, handler = self._config_with_log()
        target = _Target(conflict="串口 5560 属于 MuMu 实例 3，但配置要求其他实例")
        self._run_chain("Config_1", cfg, target, _FakeController(),
                        (True, "不会走到"))
        text = self._read(handler)
        self._assert_common_line(
            text, prefix="launch-chain", config_id="Config_1",
            action="launch-chain", result="fail", step="preflight")
        self.assertIn("串口 5560 属于 MuMu 实例 3", text)
        self.assertEqual(self.main.messages, [])

    def test_exception_writes_traceback_to_config_log(self):
        cfg, handler = self._config_with_log()
        with mock.patch.object(device_api.config_service, "get_config",
                               return_value=cfg), \
                mock.patch.object(device_api, "_resolved_target",
                                  side_effect=RuntimeError("boom-in-chain")):
            device_api._run_launch_chain("Config_1")
        text = self._read(handler)
        self._assert_common_line(
            text, prefix="launch-chain", config_id="Config_1",
            action="launch-chain", result="fail", step="exception")
        self.assertIn("异常: boom-in-chain", text)
        self.assertIn("RuntimeError: boom-in-chain", text)
        self.assertIn("Traceback", text)
        self.assertEqual(device_api._launch_snapshot("Config_1")["phase"],
                         "error")
        self.assertEqual(self.main.messages, [])

    def test_missing_config_falls_back_to_main(self):
        with mock.patch.object(device_api.config_service, "get_config",
                               return_value=None):
            device_api._run_launch_chain("Config_missing")
        self.assertEqual(len(self.main.messages), 1)
        msg = self.main.messages[0]
        self.assertIn("[launch-chain] 启动链失败", msg)
        self.assertIn("config=Config_missing", msg)
        self.assertIn("action=launch-chain", msg)
        self.assertIn("result=fail", msg)
        self.assertIn("step=preflight", msg)
        self.assertIn("配置不存在", msg)
        self.assertEqual(device_api._launch_snapshot("Config_missing")["phase"],
                         "error")

    def test_copied_chinese_config_id_logs_to_user_dir(self):
        config_id = "Config_4_副本_副本2"
        cfg, handler = self._config_with_log(config_id, username="小号董香")
        self._run_chain(config_id, cfg, _Target(), _FakeController(),
                        (False, "启动火影失败: 包名不存在"))
        path = Path(handler.baseFilename)
        self.assertEqual(path.name, "Xuan.log")
        self.assertIn("小号董香", str(path))
        self.assertRegex(path.parent.parent.name, r"^\d{4}-\d{2}-\d{2}$")
        text = self._read(handler)
        self.assertIn(f"config={config_id}", text)
        self.assertIn("result=fail", text)
        self.assertEqual(self.main.messages, [])

    def test_launch_chain_endpoint_missing_config_logs_main_404(self):
        with mock.patch.object(device_api.config_service, "get_config",
                               return_value=None):
            with self.assertRaises(HTTPException) as cm:
                device_api.launch_chain("Config_missing")
        self.assertEqual(cm.exception.status_code, 404)
        self.assertEqual(len(self.main.messages), 1)
        self.assertIn("action=launch-chain", self.main.messages[0])
        self.assertIn("配置不存在", self.main.messages[0])


class StandaloneStartLogTest(_BaseLogTest):
    def _cfg_patch(self, cfg):
        return mock.patch.object(device_api.config_service, "get_config",
                                 return_value=cfg)

    def test_game_start_failure_logs_config_error_and_keeps_500(self):
        cfg, handler = self._config_with_log()
        msg = "启动火影失败: 包名不存在"
        with self._cfg_patch(cfg), \
                mock.patch.object(device_api, "_launch_game",
                                  return_value=(False, msg)):
            with self.assertRaises(HTTPException) as cm:
                device_api.start_game("Config_1")
        self.assertEqual(cm.exception.status_code, 500)
        self.assertEqual(cm.exception.detail, msg)
        text = self._read(handler)
        self._assert_common_line(
            text, prefix="device-action", config_id="Config_1",
            action="game.start", result="fail", step="game")
        self.assertIn(msg, text)
        self.assertEqual(self.main.messages, [])

    def test_game_start_success_logs_config_info(self):
        cfg, handler = self._config_with_log()
        msg = "已启动 com.tencent.KiHan"
        with self._cfg_patch(cfg), \
                mock.patch.object(device_api, "_launch_game",
                                  return_value=(True, msg)):
            res = device_api.start_game("Config_1")
        self.assertEqual(res, {"ok": True, "action": "game.start",
                               "message": msg})
        text = self._read(handler)
        self._assert_common_line(
            text, prefix="device-action", config_id="Config_1",
            action="game.start", result="ok", step="game")
        self.assertIn("启动火影完成", text)
        self.assertIn(msg, text)
        self.assertEqual(self.main.messages, [])

    def test_emulator_start_conflict_logs_error_and_keeps_409(self):
        cfg, handler = self._config_with_log()
        target = _Target(conflict="串口 5560 属于 MuMu 实例 3")
        with self._cfg_patch(cfg), \
                mock.patch.object(device_api, "_resolved_target",
                                  return_value=target):
            with self.assertRaises(HTTPException) as cm:
                device_api.start_emulator("Config_1")
        self.assertEqual(cm.exception.status_code, 409)
        self.assertEqual(cm.exception.detail, target.conflict)
        text = self._read(handler)
        self._assert_common_line(
            text, prefix="device-action", config_id="Config_1",
            action="emulator.start", result="fail", step="preflight")
        self.assertIn(target.conflict, text)
        self.assertEqual(self.main.messages, [])

    def test_emulator_start_failure_logs_error_and_keeps_500(self):
        cfg, handler = self._config_with_log()
        ctl = _FakeController(ok=False, message="未找到模拟器控制台程序")
        with self._cfg_patch(cfg), \
                mock.patch.object(device_api, "_resolved_target",
                                  return_value=_Target(running=False)), \
                mock.patch.object(device_api, "_emulator",
                                  return_value=ctl):
            with self.assertRaises(HTTPException) as cm:
                device_api.start_emulator("Config_1")
        self.assertEqual(cm.exception.status_code, 500)
        self.assertEqual(cm.exception.detail,
                         "启动模拟器失败：未找到模拟器控制台程序")
        text = self._read(handler)
        self._assert_common_line(
            text, prefix="device-action", config_id="Config_1",
            action="emulator.start", result="fail", step="emulator")
        self.assertIn("启动模拟器失败：未找到模拟器控制台程序", text)
        self.assertEqual(ctl.start_calls, 1)
        self.assertEqual(self.main.messages, [])

    def test_emulator_start_success_logs_config_info(self):
        cfg, handler = self._config_with_log()
        ctl = _FakeController(ok=True, message="已启动")
        with self._cfg_patch(cfg), \
                mock.patch.object(device_api, "_resolved_target",
                                  return_value=_Target(running=False)), \
                mock.patch.object(device_api, "_emulator",
                                  return_value=ctl), \
                mock.patch.object(device_api, "_invalidate_authority"):
            res = device_api.start_emulator("Config_1")
        self.assertEqual(res["ok"], True)
        self.assertEqual(res["action"], "emulator.start")
        self.assertEqual(res["message"], "已启动")
        self.assertEqual(res["expected_serial"], "emulator-5560")
        text = self._read(handler)
        self._assert_common_line(
            text, prefix="device-action", config_id="Config_1",
            action="emulator.start", result="ok", step="emulator")
        self.assertIn("启动模拟器完成", text)
        self.assertEqual(self.main.messages, [])

    def test_emulator_already_running_logs_info_without_start(self):
        cfg, handler = self._config_with_log()
        ctl = _FakeController()
        with self._cfg_patch(cfg), \
                mock.patch.object(device_api, "_resolved_target",
                                  return_value=_Target(running=True)), \
                mock.patch.object(device_api, "_emulator",
                                  return_value=ctl):
            res = device_api.start_emulator("Config_1")
        self.assertIn("已在运行", res["message"])
        self.assertIn("127.0.0.1:5561", res["message"])
        self.assertEqual(ctl.start_calls, 0)
        text = self._read(handler)
        self._assert_common_line(
            text, prefix="device-action", config_id="Config_1",
            action="emulator.start", result="ok", step="emulator")
        self.assertIn("已在运行", text)
        self.assertEqual(self.main.messages, [])

    def test_missing_config_endpoints_fallback_main(self):
        with mock.patch.object(device_api.config_service, "get_config",
                               return_value=None):
            for fn in (device_api.start_game, device_api.start_emulator,
                       device_api.launch_chain):
                with self.subTest(fn=fn.__name__):
                    with self.assertRaises(HTTPException) as cm:
                        fn("Config_missing")
                    self.assertEqual(cm.exception.status_code, 404)
        self.assertEqual(len(self.main.messages), 3)
        self.assertTrue(any("action=game.start" in m
                            for m in self.main.messages))
        self.assertTrue(any("action=emulator.start" in m
                            for m in self.main.messages))
        self.assertTrue(any("action=launch-chain" in m
                            for m in self.main.messages))
        for msg in self.main.messages:
            self.assertIn("result=fail", msg)
            self.assertIn("step=preflight", msg)
            self.assertIn("配置不存在", msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
