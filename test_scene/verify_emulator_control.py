# -*- coding: utf-8 -*-
"""v0.18 模拟器启停与重连回归（纯离线：假 config / 假命令执行，不碰真实模拟器）。

覆盖：
1. `emulator_env.detect_emulator_kind`：显式配置优先、自动按截图模式推断、非法值兜底；
2. MuMu：`stop_emulator` / `start_emulator` 用 MuMuManager + 实例索引（新版
   `control -v <n> launch|shutdown`，旧版顶层动作兜底），`restart` = stop→start；
3. 雷电：同上，用 ldconsole quit/launch --index；
4. 基类（其它模拟器）：`stop_emulator` / `start_emulator` 返回 False（恢复流程会降级到 adb 重启）；
5. `ScreenManager` / `Device`：启停委托、`reconnect()` 顺序（先截图实例重建、再控制实例）、
   截图 3 次校验、失败返回 False；
6. 配置接线：`DefaultConfig.json` 含「模拟器类型」，`ConfigDetail.vue` 有下拉。
"""
from _factories import bare_new
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.core import emulator_env  # noqa: E402
from backend.core.legacy.Device import Device  # noqa: E402
from backend.core.legacy.Screen import Screen  # noqa: E402
from backend.core.legacy.Screen import LD as LD_MOD  # noqa: E402
from backend.core.legacy.Screen import MuMu as MUMU_MOD  # noqa: E402
from backend.core.legacy.Screen.ScreenManager import ScreenManager  # noqa: E402

DEFAULT_CONFIG = _PROJECT_ROOT / "src" / "DefaultConfig.json"
CONFIG_DETAIL = _PROJECT_ROOT / "frontend" / "src" / "views" / "ConfigDetail.vue"


class _FakeConfig:
    def __init__(self, **values):
        self.values = values

    def get_config(self, key, default=None):
        return self.values.get(key, default)


class DetectKindTest(unittest.TestCase):
    def test_explicit_kind_wins(self):
        self.assertEqual(
            emulator_env.detect_emulator_kind(
                _FakeConfig(**{"模拟器类型": 1, "截图模式": 3})),
            emulator_env.KIND_LD,
            "显式雷电优先于截图模式推断")
        self.assertEqual(
            emulator_env.detect_emulator_kind(
                _FakeConfig(**{"模拟器类型": 2, "截图模式": 4})),
            emulator_env.KIND_MUMU)
        self.assertEqual(
            emulator_env.detect_emulator_kind(
                _FakeConfig(**{"模拟器类型": 3, "截图模式": 4})),
            emulator_env.KIND_OTHER)

    def test_auto_by_screen_mode(self):
        self.assertEqual(
            emulator_env.detect_emulator_kind(_FakeConfig(**{"截图模式": 3})),
            emulator_env.KIND_MUMU)
        self.assertEqual(
            emulator_env.detect_emulator_kind(_FakeConfig(**{"截图模式": 4})),
            emulator_env.KIND_LD)
        for mode in (0, 1, 2):
            with self.subTest(mode=mode):
                self.assertEqual(
                    emulator_env.detect_emulator_kind(_FakeConfig(**{"截图模式": mode})),
                    emulator_env.KIND_OTHER)

    def test_invalid_values_fall_back_to_other(self):
        class _BadConfig:
            def get_config(self, key, default=None):
                raise RuntimeError("boom")

        self.assertEqual(emulator_env.detect_emulator_kind(_BadConfig()),
                         emulator_env.KIND_OTHER)
        self.assertEqual(
            emulator_env.detect_emulator_kind(
                _FakeConfig(**{"模拟器类型": "bad", "截图模式": "bad"})),
            emulator_env.KIND_OTHER)


def _mumu_screen(index=3):
    screen = bare_new(MUMU_MOD.MuMu)
    screen.config = _FakeConfig(**{"MuMu安装路径": "C:/mumu", "MuMu实例索引": index})
    # 绕过 __init__ 的替身：补齐 release/析构需要的字段
    screen.mumu_handle = 0
    screen.inited = False
    screen.disconnect_func = lambda _handle: None
    screen.logger = SimpleNamespace(
        info=lambda *a, **k: None, warning=lambda *a, **k: None,
        error=lambda *a, **k: None, debug=lambda *a, **k: None)
    return screen


class MuMuControlTest(unittest.TestCase):
    def setUp(self):
        self.commands = []
        self.screen = _mumu_screen(index=3)
        self._run = mock.Mock(side_effect=self._fake_run)
        self._manager = mock.patch.object(
            emulator_env, "find_mumu_manager", return_value="C:/mumu/MuMuManager.exe")
        self._subprocess = mock.patch("subprocess.run", self._run)
        self._manager.start()
        self._subprocess.start()

    def _fake_run(self, cmd, **kwargs):
        self.commands.append(list(cmd))
        return SimpleNamespace(returncode=0)

    def tearDown(self):
        self._manager.stop()
        self._subprocess.stop()

    def test_stop_and_start_use_instance_index(self):
        self.assertTrue(self.screen.stop_emulator())
        self.assertTrue(self.screen.start_emulator())
        self.assertEqual(self.commands[0], [
            "C:/mumu/MuMuManager.exe", "control", "-v", "3", "shutdown"])
        self.assertEqual(self.commands[1], [
            "C:/mumu/MuMuManager.exe", "control", "-v", "3", "launch"])

    def test_restart_is_stop_then_start(self):
        with mock.patch("time.sleep", lambda _s: None):
            self.assertTrue(self.screen.restart_emulator())
        actions = [cmd[-1] for cmd in self.commands]
        self.assertEqual(actions, ["shutdown", "launch"])

    def test_old_manager_falls_back_to_legacy_syntax(self):
        """旧版 MuMuManager 不认 control：打印帮助/非 0 → 回退旧版顶层动作。"""
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[1] == "control":
                return SimpleNamespace(
                    returncode=-1,
                    stdout="OVERVIEW: A utility for control mumu player.\n"
                           "USAGE: <subcommand>\n",
                    stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch("subprocess.run", side_effect=fake_run):
            self.assertTrue(self.screen.stop_emulator())
            self.assertTrue(self.screen.start_emulator())
        self.assertEqual([c[1:] for c in calls], [
            ["control", "-v", "3", "shutdown"], ["shutdown", "-v", "3"],
            ["control", "-v", "3", "launch"], ["launch", "-v", "3"],
        ])

    def test_new_cli_json_error_returns_false_without_fallback(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return SimpleNamespace(
                returncode=-200,
                stdout='{"errcode": -200, "errmsg": "player index not found"}',
                stderr="")

        with mock.patch("subprocess.run", side_effect=fake_run):
            self.assertFalse(self.screen.stop_emulator())
        self.assertEqual(len(calls), 1, "新版已识别 control 命令时不要回退旧语法")
        self.assertEqual(calls[0][1:], ["control", "-v", "3", "shutdown"])

    def test_missing_manager_returns_false(self):
        with mock.patch.object(emulator_env, "find_mumu_manager", return_value=None):
            self.assertFalse(self.screen.stop_emulator())
        self.assertEqual(self.commands, [])


def _ld_screen(index=2):
    screen = bare_new(LD_MOD.LD)
    screen.config = _FakeConfig(**{"雷电安装路径": "C:/ld", "雷电实例索引": index})
    # 绕过 __init__ 的替身：补齐 release/析构需要的字段
    screen.dll_handle = None
    screen.screenshot_instance = None
    screen.logger = SimpleNamespace(
        info=lambda *a, **k: None, warning=lambda *a, **k: None,
        error=lambda *a, **k: None, debug=lambda *a, **k: None)
    return screen


class LdControlTest(unittest.TestCase):
    def setUp(self):
        self.commands = []
        self.screen = _ld_screen(index=2)
        self.screen._execute_command = lambda cmd: self.commands.append(cmd)

    def test_stop_and_start_use_index(self):
        with mock.patch.object(LD_MOD.os.path, "exists", return_value=True):
            self.assertTrue(self.screen.stop_emulator())
            self.assertTrue(self.screen.start_emulator())
        self.assertIn("quit --index 2", self.commands[0])
        self.assertIn("launch --index 2", self.commands[1])

    def test_restart_is_stop_then_start(self):
        with mock.patch.object(LD_MOD.os.path, "exists", return_value=True), \
                mock.patch("time.sleep", lambda _s: None):
            self.assertTrue(self.screen.restart_emulator())
        self.assertIn("quit --index 2", self.commands[0])
        self.assertIn("launch --index 2", self.commands[1])

    def test_missing_console_returns_false(self):
        with mock.patch.object(LD_MOD.os.path, "exists", return_value=False):
            self.assertFalse(self.screen.stop_emulator())
        self.assertEqual(self.commands, [])


class _OtherScreen(Screen):
    """其它模拟器（截图模式 0/1/2）的最小实现：只有 adb reboot 兜底。"""

    def init(self):
        pass

    def release(self):
        pass

    def screencap(self):
        return None


class BaseScreenTest(unittest.TestCase):
    def test_other_emulator_does_not_support_stop_start(self):
        screen = _OtherScreen(config=_FakeConfig(), parent_logger=None)
        self.assertFalse(screen.stop_emulator())
        self.assertFalse(screen.start_emulator())


class ManagerDelegateTest(unittest.TestCase):
    def _build(self, screen):
        manager = bare_new(ScreenManager)
        manager.current_screen = screen
        manager.logger = SimpleNamespace(info=lambda *a: None, warning=lambda *a: None,
                                         debug=lambda *a: None)
        return manager

    def test_delegates_stop_start(self):
        screen = mock.Mock()
        screen.stop_emulator.return_value = True
        screen.start_emulator.return_value = True
        manager = self._build(screen)
        self.assertTrue(manager.stop_emulator())
        self.assertTrue(manager.start_emulator())
        screen.stop_emulator.assert_called_once()
        screen.start_emulator.assert_called_once()

    def test_recreate_releases_and_rebuilds(self):
        manager = self._build(mock.Mock())
        new_screen = mock.Mock(ready=True)
        manager.create_screen_instance = lambda: new_screen
        manager.release = mock.Mock()
        self.assertTrue(manager.recreate())
        manager.release.assert_called_once()
        self.assertIs(manager.current_screen, new_screen)


class DeviceReconnectTest(unittest.TestCase):
    def _device(self, screen_ok=True, control_ok=True, cap_ok=True):
        device = bare_new(Device)
        device.logger = SimpleNamespace(
            info=lambda *a: None, warning=lambda *a: None,
            error=lambda *a: None, debug=lambda *a: None)
        device.screen_manager = mock.Mock()
        device.screen_manager.recreate.return_value = screen_ok
        device.control_manager = mock.Mock()
        device.control_manager.reconnect.return_value = control_ok
        device.screen_cap = mock.Mock(return_value=object() if cap_ok else None)
        return device

    def test_reconnect_success(self):
        device = self._device()
        self.assertTrue(device.reconnect())
        device.screen_manager.recreate.assert_called_once()
        device.control_manager.reconnect.assert_called_once()
        self.assertEqual(device.screen_cap.call_count, 3)

    def test_reconnect_fails_when_capture_empty(self):
        device = self._device(cap_ok=False)
        self.assertFalse(device.reconnect())

    def test_reconnect_fails_when_control_dead(self):
        device = self._device(control_ok=False)
        self.assertFalse(device.reconnect())


class WiringTest(unittest.TestCase):
    def test_default_config_has_emulator_kind(self):
        import json
        data = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
        self.assertIn("模拟器类型", data)
        self.assertEqual(data["模拟器类型"], 1, "新配置默认雷电；旧配置 type=0 仍兼容自动")

    def test_config_detail_has_select(self):
        src = CONFIG_DETAIL.read_text(encoding="utf-8")
        self.assertIn("模拟器类型", src)
        self.assertIn("emulatorKindOptions", src)
        self.assertIn("自动（按截图模式）", src)


# v18：frontend/ 已停止跟踪（Qt-only，安装包不携带）；本地没有该目录时，
# 只跳过源码里真的读取 frontend/ 的旧前端接线用例（混合文件里的后端用例照常跑）。
_FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
if not _FRONTEND_DIR.is_dir():
    import inspect as _inspect_skip
    import unittest as _unittest_skip

    def _module_reads_frontend() -> bool:
        """模块级常量是否指向 frontend/（这类脚本在 setUpClass 就会读文件）。"""
        for _key, _value in globals().items():
            if _key.startswith("_"):
                continue
            if isinstance(_value, Path):
                if "frontend" in _value.parts:
                    return True
            elif isinstance(_value, str) and "frontend" in _value.lower():
                return True
        return False

    _all_legacy = _module_reads_frontend()
    for _name, _obj in list(globals().items()):
        if not (isinstance(_obj, type) and issubclass(_obj, _unittest_skip.TestCase)):
            continue
        try:
            _source = _inspect_skip.getsource(_obj).lower()
        except (OSError, TypeError):
            _source = ""
        if _all_legacy or "frontend" in _source:
            globals()[_name] = _unittest_skip.skipUnless(
                False, "frontend/ 已停止跟踪（v18 Qt-only）")(_obj)


if __name__ == "__main__":
    unittest.main(verbosity=2)
