# -*- coding: utf-8 -*-
"""P8 静态护栏：所有生产 console 子进程统一经过 xuan_process 隐藏窗口 helper。"""
from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PROD_DIRS = ("backend", "ui", "scripts", "build")
SKIP_PARTS = {"__pycache__", "runtime", "release", "dist", "out", "archive"}
DIRECT_ATTRS = {"run", "Popen", "call", "check_output", "check_call"}


def _production_files():
    for name in PROD_DIRS:
        base = ROOT / name
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            if any(part in SKIP_PARTS for part in path.relative_to(ROOT).parts):
                continue
            yield path
    yield ROOT / "launcher.py"


class SubprocessHygieneTest(unittest.TestCase):
    def test_no_direct_console_subprocess_calls(self):
        bad = []
        for path in _production_files():
            if not path.is_file():
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError as e:
                self.fail(f"{path.relative_to(ROOT)} 语法错误: {e}")
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if (isinstance(func, ast.Attribute)
                        and isinstance(func.value, ast.Name)
                        and func.value.id == "subprocess"
                        and func.attr in DIRECT_ATTRS):
                    bad.append(f"{path.relative_to(ROOT)}:{node.lineno} "
                               f"subprocess.{func.attr}")
        self.assertEqual(bad, [], f"存在绕过 xuan_process 的隐藏窗口子进程: {bad}")

    def test_runtime_layers_use_shared_helper(self):
        targets = [
            "backend/runtime/app_launcher.py",
            "backend/runtime_info.py",
            "backend/services/notify_service.py",
            "backend/services/task_scheduler.py",
            "backend/core/emulator_control.py",
            "backend/core/legacy/Control/MiniTouch.py",
            "build/build_release.py",
            "scripts/verify_packaged_ocr_worker.py",
        ]
        for rel in targets:
            src = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("xuan_process", src, f"{rel} 未使用隐藏窗口 helper")

    def test_helper_sets_create_no_window_on_windows(self):
        import xuan_process as xp
        with mock.patch.object(xp.subprocess, "run", return_value=object()) as run:
            xp.run_hidden(["adb", "devices"], capture_output=True, timeout=1)
        flags = run.call_args.kwargs.get("creationflags", 0)
        if xp.IS_WINDOWS:
            self.assertTrue(flags & xp.CREATE_NO_WINDOW)
        with mock.patch.object(xp.subprocess, "Popen", return_value=object()) as pop:
            xp.popen_hidden(["adb", "devices"])
        flags = pop.call_args.kwargs.get("creationflags", 0)
        if xp.IS_WINDOWS:
            self.assertTrue(flags & xp.CREATE_NO_WINDOW)

    def test_minitouch_proxy_preserves_hidden_flag_for_minidevice(self):
        rel = "backend/core/legacy/Control/MiniTouch.py"
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        calls = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "hidden_creationflags"]
        self.assertTrue(calls, "MiniTouch Popen 代理必须为 minidevice 子进程补隐藏窗口标志")


if __name__ == "__main__":
    unittest.main(verbosity=2)
