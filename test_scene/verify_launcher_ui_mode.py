# -*- coding: utf-8 -*-
"""Launcher 的 UI 后端与"关闭 UI"回归（M4.0 / U4b）。

背景：v0.18 起 **Qt 是唯一界面**（``launcher.py`` 用子进程拉起
``python -m ui.main --port N``）；Vue/pywebview 回退已在 U4b 移除：

1. ``_ui_mode()`` 永远返回 ``qt``（旧的 ``XUAN_UI=vue`` / setting.ini 配置被忽略，
   不能因为旧配置就起不来，也不能真的去起已经删掉的 Vue 界面）；
2. ``_close_ui`` 只处理 Qt 子进程（``terminate()``）；
3. 启动幂等（``ensure_single_instance``）不变。
"""
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

_ENV_KEY = "XUAN_UI"


class _FakeHandle:
    def __init__(self) -> None:
        self.terminated = 0

    def terminate(self) -> None:
        self.terminated += 1


class LauncherUiModeTest(unittest.TestCase):

    def setUp(self):
        import launcher

        self.launcher = launcher
        self._saved = os.environ.get(_ENV_KEY)
        os.environ.pop(_ENV_KEY, None)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        if self._saved is None:
            os.environ.pop(_ENV_KEY, None)
        else:
            os.environ[_ENV_KEY] = self._saved

    def _write_ini(self, value: str) -> str:
        ini = Path(self._tmp.name) / "setting.ini"
        ini.write_text(f"[助手设置]\nUI后端 = {value}\n", encoding="utf-8")
        return str(Path(self._tmp.name))

    # ---- UI 模式（v0.18 Qt-only）----
    def test_default_is_qt(self):
        self.assertEqual(self.launcher._ui_mode(self._tmp.name), "qt")

    def test_legacy_vue_env_is_ignored(self):
        os.environ[_ENV_KEY] = "vue"
        self.assertEqual(self.launcher._ui_mode(self._tmp.name), "qt",
                         "v0.18 已移除 Vue 回退，旧环境变量必须被忽略")

    def test_legacy_vue_ini_is_ignored(self):
        base = self._write_ini("vue")
        self.assertEqual(self.launcher._ui_mode(base), "qt")

    def test_invalid_value_falls_back_to_qt(self):
        base = self._write_ini("webview")
        self.assertEqual(self.launcher._ui_mode(base), "qt")

    # ---- 关闭 UI ----
    def test_close_ui_uses_terminate(self):
        handle = _FakeHandle()
        self.launcher._close_ui(handle)
        self.assertEqual(handle.terminated, 1)

    def test_close_ui_on_none_is_safe(self):
        self.launcher._close_ui(None)   # 不抛异常即可

    def test_launcher_has_no_vue_fallback(self):
        """U4b：launcher 源码不得再引用 pywebview / Vue 回退。"""
        src = (_PROJECT_ROOT / "launcher.py").read_text(encoding="utf-8")
        for marker in ("import webview", "vue_ready", "回退 Vue 界面"):
            self.assertNotIn(marker, src, f"launcher 仍含 Vue 回退痕迹：{marker}")

    def test_rollback_verification_does_not_require_target_version(self):
        """回滚的 envelope 是新版本 manifest，target 是旧版本，不能强制版本相等。"""
        import inspect
        sig = inspect.signature(self.launcher._verify_staged_manifest)
        self.assertTrue(sig.parameters["expect_version"].default)
        src = inspect.getsource(self.launcher._apply_v18_rollback)
        self.assertIn("expect_version=False", src)
        self.assertIn('app_state["version"]', src)

    def test_start_qt_ui_hides_console_window(self):
        """Qt UI 子进程必须 CREATE_NO_WINDOW，否则会多一个空白命令行窗口。"""
        import subprocess

        captured = {}

        class _FakeProc:
            pid = 1234

        def _fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured.update(kwargs)
            return _FakeProc()

        with mock.patch.object(self.launcher.subprocess, "Popen",
                               side_effect=_fake_popen):
            proc = self.launcher._start_qt_ui(
                self._tmp.name, "python.exe", "", 4199)
        self.assertIsNotNone(proc)
        self.assertEqual(captured.get("creationflags"),
                         getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertIs(captured.get("stdout"), subprocess.DEVNULL)
        self.assertIs(captured.get("stderr"), subprocess.DEVNULL)

    def test_stop_adb_server_hides_console_window(self):
        """退出时 adb kill-server 不能弹黑框：Windowed launcher 必须 CREATE_NO_WINDOW。"""
        import subprocess

        captured = {}

        class _Result:
            returncode = 0
            stdout = ""
            stderr = ""

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured.update(kwargs)
            return _Result()

        with mock.patch.object(self.launcher.subprocess, "run",
                               side_effect=_fake_run):
            self.launcher.stop_adb_server(self._tmp.name)
        self.assertEqual(captured.get("cmd", [])[1:], ["kill-server"])
        self.assertEqual(captured.get("creationflags"),
                         getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertTrue(captured.get("creationflags"), "Windows 下必须非 0")

    # ---- 启动幂等 ----
    def test_single_instance_signature_has_force_restart(self):
        """启动幂等：`ensure_single_instance` 必须支持 force_restart 开关。"""
        import inspect

        params = inspect.signature(self.launcher.ensure_single_instance).parameters
        self.assertIn("force_restart", params)
        self.assertFalse(params["force_restart"].default,
                         "默认必须是幂等（不杀旧进程）")

    def test_single_instance_exits_without_killing(self):
        """存活实例存在时：直接 sys.exit(0)，不调用 kill_process。"""
        base = self._write_pid_file(os.getpid())      # 用当前进程当"旧实例"
        killed: list[int] = []
        notified: list[int] = []
        originals = (self.launcher.kill_process, self.launcher._notify_existing_ui,
                     self.launcher._tasklist_image, self.launcher._remove_pid_file)
        self.launcher.kill_process = lambda pid: killed.append(pid)
        self.launcher._notify_existing_ui = lambda: notified.append(1) or True
        self.launcher._tasklist_image = lambda pid: "xuan.exe"
        self.launcher._remove_pid_file = lambda _b: None
        try:
            with self.assertRaises(SystemExit) as ctx, redirect_stdout(io.StringIO()):
                self.launcher.ensure_single_instance(base, interactive=True)
            self.assertEqual(ctx.exception.code, 0, "幂等退出码应为 0")
            self.assertEqual(killed, [], "默认不该杀旧进程")
            self.assertEqual(notified, [1], "应通知已有窗口置前")
        finally:
            (self.launcher.kill_process, self.launcher._notify_existing_ui,
             self.launcher._tasklist_image, self.launcher._remove_pid_file) = originals

    def _write_pid_file(self, pid: int) -> str:
        base = self._tmp.name
        # launcher 读取的是 <base>/xuan.pid（不是 log/ 下）
        Path(base, "xuan.pid").write_text(str(pid), encoding="utf-8")
        return base


if __name__ == "__main__":
    unittest.main(verbosity=2)
