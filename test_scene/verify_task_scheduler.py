# -*- coding: utf-8 -*-
"""Windows 任务计划接入回归（不创建真实任务计划）。

覆盖：
* 任务 XML：once/daily 触发器、当前用户交互令牌、最低权限、StartWhenAvailable、
  WakeToRun、1 分钟执行时限、动作 `--scheduled-wake <id>`、工作目录、XML 转义；
* 唤醒命令：安装版 Xuan.exe / 开发版 pythonw + launcher.py；
* 真实后端（注入 fake runner）：schtasks 创建/删除、PowerShell 查询解析、失败报错、
  临时 XML 清理；
* TaskSchedulerService：注册/删除/状态/缓存/查询失败不伪装/启动对账；
* 测试隔离：XUAN_TEST_ISOLATION 默认 fake；安装器卸载清理前缀任务。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("XUAN_TEST_ISOLATION", "1")
os.environ.setdefault("XUAN_SCHEDULE_TASK_BACKEND", "fake")

from backend.services.task_scheduler import (  # noqa: E402
    TASK_PREFIX, FakeTaskSchedulerBackend, TaskSchedulerError,
    TaskSchedulerService, WindowsTaskSchedulerBackend, build_task_xml,
    get_task_scheduler_service, reset_task_scheduler_service, task_name_for,
    wake_command_for, wake_launcher,
)


class _Res:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _entry(eid="abc123def456", mode="once", at="2026-12-16 07:30", scheduler=False):
    return {
        "id": eid, "mode": mode, "at": at,
        "start_scheduler": scheduler, "created_at": "2026-12-15 20:00:00",
    }


class TaskNameAndXmlTest(unittest.TestCase):
    def test_task_name_prefix_and_sanitize(self):
        self.assertEqual(task_name_for("abc123"), "Xuan-ScheduleStart-abc123")
        self.assertEqual(task_name_for("a b/c"), "Xuan-ScheduleStart-abc")
        self.assertTrue(task_name_for("x").startswith(TASK_PREFIX))
        with self.assertRaises(TaskSchedulerError):
            task_name_for("")

    def test_once_xml(self):
        at = datetime(2026, 12, 16, 7, 30)
        xml = build_task_xml(
            {"mode": "once", "at": at}, user_id=r"DESKTOP\alice",
            command=r"C:\Program Files (x86)\Xuan\Xuan.exe",
            arguments="--scheduled-wake abc123def456",
            working_dir=r"C:\Program Files (x86)\Xuan")
        self.assertIn("<TimeTrigger>", xml)
        self.assertNotIn("<CalendarTrigger>", xml)
        self.assertIn("<StartBoundary>2026-12-16T07:30:00</StartBoundary>", xml)
        self.assertIn("<LogonType>InteractiveToken</LogonType>", xml)
        self.assertIn("<RunLevel>LeastPrivilege</RunLevel>", xml)
        self.assertIn(r"<UserId>DESKTOP\alice</UserId>", xml)
        self.assertIn("<StartWhenAvailable>true</StartWhenAvailable>", xml)
        self.assertIn("<WakeToRun>true</WakeToRun>", xml)
        self.assertIn("<ExecutionTimeLimit>PT1M</ExecutionTimeLimit>", xml)
        self.assertIn("<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>", xml)
        self.assertIn("<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>", xml)
        self.assertIn("<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>", xml)
        self.assertIn("<Command>C:\\Program Files (x86)\\Xuan\\Xuan.exe</Command>", xml)
        self.assertIn(
            "<Arguments>--scheduled-wake abc123def456</Arguments>", xml)
        self.assertIn(
            "<WorkingDirectory>C:\\Program Files (x86)\\Xuan</WorkingDirectory>", xml)
        self.assertIn('encoding="UTF-16"', xml)
        self.assertIn("Xuan-ScheduleStart", task_name_for("abc123def456"))

    def test_daily_xml(self):
        xml = build_task_xml(
            {"mode": "daily", "at": "2026-12-16 07:30"},
            user_id=r"DOM\user", command="cmd.exe",
            arguments="--scheduled-wake x", working_dir="C:\\Xuan")
        self.assertIn("<CalendarTrigger>", xml)
        self.assertNotIn("<TimeTrigger>", xml)
        self.assertIn("<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>", xml)
        self.assertIn("<StartBoundary>2026-12-16T07:30:00</StartBoundary>", xml)

    def test_xml_escapes_user_and_paths(self):
        xml = build_task_xml(
            {"mode": "once", "at": "2026-12-16 07:30"},
            user_id="DOM\\A&B", command=r"C:\A&B\Xuan.exe",
            arguments="--scheduled-wake x", working_dir=r"C:\A&B")
        self.assertIn("DOM\\A&amp;B", xml)
        self.assertIn("C:\\A&amp;B\\Xuan.exe", xml)
        self.assertNotIn("DOM\\A&B", xml)


class WakeCommandTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_installed_uses_xuan_exe(self):
        exe = self.base / "Xuan.exe"
        exe.write_bytes(b"stub")
        command, args, cwd = wake_command_for("id123", base_dir=self.base)
        self.assertEqual(command, str(exe))
        self.assertEqual(args, "--scheduled-wake id123")
        self.assertEqual(cwd, str(self.base))
        cmd2, base_args, _ = wake_launcher(self.base)
        self.assertEqual(cmd2, str(exe))
        self.assertEqual(base_args, [])

    def test_dev_falls_back_to_pythonw_and_launcher(self):
        script = self.base / "launcher.py"
        script.write_text("print('x')", encoding="utf-8")
        bindir = self.base / "bin"
        bindir.mkdir()
        py = bindir / "python.exe"
        pyw = bindir / "pythonw.exe"
        py.write_bytes(b"stub")
        pyw.write_bytes(b"stub")
        command, args, cwd = wake_command_for(
            "id9", base_dir=self.base, python_exe=str(py))
        self.assertEqual(command, str(pyw))
        self.assertIn(str(script), args)
        self.assertIn("--scheduled-wake id9", args)
        self.assertEqual(cwd, str(self.base))

    def test_dev_without_pythonw_uses_python(self):
        (self.base / "launcher.py").write_text("", encoding="utf-8")
        py = self.base / "python.exe"
        py.write_bytes(b"stub")
        command, args, _ = wake_command_for(
            "id9", base_dir=self.base, python_exe=str(py))
        self.assertEqual(command, str(py))
        self.assertIn("--scheduled-wake id9", args)
        self.assertEqual(subprocess.list2cmdline([str(self.base / "launcher.py")]),
                         args.split(" --scheduled-wake")[0])


class WindowsBackendMockTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        (self.base / "Xuan.exe").write_bytes(b"stub")

    def test_create_calls_schtasks_cleans_xml_and_returns(self):
        seen = {}

        def run(args, timeout=20):
            seen["args"] = list(args)
            if "/Create" in args:
                p = Path(args[args.index("/XML") + 1])
                seen["xml_path"] = p
                seen["xml"] = p.read_text(encoding="utf-16")
                seen["exists_during"] = p.exists()
                return _Res(0, "SUCCESS: The scheduled task was created.")
            return _Res(0, "")

        backend = WindowsTaskSchedulerBackend(
            base_dir=self.base, run_fn=run,
            whoami_fn=lambda: r"DESKTOP\alice",
            powershell_fn=lambda: "powershell.exe")
        result = backend.create(_entry())
        self.assertEqual(result["name"], "Xuan-ScheduleStart-abc123def456")
        self.assertEqual(seen["args"][0], "schtasks")
        self.assertIn("/Create", seen["args"])
        self.assertIn("/F", seen["args"])
        self.assertEqual(seen["args"][2], "/TN")
        self.assertEqual(seen["args"][3], "Xuan-ScheduleStart-abc123def456")
        self.assertIn("<Command>" + str(self.base / "Xuan.exe") + "</Command>",
                      seen["xml"])
        self.assertIn("--scheduled-wake abc123def456", seen["xml"])
        self.assertTrue(seen["exists_during"])
        self.assertFalse(seen["xml_path"].exists(), "临时 XML 必须清理")

    def test_create_failure_raises_with_detail_and_cleans_xml(self):
        seen = {}

        def run(args, timeout=20):
            if "/Create" in args:
                seen["xml_path"] = Path(args[args.index("/XML") + 1])
                return _Res(1, "", "ERROR: Access is denied.")
            return _Res(0, "")

        backend = WindowsTaskSchedulerBackend(
            base_dir=self.base, run_fn=run, whoami_fn=lambda: r"DOM\user",
            powershell_fn=lambda: "powershell.exe")
        with self.assertRaises(TaskSchedulerError) as ctx:
            backend.create(_entry())
        self.assertIn("注册 Windows 任务计划失败", str(ctx.exception))
        self.assertIn("Access is denied", str(ctx.exception))
        self.assertFalse(seen["xml_path"].exists())

    def test_list_tasks_parses_json_and_uses_powershell(self):
        seen = {}

        def run(args, timeout=20):
            seen["args"] = list(args)
            return _Res(0, json.dumps([
                {"name": "Xuan-ScheduleStart-abc", "state": "Ready",
                 "last_run": "2026-12-15 07:30:02", "last_task_result": 0,
                 "next_run": "2026-12-16 07:30:00", "missed_runs": 1},
                {"name": "OtherTask", "state": "Ready"},
            ]))

        backend = WindowsTaskSchedulerBackend(
            base_dir=self.base, run_fn=run, whoami_fn=lambda: "DOM\\u",
            powershell_fn=lambda: "powershell.exe")
        tasks = backend.list_tasks()
        self.assertIn("Xuan-ScheduleStart-abc", tasks)
        self.assertNotIn("OtherTask", tasks)
        item = tasks["Xuan-ScheduleStart-abc"]
        self.assertEqual(item["state"], "Ready")
        self.assertEqual(item["last_task_result"], 0)
        self.assertEqual(item["missed_runs"], 1)
        self.assertEqual(item["next_run"], "2026-12-16 07:30:00")
        self.assertIn("-EncodedCommand", seen["args"])
        self.assertEqual(seen["args"][0], "powershell.exe")

    def test_list_tasks_accepts_single_object_and_empty(self):
        def run(args, timeout=20):
            return _Res(0, json.dumps({"name": "Xuan-ScheduleStart-x",
                                       "state": "Disabled"}))

        backend = WindowsTaskSchedulerBackend(
            base_dir=self.base, run_fn=run, whoami_fn=lambda: "u",
            powershell_fn=lambda: "powershell.exe")
        tasks = backend.list_tasks()
        self.assertEqual(tasks["Xuan-ScheduleStart-x"]["state"], "Disabled")

        backend2 = WindowsTaskSchedulerBackend(
            base_dir=self.base, run_fn=lambda a, timeout=20: _Res(0, ""),
            whoami_fn=lambda: "u", powershell_fn=lambda: "powershell.exe")
        self.assertEqual(backend2.list_tasks(), {})

    def test_list_tasks_errors(self):
        backend = WindowsTaskSchedulerBackend(
            base_dir=self.base,
            run_fn=lambda a, timeout=20: _Res(1, "", "PowerShell failed"),
            whoami_fn=lambda: "u", powershell_fn=lambda: "powershell.exe")
        with self.assertRaises(TaskSchedulerError) as ctx:
            backend.list_tasks()
        self.assertIn("查询 Windows 任务计划失败", str(ctx.exception))

        backend2 = WindowsTaskSchedulerBackend(
            base_dir=self.base,
            run_fn=lambda a, timeout=20: _Res(0, "not-json"),
            whoami_fn=lambda: "u", powershell_fn=lambda: "powershell.exe")
        with self.assertRaises(TaskSchedulerError):
            backend2.list_tasks()

    def test_delete_existing_missing_and_failure(self):
        state = {"tasks": [{"name": "Xuan-ScheduleStart-abc", "state": "Ready"}]}
        calls = []

        def run(args, timeout=20):
            calls.append(list(args))
            if args[0] == "powershell.exe":
                return _Res(0, json.dumps(state["tasks"]))
            if "/Delete" in args:
                if state.get("fail_delete"):
                    return _Res(1, "", "ERROR: Access is denied.")
                if not state.get("keep_on_delete_fail"):
                    state["tasks"] = []
                return _Res(0, "SUCCESS")
            return _Res(0, "")

        backend = WindowsTaskSchedulerBackend(
            base_dir=self.base, run_fn=run, whoami_fn=lambda: "u",
            powershell_fn=lambda: "powershell.exe")
        self.assertFalse(backend.delete("Xuan-ScheduleStart-missing"))
        self.assertFalse(any("/Delete" in c for c in calls))

        self.assertTrue(backend.delete("Xuan-ScheduleStart-abc"))

        state["tasks"] = [{"name": "Xuan-ScheduleStart-abc", "state": "Ready"}]
        state["fail_delete"] = True
        state["keep_on_delete_fail"] = True
        with self.assertRaises(TaskSchedulerError) as ctx:
            backend.delete("Xuan-ScheduleStart-abc")
        self.assertIn("删除 Windows 任务计划失败", str(ctx.exception))

        # delete 失败但任务实际已消失 → 视为成功/不存在
        state["fail_delete"] = False
        state["keep_on_delete_fail"] = False
        state["tasks"] = [{"name": "Xuan-ScheduleStart-abc", "state": "Ready"}]
        self.assertTrue(backend.delete("Xuan-ScheduleStart-abc"))


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeTaskSchedulerBackend()
        self.svc = TaskSchedulerService(self.fake, cache_seconds=0)

    def test_register_describe_unregister(self):
        entry = _entry()
        self.svc.register(entry)
        name = task_name_for(entry["id"])
        self.assertIn(name, self.fake.tasks)
        status = self.svc.describe([entry])[entry["id"]]
        self.assertTrue(status["registered"])
        self.assertEqual(status["state"], "Ready")
        self.assertEqual(status["name"], name)
        self.assertEqual(status["error"], "")
        self.assertTrue(self.svc.unregister(entry))
        self.assertFalse(self.svc.unregister(entry), "重复删除视为不存在")
        status2 = self.svc.describe([entry])[entry["id"]]
        self.assertFalse(status2["registered"])
        self.assertIn("不存在", status2["error"])

    def test_describe_query_failure_not_faked(self):
        entry = _entry()
        self.fake.fail_list = "PowerShell missing"
        status = self.svc.describe([entry])[entry["id"]]
        self.assertIsNone(status["registered"])
        self.assertIn("PowerShell missing", status["error"])
        self.assertFalse(self.fake.tasks)

    def test_describe_empty_does_not_query(self):
        self.fake.fail_list = "should not be called"
        self.assertEqual(self.svc.describe([]), {})

    def test_register_failure_wrapped(self):
        self.fake.fail_create = "Access denied"
        with self.assertRaises(TaskSchedulerError) as ctx:
            self.svc.register(_entry())
        self.assertIn("注册 Windows 任务计划失败", str(ctx.exception))
        self.assertEqual(self.fake.tasks, {})

    def test_reconcile_creates_missing_deletes_orphan_and_collects_errors(self):
        keep = _entry("keep00000001", mode="daily", at="2026-12-16 07:30")
        missing = _entry("miss00000002")
        self.fake.tasks[task_name_for(keep["id"])] = {
            "name": task_name_for(keep["id"]), "state": "Ready",
            "last_run": "", "last_task_result": None,
            "next_run": "2026-12-16 07:30:00", "missed_runs": 0,
        }
        self.fake.tasks["Xuan-ScheduleStart-orphan000003"] = {
            "name": "Xuan-ScheduleStart-orphan000003", "state": "Ready",
            "last_run": "", "last_task_result": None,
            "next_run": "", "missed_runs": 0,
        }
        report = self.svc.reconcile([keep, missing])
        self.assertIn(task_name_for(missing["id"]), self.fake.tasks)
        self.assertNotIn("Xuan-ScheduleStart-orphan000003", self.fake.tasks)
        self.assertEqual(report["deleted"], ["Xuan-ScheduleStart-orphan000003"])
        self.assertEqual(report["created"], [task_name_for(missing["id"])])
        self.assertEqual(report["errors"], [])

    def test_reconcile_failures_do_not_raise(self):
        self.fake.fail_create = "Access denied"
        report = self.svc.reconcile([_entry()])
        self.assertTrue(report["errors"])
        self.assertEqual(report["created"], [])
        self.assertEqual(self.fake.tasks, {})

    def test_isolation_getter_returns_fake(self):
        old_iso = os.environ.get("XUAN_TEST_ISOLATION")
        old_mode = os.environ.get("XUAN_SCHEDULE_TASK_BACKEND")
        try:
            os.environ["XUAN_TEST_ISOLATION"] = "1"
            os.environ.pop("XUAN_SCHEDULE_TASK_BACKEND", None)
            reset_task_scheduler_service()
            svc = get_task_scheduler_service()
            self.assertIsInstance(svc.backend, FakeTaskSchedulerBackend)
            reset_task_scheduler_service()
            os.environ["XUAN_SCHEDULE_TASK_BACKEND"] = "fake"
            self.assertIsInstance(get_task_scheduler_service().backend,
                                  FakeTaskSchedulerBackend)
        finally:
            reset_task_scheduler_service()
            if old_iso is None:
                os.environ.pop("XUAN_TEST_ISOLATION", None)
            else:
                os.environ["XUAN_TEST_ISOLATION"] = old_iso
            if old_mode is None:
                os.environ.pop("XUAN_SCHEDULE_TASK_BACKEND", None)
            else:
                os.environ["XUAN_SCHEDULE_TASK_BACKEND"] = old_mode


class InstallerCleanupTest(unittest.TestCase):
    def test_uninstall_removes_only_xuan_task_prefix(self):
        iss = (ROOT / "build" / "installer.iss").read_text(encoding="utf-8")
        us_post = iss[iss.index("if CurUninstallStep = usPostUninstall then"):]
        self.assertIn("Get-ScheduledTask -TaskName ''Xuan-ScheduleStart-*''", us_post)
        self.assertIn("Unregister-ScheduledTask", us_post)
        self.assertIn("powershell.exe", us_post)


if __name__ == "__main__":
    unittest.main(verbosity=2)
