# -*- coding: utf-8 -*-
"""launcher 的任务计划唤醒分支 + Qt UI --tray 接线回归（不创建真实任务计划）。"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("XUAN_TEST_ISOLATION", "1")
os.environ.setdefault("XUAN_SCHEDULE_TASK_BACKEND", "fake")


class _FakeProc:
    def __init__(self, pid=4321, exit_code=None):
        self.pid = pid
        self.exit_code = exit_code

    def poll(self):
        return self.exit_code


class WakeEntryLookupTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.cfg = self.base / "config"
        self.cfg.mkdir()
        self.entry = {
            "id": "abc123def456", "mode": "once", "at": "2026-12-16 07:30",
            "start_scheduler": False, "created_at": "2026-12-15 20:00:00",
        }
        (self.cfg / "Config_1.json").write_text(json.dumps({
            "配置文件版本": "V3", "用户名": "A", "预约启动": [self.entry],
        }, ensure_ascii=False), encoding="utf-8")
        (self.cfg / "Config_2.json").write_text(json.dumps({
            "配置文件版本": "V3", "用户名": "B", "预约启动": [],
        }, ensure_ascii=False), encoding="utf-8")
        (self.cfg / "broken.json").write_text("{not json", encoding="utf-8")

    def test_finds_entry_in_owning_config(self):
        import launcher

        found = launcher._find_schedule_entry(str(self.base), "abc123def456")
        self.assertIsNotNone(found)
        self.assertEqual(found[0], "Config_1")
        self.assertEqual(found[1]["id"], "abc123def456")
        self.assertIsNone(launcher._find_schedule_entry(str(self.base), "missing"))
        self.assertIsNone(launcher._find_schedule_entry(str(self.base), ""))

    def test_v18_data_config_layout(self):
        import launcher

        base2 = self.base / "installed"
        data_cfg = base2 / "data" / "config"
        data_cfg.mkdir(parents=True)
        (data_cfg / "Config_7.json").write_text(json.dumps({
            "配置文件版本": "V3", "预约启动": [
                {"id": "v18entry0001", "mode": "daily", "at": "2026-12-17 08:00"},
            ],
        }), encoding="utf-8")
        found = launcher._find_schedule_entry(str(base2), "v18entry0001")
        self.assertIsNotNone(found)
        self.assertEqual(found[0], "Config_7")


class ScheduledWakeLauncherTest(unittest.TestCase):
    def setUp(self):
        import launcher

        self.launcher = launcher
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        cfg = self.base / "config"
        cfg.mkdir()
        (cfg / "Config_1.json").write_text(json.dumps({
            "配置文件版本": "V3", "用户名": "A",
            "预约启动": [{"id": "entry0000001", "mode": "once",
                          "at": "2026-12-16 07:30"}],
        }), encoding="utf-8")
        self._patches = [
            mock.patch.object(launcher, "get_base_dir", return_value=str(self.base)),
            mock.patch.object(launcher, "_setup_launcher_logging",
                              return_value=str(self.base / "log")),
            mock.patch.object(launcher, "_scheduled_wake_mutex",
                              lambda: contextlib.nullcontext()),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def test_missing_entry_exits_without_spawn(self):
        with mock.patch.object(self.launcher.subprocess, "Popen") as popen:
            code = self.launcher._run_scheduled_wake("notfound")
        self.assertEqual(code, 0)
        popen.assert_not_called()

    def test_empty_entry_returns_2(self):
        with mock.patch.object(self.launcher.subprocess, "Popen") as popen:
            self.assertEqual(self.launcher._run_scheduled_wake(""), 2)
        popen.assert_not_called()

    def test_existing_instance_exits_silently_without_raise(self):
        (self.base / "xuan.pid").write_text(str(os.getpid()), encoding="utf-8")
        with mock.patch.object(self.launcher, "_existing_instance_pid",
                               return_value=1234), \
                mock.patch.object(self.launcher, "_notify_existing_ui") as notify, \
                mock.patch.object(self.launcher.subprocess, "Popen") as popen:
            code = self.launcher._run_scheduled_wake("entry0000001")
        self.assertEqual(code, 0)
        popen.assert_not_called()
        notify.assert_not_called()

    def test_spawns_normal_launcher_with_env_dev(self):
        seen = {}

        def fake_popen(cmd, **kwargs):
            seen["cmd"] = list(cmd)
            seen["kwargs"] = kwargs
            return _FakeProc(pid=777)

        with mock.patch.object(self.launcher, "_existing_instance_pid",
                               side_effect=[None, 777]), \
                mock.patch.object(self.launcher.subprocess, "Popen",
                                  side_effect=fake_popen):
            code = self.launcher._run_scheduled_wake("entry0000001")
        self.assertEqual(code, 0)
        cmd = seen["cmd"]
        self.assertEqual(cmd[0], sys.executable)
        self.assertTrue(cmd[1].endswith("launcher.py"),
                        "子进程必须是正常 launcher，而不是自己带 --scheduled-wake")
        self.assertNotIn("--scheduled-wake", cmd)
        env = seen["kwargs"]["env"]
        self.assertEqual(env.get("XUAN_SCHEDULED_WAKE"), "1")
        self.assertEqual(env.get("XUAN_SCHEDULED_WAKE_ENTRY"), "entry0000001")
        self.assertEqual(seen["kwargs"]["cwd"], str(self.base))
        self.assertEqual(seen["kwargs"]["stdin"], self.launcher.subprocess.DEVNULL)
        self.assertEqual(seen["kwargs"]["stdout"], self.launcher.subprocess.DEVNULL)
        self.assertEqual(seen["kwargs"]["stderr"], self.launcher.subprocess.DEVNULL)
        self.assertTrue(seen["kwargs"].get("close_fds"))

    def test_spawns_xuan_exe_when_installed(self):
        exe = self.base / "Xuan.exe"
        exe.write_bytes(b"stub")
        seen = {}

        def fake_popen(cmd, **kwargs):
            seen["cmd"] = list(cmd)
            seen["kwargs"] = kwargs
            return _FakeProc(pid=555)

        with mock.patch.object(self.launcher, "_existing_instance_pid",
                               side_effect=[None, 555]), \
                mock.patch.object(self.launcher.subprocess, "Popen",
                                  side_effect=fake_popen):
            code = self.launcher._run_scheduled_wake("entry0000001")
        self.assertEqual(code, 0)
        self.assertEqual(seen["cmd"], [str(exe)])
        self.assertEqual(seen["kwargs"]["env"].get("XUAN_SCHEDULED_WAKE"), "1")

    def test_spawn_failure_returns_1(self):
        with mock.patch.object(self.launcher, "_existing_instance_pid",
                               return_value=None), \
                mock.patch.object(self.launcher.subprocess, "Popen",
                                  side_effect=OSError("boom")):
            code = self.launcher._run_scheduled_wake("entry0000001")
        self.assertEqual(code, 1)

    def test_main_dispatches_scheduled_wake_flag(self):
        with mock.patch.object(self.launcher, "_run_scheduled_wake",
                               return_value=7) as run, \
                mock.patch.object(sys, "argv", ["Xuan.exe", "--scheduled-wake", "e1"]):
            self.assertEqual(self.launcher.main(), 7)
            run.assert_called_once_with("e1")
        with mock.patch.object(self.launcher, "_run_scheduled_wake",
                               return_value=8) as run, \
                mock.patch.object(sys, "argv", ["Xuan.exe", "--scheduled-wake=e2"]):
            self.assertEqual(self.launcher.main(), 8)
            run.assert_called_once_with("e2")

class NormalWakeLaunchWiringTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        # 供 _apply_v18_env 使用的最小 V18 状态
        state = self.base / "state"
        state.mkdir()
        (state / "install.json").write_text(json.dumps({
            "app": {"slot": "app-0.18.4", "version": "0.18.4"},
            "active": {"app": "app-0.18.4"},
        }), encoding="utf-8")

    def test_start_qt_ui_adds_tray_only_in_wake_mode(self):
        import launcher

        captured = []

        def fake_popen(cmd, **kwargs):
            captured.append(list(cmd))
            return _FakeProc()

        with mock.patch.object(launcher.subprocess, "Popen",
                               side_effect=fake_popen):
            launcher._start_qt_ui(str(self.base), "python.exe", "", 4199)
            launcher._start_qt_ui(str(self.base), "python.exe", "", 4200,
                                  tray=True)
        self.assertEqual(len(captured), 2)
        self.assertNotIn("--tray", captured[0])
        self.assertIn("--tray", captured[1])
        self.assertEqual(captured[1][-1], "--tray")

    def test_ensure_single_instance_silent_when_wake_notify_disabled(self):
        import launcher

        (self.base / "xuan.pid").write_text(str(os.getpid()), encoding="utf-8")
        notified = []
        with mock.patch.object(launcher, "_pid_is_alive", return_value=True), \
                mock.patch.object(launcher, "_tasklist_image", return_value="Xuan.exe"), \
                mock.patch.object(launcher, "_notify_existing_ui",
                                  side_effect=lambda: notified.append(1) or True), \
                mock.patch.object(launcher, "_remove_pid_file"), \
                mock.patch.object(launcher, "kill_process") as kill:
            with self.assertRaises(SystemExit) as ctx:
                launcher.ensure_single_instance(
                    str(self.base), notify_existing=False)
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(notified, [])
        kill.assert_not_called()

    def test_ensure_single_instance_accepts_python_in_wake_mode(self):
        import launcher

        (self.base / "xuan.pid").write_text(str(os.getpid()), encoding="utf-8")
        old = os.environ.get("XUAN_SCHEDULED_WAKE")
        os.environ["XUAN_SCHEDULED_WAKE"] = "1"
        try:
            with mock.patch.object(launcher, "_pid_is_alive", return_value=True), \
                    mock.patch.object(launcher, "_tasklist_image",
                                      return_value="python.exe"), \
                    mock.patch.object(launcher, "_notify_existing_ui") as notify, \
                    mock.patch.object(launcher, "_remove_pid_file"), \
                    mock.patch.object(launcher, "kill_process") as kill:
                with self.assertRaises(SystemExit) as ctx:
                    launcher.ensure_single_instance(
                        str(self.base), notify_existing=False)
            self.assertEqual(ctx.exception.code, 0)
            notify.assert_not_called()
            kill.assert_not_called()
        finally:
            if old is None:
                os.environ.pop("XUAN_SCHEDULED_WAKE", None)
            else:
                os.environ["XUAN_SCHEDULED_WAKE"] = old

    def test_run_wires_wake_env_to_notify_and_tray(self):
        src = (ROOT / "launcher.py").read_text(encoding="utf-8")
        self.assertIn('scheduled_wake = os.environ.get("XUAN_SCHEDULED_WAKE") == "1"',
                      src)
        self.assertIn("notify_existing=not scheduled_wake", src)
        self.assertIn("tray=scheduled_wake", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
