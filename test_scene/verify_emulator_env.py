# -*- coding: utf-8 -*-
"""阶段 3 单点化回归：模拟器环境知识（MuMu / 雷电）只有一个定义点

背景：改前同一份知识散在 6 处，候选清单还出现**顺序不同**的副本：
``api/validate.py``、``api/device.py``、``api/scheduler.py``、
``services/scheduler_service.py``、``core/legacy/Screen/MuMu.py``、``Screen/LD.py``。

覆盖：
1. 解析器行为（`MuMuManager info -v` 中英文运行标记 + 分辨率；`ldconsole list2` 列解析；
   16:9 判定容差）；
2. 文件检查（候选任一命中即满足；缺文件清单；路径为空）；
3. **单点化防回退**：全仓（除 `core/emulator_env.py`）不得再出现候选路径字面量；
4. `validate.py` 与 `emulator_env` 共用同一常量对象；
5. 调用点接线（device.py / api scheduler.py / scheduler_service.py / MuMu.py 均 import 共用模块）；
6. 用户可见文案未被这次重构改变（抽样断言）。
"""
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

logging.basicConfig(level=logging.CRITICAL)
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.core import emulator_env as env  # noqa: E402


class ParserTest(unittest.TestCase):

    def test_mumu_info_english_and_chinese(self):
        info = env.parse_mumu_info("player_state=Running\nScreenWidth=1600\nScreenHeight=900")
        self.assertTrue(info.running)
        self.assertEqual(info.resolution, (1600, 900))
        self.assertTrue(info.is_16_9)

        self.assertTrue(env.parse_mumu_info("状态=运行").running)
        self.assertFalse(env.parse_mumu_info("state=Stopped").running)
        self.assertIsNone(env.parse_mumu_info("").resolution)
        running = env.parse_mumu_info(
            '{"is_android_started": true, "is_process_started": true, '
            '"adb_host_ip": "127.0.0.1", "adb_port": 16480, '
            '"index": "3", "android_version": "15.0"}')
        self.assertTrue(running.running)
        self.assertEqual((running.adb_host_ip, running.adb_port),
                         ("127.0.0.1", 16480))
        stopped = env.parse_mumu_info('{"is_android_started": false}')
        self.assertFalse(stopped.running)
        self.assertEqual(stopped.adb_port, 0)

    def test_ld_list2_parsing(self):
        output = ("0,雷电模拟器1,1,1,1,57556,57028,1600,900,240\n"
                  "1,雷电模拟器2,1,1,0,0,0,1920,1080\n"
                  "不是实例行\n"
                  "2,缺列,1,1,0\n")
        instances = env.parse_ld_list2(output)
        self.assertEqual(sorted(instances), [0, 1])
        self.assertTrue(instances[0].running)
        self.assertEqual(instances[0].player_pid, 57556)
        self.assertEqual(instances[0].vbox_pid, 57028)
        self.assertEqual(instances[0].process_ids, (57556, 57028))
        self.assertEqual(instances[1].process_ids, ())
        self.assertFalse(instances[1].running)
        self.assertEqual(instances[1].resolution, (1920, 1080))
        self.assertTrue(instances[1].is_16_9)

    def test_is_16_9_tolerance(self):
        self.assertTrue(env.is_16_9(1600, 900))
        self.assertTrue(env.is_16_9(900, 1600), "竖向也应判定为 16:9")
        self.assertFalse(env.is_16_9(1600, 1000))
        self.assertFalse(env.is_16_9(1920, 1200), "16:10 不算 16:9")


class FileCheckTest(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="xuan_env_"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_find_and_missing(self):
        (self.tmp / "shell").mkdir()
        (self.tmp / "shell" / "MuMuManager.exe").write_text("x")
        self.assertEqual(env.find_mumu_manager(self.tmp),
                         self.tmp / "shell" / "MuMuManager.exe")
        dll_ok, manager_ok = env.check_mumu_files(self.tmp)
        self.assertFalse(dll_ok)
        self.assertTrue(manager_ok)
        self.assertEqual(env.missing_files(self.tmp, env.LD_REQUIRED_FILES),
                         ["ldconsole.exe", "ldopengl64.dll"])
        self.assertEqual(env.missing_files("", env.LD_REQUIRED_FILES),
                         ["ldconsole.exe", "ldopengl64.dll"],
                         "未配置路径时全部算缺失")
        self.assertIsNone(env.find_mumu_manager(""))

    def test_ld_required_files_are_single_source(self):
        (self.tmp / "ldconsole.exe").write_text("x")
        (self.tmp / "ldopengl64.dll").write_text("x")
        self.assertEqual(env.check_ld_files(self.tmp), (True, True))


class SingleSourceTest(unittest.TestCase):
    """候选路径字面量只能出现在 core/emulator_env.py"""

    def _py_files(self):
        return [p for p in (_PROJECT_ROOT / "backend").rglob("*.py")
                if "__pycache__" not in p.parts]

    def test_candidate_literals_appear_once(self):
        """多段候选路径（含子目录）只能出现在 emulator_env.py

        裸文件名（`MuMuManager.exe` / `ldconsole.exe`）会合法地出现在**用户提示文案**里，
        因此这里只对"带目录的候选"做零容忍，并额外禁止旧的内联候选写法
        （`for rel in ("MuMuManager.exe", ...)`）。
        """
        literals = [c for c in list(env.MUMU_MANAGER_CANDIDATES) + list(env.MUMU_DLL_CANDIDATES)
                    if "/" in c]
        offenders = []
        for path in self._py_files():
            if path.name == "emulator_env.py":
                continue
            text = path.read_text(encoding="utf-8")
            for literal in literals:
                if f'"{literal}"' in text or f"'{literal}'" in text:
                    offenders.append(f"{path.relative_to(_PROJECT_ROOT)}: {literal}")
            # 旧的内联候选写法（阶段 3 已移除，防止回退）
            if 'for rel in ("MuMuManager.exe"' in text:
                offenders.append(f"{path.relative_to(_PROJECT_ROOT)}: 内联 MuMu 候选元组")
        self.assertEqual(offenders, [],
                         "候选路径字面量重复出现，必须改为从 core/emulator_env 导入")

    def test_16_9_formula_appears_once(self):
        formula = "max(rw, rh) * 9 - min(rw, rh) * 16"
        offenders = []
        for path in self._py_files():
            if path.name == "emulator_env.py":
                continue
            text = path.read_text(encoding="utf-8")
            if formula in text:
                offenders.append(str(path.relative_to(_PROJECT_ROOT)))
        self.assertEqual(offenders, [], "16:9 判定式重复实现，应调用 emulator_env.is_16_9")

    def test_callers_import_shared_module(self):
        expectations = {
            "backend/api/validate.py": "core.emulator_env",
            "backend/api/device.py": "core.emulator_env",
            "backend/api/scheduler.py": "core.emulator_env",
            "backend/services/scheduler_service.py": "core.emulator_env",
            "backend/core/legacy/Screen/MuMu.py": "core.emulator_env",
        }
        for rel, needle in expectations.items():
            with self.subTest(file=rel):
                text = (_PROJECT_ROOT / rel).read_text(encoding="utf-8")
                self.assertIn(needle, text, f"{rel} 应复用 core/emulator_env")

    def test_validate_reexports_same_constants(self):
        from backend.api import validate
        self.assertIs(validate.MUMU_DLL_CANDIDATES, env.MUMU_DLL_CANDIDATES)
        self.assertIs(validate.MUMU_MANAGER_CANDIDATES, env.MUMU_MANAGER_CANDIDATES)


class CallSiteBehaviorTest(unittest.TestCase):
    """调用点文案与判定行为未被重构改变（抽样）"""

    class _FakeCfg:
        def __init__(self, values):
            self._values = values

        def get_config(self, key, default=None):
            return self._values.get(key, default)

    def test_precheck_mumu_missing_files_message(self):
        from backend.api.scheduler import _precheck_screenshot_path
        cfg = self._FakeCfg({"截图模式": 3, "MuMu安装路径": str(Path(tempfile.gettempdir()))})
        errors = _precheck_screenshot_path(cfg)
        self.assertIn("MuMu 安装路径下未找到 external_renderer_ipc.dll（截图动态库）", errors)
        self.assertIn("MuMu 安装路径下未找到 MuMuManager.exe", errors)

    def test_precheck_ld_unconfigured_message(self):
        from backend.api.scheduler import _precheck_screenshot_path
        cfg = self._FakeCfg({"截图模式": 4, "雷电安装路径": ""})
        self.assertEqual(_precheck_screenshot_path(cfg),
                         ["未配置 雷电安装路径（截图模式为 LD 时需要，请在全局设置中配置）"])

    def test_precheck_ok_for_non_emulator_mode(self):
        from backend.api.scheduler import _precheck_screenshot_path
        self.assertEqual(_precheck_screenshot_path(self._FakeCfg({"截图模式": 2})), [])


class MuMuManagerCliTest(unittest.TestCase):
    """MuMuManager 6.x `control` 语法 + 旧版顶层动作回退（2026-12-17 反馈）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.manager = Path(self.tmp.name) / "MuMuManager.exe"
        self.manager.write_bytes(b"")

    def _run(self, action="shutdown", index=3):
        return env.run_mumu_manager_action(self.manager, action, index,
                                           timeout=5)

    def test_commands_prefer_control_then_legacy(self):
        cmds = env.build_mumu_control_commands(self.manager, "shutdown", 3)
        self.assertEqual(cmds[0][1:], ["control", "-v", "3", "shutdown"])
        self.assertEqual(cmds[1][1:], ["shutdown", "-v", "3"])

    def test_new_control_success_parses_json(self):
        calls = []

        def fake(cmd, **kwargs):
            calls.append(list(cmd))
            return SimpleNamespace(
                returncode=0, stdout='{"errcode": 0, "errmsg": ""}', stderr="")

        with mock.patch.object(env.subprocess, "run", side_effect=fake):
            ok, detail = self._run()
        self.assertTrue(ok, detail)
        self.assertEqual(detail, "")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1:], ["control", "-v", "3", "shutdown"])

    def test_new_control_json_error_is_reported_without_fallback(self):
        calls = []

        def fake(cmd, **kwargs):
            calls.append(list(cmd))
            return SimpleNamespace(
                returncode=-200,
                stdout='{"errcode": -200, "errmsg": "player index not found"}',
                stderr="")

        with mock.patch.object(env.subprocess, "run", side_effect=fake):
            ok, detail = self._run()
        self.assertFalse(ok)
        self.assertIn("player index not found", detail)
        self.assertIn("-200", detail)
        self.assertEqual(len(calls), 1, "已识别新版 JSON 结果时不得回退旧语法")

    def test_old_manager_falls_back_to_top_level_action(self):
        calls = []

        def fake(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[1] == "control":
                return SimpleNamespace(
                    returncode=-1,
                    stdout="\nOVERVIEW: A utility for control mumu player.\n"
                           "USAGE: <subcommand>\n",
                    stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(env.subprocess, "run", side_effect=fake):
            ok, detail = self._run(action="launch")
        self.assertTrue(ok, detail)
        self.assertEqual([c[1:] for c in calls], [
            ["control", "-v", "3", "launch"],
            ["launch", "-v", "3"],
        ])

    def test_help_output_with_zero_returncode_still_falls_back(self):
        calls = []

        def fake(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[1] == "control":
                return SimpleNamespace(
                    returncode=0,
                    stdout="OVERVIEW: A utility\nUSAGE: <subcommand>\n",
                    stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(env.subprocess, "run", side_effect=fake):
            ok, detail = self._run(action="launch")
        self.assertTrue(ok, detail)
        self.assertEqual([c[1:] for c in calls], [
            ["control", "-v", "3", "launch"], ["launch", "-v", "3"]],
            "帮助页即使返回 0 也不能当作启动成功")

    def test_help_only_failure_is_readable_not_help_tail(self):
        def fake(cmd, **kwargs):
            return SimpleNamespace(
                returncode=-1,
                stdout="OVERVIEW: A utility\nUSAGE: <subcommand>\n"
                       "  main                               Control main application.\n",
                stderr="")

        with mock.patch.object(env.subprocess, "run", side_effect=fake):
            ok, detail = self._run()
        self.assertFalse(ok)
        self.assertIn("不支持当前命令", detail)
        self.assertNotIn("Control main application", detail)

    def test_concrete_error_preferred_over_fallback_help(self):
        calls = []

        def fake(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[1] == "control":
                return SimpleNamespace(returncode=1, stdout="", stderr="boom")
            return SimpleNamespace(returncode=-1, stdout="OVERVIEW:\nUSAGE:\n",
                                   stderr="")

        with mock.patch.object(env.subprocess, "run", side_effect=fake):
            ok, detail = self._run()
        self.assertFalse(ok)
        self.assertEqual(detail, "boom")
        self.assertEqual(len(calls), 2)

    def test_timeout_and_missing_manager(self):
        def timeout(cmd, **kwargs):
            raise env.subprocess.TimeoutExpired(cmd, 5)

        with mock.patch.object(env.subprocess, "run", side_effect=timeout):
            ok, detail = self._run()
        self.assertFalse(ok)
        self.assertIn("超时", detail)
        ok, detail = env.run_mumu_manager_action("", "shutdown", 3)
        self.assertFalse(ok)
        self.assertIn("未找到", detail)


class MuMuLegacyScreenControlTest(unittest.TestCase):
    """旧 Device/Screen 路径的 MuMu `_manager_cmd` 也使用统一 CLI 封装。"""

    class _Cfg:
        def __init__(self, values):
            self.values = values

        def get_config(self, key, default=None):
            return self.values.get(key, default)

    def _screen(self, root, index=3):
        from _factories import bare_new
        from backend.core.legacy.Screen.MuMu import MuMu

        screen = bare_new(MuMu)
        screen.config = self._Cfg({"MuMu安装路径": str(root),
                                   "MuMu实例索引": index})
        screen.logger = SimpleNamespace(
            info=lambda *a, **k: None, warning=lambda *a, **k: None,
            error=lambda *a, **k: None, debug=lambda *a, **k: None)
        screen.mumu_handle = 0
        screen.inited = False
        screen.disconnect_func = lambda _h: None
        return screen

    def test_manager_cmd_uses_control_and_returns_false_on_json_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "nx_main").mkdir()
            (root / "nx_main" / "MuMuManager.exe").write_bytes(b"")
            screen = self._screen(root, index=3)
            calls = []

            def fake(cmd, **kwargs):
                calls.append(list(cmd))
                return SimpleNamespace(
                    returncode=-200,
                    stdout='{"errcode": -200, "errmsg": "player index not found"}',
                    stderr="")

            with mock.patch.object(env.subprocess, "run", side_effect=fake):
                self.assertFalse(screen._manager_cmd("shutdown"))
            self.assertEqual(calls[0][1:], ["control", "-v", "3", "shutdown"])

            def fake_ok(cmd, **kwargs):
                calls.append(list(cmd))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with mock.patch.object(env.subprocess, "run", side_effect=fake_ok):
                self.assertTrue(screen._manager_cmd("launch"))
            self.assertEqual(calls[-1][1:], ["control", "-v", "3", "launch"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
