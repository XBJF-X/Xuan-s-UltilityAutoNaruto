# -*- coding: utf-8 -*-
"""launcher 进程安全：默认端口精确归属、bundled adb、无窗口 helper 回归。"""
from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import launcher  # noqa: E402
import xuan_process as xp  # noqa: E402


class XuanProcessHelperTest(unittest.TestCase):
    def test_run_hidden_adds_no_window_and_custom_flags(self):
        captured = {}
        fake = SimpleNamespace(returncode=0, stdout="ok", stderr="")

        def fake_run(args, **kwargs):
            captured["args"] = args
            captured.update(kwargs)
            return fake

        with mock.patch("xuan_process.subprocess.run", side_effect=fake_run):
            result = xp.run_hidden(["tool", "--x"], capture_output=True,
                                   creationflags=0x100)
        self.assertIs(result, fake)
        self.assertEqual(captured["args"], ["tool", "--x"])
        expected = 0x100 | (xp.CREATE_NO_WINDOW if xp.IS_WINDOWS else 0)
        self.assertEqual(captured["creationflags"], expected)
        self.assertTrue(captured["capture_output"])

    def test_popen_hidden_adds_no_window(self):
        captured = {}
        fake = SimpleNamespace(pid=123)

        def fake_popen(args, **kwargs):
            captured["args"] = args
            captured.update(kwargs)
            return fake

        with mock.patch("xuan_process.subprocess.Popen", side_effect=fake_popen):
            proc = xp.popen_hidden(["tool", "arg"])
        self.assertIs(proc, fake)
        self.assertEqual(captured["creationflags"],
                         xp.CREATE_NO_WINDOW if xp.IS_WINDOWS else 0)

    def test_launcher_has_no_direct_console_subprocess_calls(self):
        tree = ast.parse((ROOT / "launcher.py").read_text(encoding="utf-8"))
        bad = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "subprocess"
                    and func.attr in ("run", "Popen", "call", "check_output",
                                      "check_call")):
                bad.append((node.lineno, func.attr))
        self.assertEqual(bad, [], f"launcher 仍直接调用 subprocess: {bad}")

    def test_packaging_includes_shared_process_helper(self):
        spec = (ROOT / "build" / "launcher.spec").read_text(encoding="utf-8")
        builder = (ROOT / "build" / "build_release.py").read_text(encoding="utf-8")
        self.assertIn('"xuan_process"', spec)
        self.assertIn("xuan_process.py", builder)


class LauncherProcessSafetyTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        (self.base / "state").mkdir()

    def _write_record(self, *, pid=777, port=4199, py=None, base=None):
        payload = {
            "pid": pid,
            "port": port,
            "runtime_python": str(py or (self.base / "runtime" / "python.exe")),
            "base_dir": os.path.normcase(os.path.abspath(str(base or self.base))),
        }
        (self.base / "state" / "backend_process.json").write_text(
            json.dumps(payload), encoding="utf-8")
        return payload

    def test_find_listener_pid_matches_exact_port_only(self):
        netstat = "\n".join([
            "Proto  Local Address          Foreign Address        State           PID",
            "TCP    127.0.0.1:41990        0.0.0.0:0              LISTENING       111",
            "TCP    127.0.0.1:4198         0.0.0.0:0              LISTENING       222",
            "TCP    127.0.0.1:4199         0.0.0.0:0              LISTENING       333",
            "TCP    127.0.0.1:4300         127.0.0.1:50000        ESTABLISHED     333",
        ])
        with mock.patch.object(launcher.xp, "run_hidden",
                               return_value=SimpleNamespace(stdout=netstat)):
            self.assertEqual(launcher._find_listener_pid(4199), 333)
            self.assertEqual(launcher._find_listener_pid(41990), 111)
            self.assertIsNone(launcher._find_listener_pid(4197))

    def test_unknown_port_owner_is_not_killed(self):
        killed = []
        with mock.patch.object(launcher, "_find_listener_pid", return_value=777), \
                mock.patch.object(launcher, "kill_process",
                                  side_effect=killed.append):
            launcher._ensure_default_port_free(str(self.base))
        self.assertEqual(killed, [], "没有归属记录时绝不能杀无关 Python 进程")

    def test_owned_orphan_requires_matching_command_line(self):
        runtime = self.base / "runtime" / "python.exe"
        runtime.parent.mkdir(parents=True)
        runtime.write_bytes(b"")
        rec = self._write_record(py=runtime)
        self.assertTrue(launcher._backend_process_owned(777, str(self.base), rec) is False,
                        "未取到身份/命令行时必须 fail-safe")
        with mock.patch.object(launcher.xp, "process_command_line",
                               return_value='"C:\\other\\python.exe" -m uvicorn backend.main:app'), \
                mock.patch.object(launcher, "_tasklist_image", return_value="python.exe"):
            self.assertFalse(launcher._backend_process_owned(777, str(self.base), rec))
        with mock.patch.object(launcher.xp, "process_command_line",
                               return_value=f'"{runtime}" -m uvicorn backend.main:app --port 4199'), \
                mock.patch.object(launcher, "_tasklist_image", return_value="python.exe"):
            self.assertTrue(launcher._backend_process_owned(777, str(self.base), rec))
        with mock.patch.object(launcher.xp, "process_command_line",
                               return_value=f'"{runtime}" -m uvicorn backend.main:app --port 4199'), \
                mock.patch.object(launcher, "_tasklist_image", return_value="notepad.exe"):
            self.assertFalse(launcher._backend_process_owned(777, str(self.base), rec))

    def test_ensure_port_terminates_only_verified_orphan(self):
        runtime = self.base / "runtime" / "python.exe"
        runtime.parent.mkdir(parents=True)
        runtime.write_bytes(b"")
        self._write_record(py=runtime)
        killed = []
        with mock.patch.object(launcher, "_find_listener_pid", return_value=777), \
                mock.patch.object(launcher.xp, "process_command_line",
                                  return_value=f'"{runtime}" -m uvicorn backend.main:app'), \
                mock.patch.object(launcher, "_tasklist_image", return_value="python.exe"), \
                mock.patch.object(launcher, "kill_process",
                                  side_effect=killed.append), \
                mock.patch.object(launcher.time, "sleep"):
            launcher._ensure_default_port_free(str(self.base))
        self.assertEqual(killed, [777])
        # 端口被非本安装进程占用（PID 不同/记录不对应）不杀
        self._write_record(pid=888, py=runtime)
        killed.clear()
        with mock.patch.object(launcher, "_find_listener_pid", return_value=777), \
                mock.patch.object(launcher.xp, "process_command_line",
                                  return_value=f'"{runtime}" -m uvicorn backend.main:app'), \
                mock.patch.object(launcher, "_tasklist_image", return_value="python.exe"), \
                mock.patch.object(launcher, "kill_process",
                                  side_effect=killed.append):
            launcher._ensure_default_port_free(str(self.base))
        self.assertEqual(killed, [])

    def test_start_backend_records_identity(self):
        proc = SimpleNamespace(pid=4321)
        log_dir = self.base / "logs"
        log_dir.mkdir(exist_ok=True)
        with mock.patch.object(launcher, "find_available_port", return_value=4201), \
                mock.patch.object(launcher.xp, "popen_hidden", return_value=proc):
            got_proc, log_file, port = launcher.start_backend(
                str(self.base), "py.exe", "", str(log_dir))
        try:
            self.assertIs(got_proc, proc)
            self.assertEqual(port, 4201)
            rec = json.loads((self.base / "state" / "backend_process.json")
                             .read_text(encoding="utf-8"))
            self.assertEqual(rec["pid"], 4321)
            self.assertEqual(rec["port"], 4201)
            self.assertTrue(os.path.isabs(rec["runtime_python"]))
        finally:
            log_file.close()

    def test_find_bundled_adb_v18_runtime_layout(self):
        adb = (self.base / "runtime" / "Lib" / "site-packages" / "adbutils"
               / "binaries" / "adb.exe")
        adb.parent.mkdir(parents=True)
        adb.write_bytes(b"fake-adb")
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(launcher.sys, "path", []):
            os.environ.pop("ADBUTILS_ADB_PATH", None)
            found = launcher._find_bundled_adb(str(self.base))
        self.assertEqual(found, str(adb))

    def test_stop_adb_server_skips_when_bundled_missing(self):
        with mock.patch.object(launcher, "_find_bundled_adb", return_value=""), \
                mock.patch.object(launcher.xp, "run_hidden") as runner:
            launcher.stop_adb_server(str(self.base))
        runner.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
