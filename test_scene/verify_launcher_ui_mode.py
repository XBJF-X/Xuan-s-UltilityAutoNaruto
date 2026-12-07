# -*- coding: utf-8 -*-
"""Launcher 的 UI 后端选择与"关闭 UI"回归（M4.0）。

背景：v0.18 起 Qt UI 是正式入口（``launcher.py`` 用子进程拉起
``python -m ui.main --port N``），pywebview 只作为回滚通道保留。这里钉住：

1. **选择顺序**：环境变量 ``XUAN_UI`` > ``setting.ini [助手设置] UI后端`` > 默认 ``qt``；
   非法值一律回落到 ``qt``（不能因为配置写错就起不来）。
2. **关闭逻辑兼容两种句柄**：pywebview 窗口走 ``destroy()``，Qt UI 子进程走
   ``terminate()``；更新重启与 ``--autoclose`` 都依赖它。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

_ENV_KEY = "XUAN_UI"


class _FakeHandle:
    def __init__(self, has_destroy: bool = False) -> None:
        self.destroyed = 0
        self.terminated = 0
        if has_destroy:
            self.destroy = self._destroy

    def _destroy(self) -> None:
        self.destroyed += 1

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

    def test_default_is_qt(self):
        self.assertEqual(self.launcher._ui_mode(self._tmp.name), "qt")

    def test_env_override(self):
        os.environ[_ENV_KEY] = "vue"
        self.assertEqual(self.launcher._ui_mode(self._tmp.name), "vue")
        os.environ[_ENV_KEY] = "QT"
        self.assertEqual(self.launcher._ui_mode(self._tmp.name), "qt",
                         "环境变量应大小写不敏感")

    def test_ini_value(self):
        base = self._write_ini("vue")
        self.assertEqual(self.launcher._ui_mode(base), "vue")

    def test_ini_invalid_falls_back_to_qt(self):
        base = self._write_ini("webview")
        self.assertEqual(self.launcher._ui_mode(base), "qt",
                         "非法值必须回落 qt，否则程序起不来")

    def test_env_beats_ini(self):
        base = self._write_ini("vue")
        os.environ[_ENV_KEY] = "qt"
        self.assertEqual(self.launcher._ui_mode(base), "qt")

    def test_close_ui_prefers_destroy(self):
        handle = _FakeHandle(has_destroy=True)
        self.launcher._close_ui(handle)
        self.assertEqual(handle.destroyed, 1)
        self.assertEqual(handle.terminated, 0, "pywebview 窗口不该被 terminate")

    def test_close_ui_uses_terminate_for_process(self):
        handle = _FakeHandle()
        self.launcher._close_ui(handle)
        self.assertEqual(handle.terminated, 1)

    def test_close_ui_on_none_is_safe(self):
        self.launcher._close_ui(None)   # 不抛异常即可

    def test_single_instance_signature_has_force_restart(self):
        """启动幂等：`ensure_single_instance` 必须支持 force_restart 开关。"""
        import inspect

        params = inspect.signature(self.launcher.ensure_single_instance).parameters
        self.assertIn("force_restart", params)
        self.assertFalse(params["force_restart"].default,
                         "默认必须是幂等（不杀旧进程）")

    def test_single_instance_exits_without_killing(self):
        """存活实例存在时：直接 sys.exit(0)，不调用 kill_process。"""
        import io
        from contextlib import redirect_stdout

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

    def test_force_restart_kills_old_process(self):
        import io
        from contextlib import redirect_stdout

        base = self._write_pid_file(os.getpid())
        killed: list[int] = []
        originals = (self.launcher.kill_process, self.launcher._tasklist_image,
                     self.launcher._remove_pid_file, self.launcher.time.sleep,
                     self.launcher._ensure_default_port_free)
        self.launcher.kill_process = lambda pid: killed.append(pid)
        self.launcher._tasklist_image = lambda pid: "xuan.exe"
        self.launcher._remove_pid_file = lambda _b: None
        self.launcher.time = type("T", (), {"sleep": staticmethod(lambda _s: None)})
        self.launcher._ensure_default_port_free = lambda: None
        try:
            with redirect_stdout(io.StringIO()):
                self.launcher.ensure_single_instance(base, interactive=True,
                                                     force_restart=True)
            self.assertEqual(killed, [os.getpid()], "--force-restart 应杀掉旧进程")
        finally:
            (self.launcher.kill_process, self.launcher._tasklist_image,
             self.launcher._remove_pid_file, self.launcher.time,
             self.launcher._ensure_default_port_free) = originals

    def _write_pid_file(self, pid: int) -> str:
        base = self._tmp.name
        with open(os.path.join(base, "xuan.pid"), "w", encoding="utf-8") as f:
            f.write(str(pid))
        return base


if __name__ == "__main__":
    unittest.main(verbosity=2)
