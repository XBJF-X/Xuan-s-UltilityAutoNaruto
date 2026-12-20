# -*- coding: utf-8 -*-
"""Android 14 应用启动 helper 回归（全 fake runner，不碰真实设备）。

覆盖用户反馈：Android 14 镜像无 monkey（`/system/bin/sh: monkey: inaccessible
or not found`）时，旧实现 `/game/start` 直接 500；而控制层经 adbutils 调用
monkey 且不检查退出码 → 静默失败。新实现统一走：
resolve-activity → am start -n → 隐式 am start → monkey 兜底。
"""
from _factories import bare_new
import logging
import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.runtime import app_launcher as al  # noqa: E402

LOG = logging.getLogger("verify.app_launcher")
PKG = "com.tencent.KiHan"


def _res(rc=0, out="", err="", error=""):
    return al.CommandResult(rc, out, err, error)


class ComponentParseTest(unittest.TestCase):
    def test_parses_short_and_full_component(self):
        self.assertEqual(
            al.parse_launcher_component("com.tencent.KiHan/.MainActivity\n", PKG),
            "com.tencent.KiHan/.MainActivity")
        self.assertEqual(
            al.parse_launcher_component(
                "priority=0 preferredOrder=0 match=0x108000\n"
                "com.tencent.KiHan/com.tencent.KiHan.MainActivity\n", PKG),
            "com.tencent.KiHan/com.tencent.KiHan.MainActivity")
        self.assertEqual(
            al.parse_launcher_component(
                "priority=0 com.tencent.KiHan/.LauncherActivity", PKG),
            "com.tencent.KiHan/.LauncherActivity",
            "组件与 priority 同一行时也要能解析")

    def test_rejects_other_package_and_empty(self):
        self.assertEqual(al.parse_launcher_component(
            "com.other.pkg/.MainActivity", PKG), "")
        self.assertEqual(al.parse_launcher_component(
            "No activity found\n", PKG), "")
        self.assertEqual(al.parse_launcher_component("", PKG), "")


class CommandBuilderTest(unittest.TestCase):
    def test_commands_are_flat_strings_with_serial(self):
        cmds = al.resolve_activity_commands("emulator-5554", PKG)
        self.assertEqual(len(cmds), 2)
        for cmd in cmds:
            self.assertIsInstance(cmd, list)
            self.assertTrue(all(isinstance(x, str) for x in cmd))
            self.assertIn("-s", cmd)
            self.assertIn("emulator-5554", cmd)
            self.assertIn("resolve-activity", cmd)
            self.assertIn("--brief", cmd)
        self.assertIn("-p", cmds[0])
        self.assertEqual(cmds[0][-1], PKG)
        self.assertIn(PKG, cmds[1], "第二个解析命令兼容位置参数写法")
        for cmd in (
                al.am_start_component_command("emulator-5554", f"{PKG}/.Main"),
                al.am_start_implicit_command("emulator-5554", PKG),
                al.monkey_command("emulator-5554", PKG)):
            self.assertTrue(all(isinstance(x, str) for x in cmd))
            self.assertIn("emulator-5554", cmd)
            self.assertIn(PKG, " ".join(cmd))


class LaunchSequenceTest(unittest.TestCase):
    def _launch(self, runner):
        return al.launch_app("emulator-5554", PKG, timeout=25.0, runner=runner)

    def test_resolve_then_am_start_component_without_monkey(self):
        calls = []

        def runner(cmd, timeout):
            calls.append(cmd)
            joined = " ".join(cmd)
            if "resolve-activity" in joined:
                return _res(0, out="com.tencent.KiHan/.MainActivity\n")
            if "am start" in joined and "-n" in cmd:
                return _res(0, out="Starting: Intent { cmp=com.tencent.KiHan/.MainActivity }")
            raise AssertionError(f"不应调用: {joined}")

        ok, msg = self._launch(runner)
        self.assertTrue(ok, msg)
        self.assertIn("am start -n", msg)
        self.assertEqual(len(calls), 2)
        self.assertTrue(any("resolve-activity" in " ".join(c) for c in calls))
        self.assertTrue(any("am start" in " ".join(c) for c in calls))
        self.assertFalse(any("monkey" in c for c in calls),
                         "有 am start 可用时不得调用 monkey")

    def test_first_resolver_variant_fails_then_positional_resolves(self):
        calls = []

        def runner(cmd, timeout):
            calls.append(cmd)
            joined = " ".join(cmd)
            if "resolve-activity" in joined:
                if "-p" in cmd:
                    return _res(1, err="unknown option -p")
                return _res(0, out="com.tencent.KiHan/.MainActivity\n")
            if "am start" in joined and "-n" in cmd:
                return _res(0, out="Starting: Intent")
            raise AssertionError(joined)

        ok, msg = self._launch(runner)
        self.assertTrue(ok, msg)
        resolver_calls = [c for c in calls if "resolve-activity" in " ".join(c)]
        self.assertEqual(len(resolver_calls), 2)

    def test_implicit_am_start_when_resolution_fails(self):
        calls = []

        def runner(cmd, timeout):
            calls.append(cmd)
            joined = " ".join(cmd)
            if "resolve-activity" in joined:
                return _res(0, out="No activity found\n")
            if "am start" in joined and "-n" not in cmd:
                return _res(0, out="Starting: Intent { act=MAIN cat=[LAUNCHER] }")
            raise AssertionError(joined)

        ok, msg = self._launch(runner)
        self.assertTrue(ok, msg)
        self.assertIn("隐式", msg)
        self.assertFalse(any("monkey" in c for c in calls))

    def test_android14_monkey_missing_falls_back_then_reports_clear_error(self):
        calls = []

        def runner(cmd, timeout):
            calls.append(cmd)
            joined = " ".join(cmd)
            if "resolve-activity" in joined:
                return _res(0, out="No activity found\n")
            if "monkey" in joined:
                return _res(127, err="/system/bin/sh: monkey: inaccessible or not found")
            return _res(1, err="Error: Activity not started, unable to resolve Intent")

        ok, msg = self._launch(runner)
        self.assertFalse(ok)
        self.assertIn("启动应用失败", msg)
        self.assertIn("monkey", msg)
        self.assertIn("inaccessible or not found", msg)
        self.assertIn("am start", msg)
        self.assertTrue(any("monkey" in c for c in calls),
                        "所有 am start 失败后仍尝试 monkey（旧设备兜底）")

    def test_monkey_fallback_succeeds_on_old_device(self):
        calls = []

        def runner(cmd, timeout):
            calls.append(cmd)
            joined = " ".join(cmd)
            if "resolve-activity" in joined:
                return _res(0, out="No activity found\n")
            if "monkey" in joined:
                return _res(0, out="Events injected: 1")
            return _res(1, err="Error: Activity not started, unable to resolve Intent")

        ok, msg = self._launch(runner)
        self.assertTrue(ok, msg)
        self.assertIn("monkey", msg)
        self.assertTrue(any("monkey" in c for c in calls))

    def test_am_start_exit0_but_error_output_is_failure(self):
        calls = []

        def runner(cmd, timeout):
            calls.append(cmd)
            joined = " ".join(cmd)
            if "resolve-activity" in joined:
                return _res(0, out="com.tencent.KiHan/.MainActivity\n")
            if "am start" in joined:
                return _res(0, out="Error: Activity class {com.tencent.KiHan/.X} does not exist.")
            return _res(127, err="/system/bin/sh: monkey: inaccessible or not found")

        ok, msg = self._launch(runner)
        self.assertFalse(ok, msg)
        self.assertIn("does not exist", msg)
        # resolver 成功 → 显式 am start；失败后继续隐式 am start；最后 monkey
        self.assertGreaterEqual(len(calls), 3)

    def test_am_start_warning_app_already_front_is_success(self):
        def runner(cmd, timeout):
            joined = " ".join(cmd)
            if "resolve-activity" in joined:
                return _res(0, out="com.tencent.KiHan/.MainActivity\n")
            if "am start" in joined and "-n" in cmd:
                return _res(0, out=(
                    "Warning: Activity not started, its current task has been "
                    "brought to the front"))
            raise AssertionError(joined)

        ok, msg = self._launch(runner)
        self.assertTrue(ok, msg)

    def test_monkey_exit0_no_activities_is_failure(self):
        def runner(cmd, timeout):
            joined = " ".join(cmd)
            if "resolve-activity" in joined:
                return _res(0, out="No activity found\n")
            if "monkey" in joined:
                return _res(0, out="** No activities found to run, monkey aborted.")
            return _res(1, err="Error: Activity not started, unable to resolve Intent")

        ok, msg = self._launch(runner)
        self.assertFalse(ok, msg)
        self.assertIn("monkey", msg)

    def test_runner_exception_never_escapes(self):
        def runner(cmd, timeout):
            raise OSError("adb missing")

        ok, msg = self._launch(runner)
        self.assertFalse(ok)
        self.assertIn("执行异常", msg)

    def test_missing_serial_or_package(self):
        self.assertFalse(al.launch_app("", PKG)[0])
        self.assertFalse(al.launch_app("emulator-5554", "")[0])


class PackageInstalledTest(unittest.TestCase):
    def test_package_installed_uses_pm_list(self):
        calls = []

        def runner(cmd, timeout):
            calls.append(cmd)
            return _res(0, out="package:com.tencent.KiHan\n")

        self.assertTrue(al.package_installed("emulator-5554", PKG, runner=runner))
        self.assertIn("pm", calls[0])
        self.assertIn("list", calls[0])
        self.assertIn(PKG, calls[0])

        def runner_missing(cmd, timeout):
            return _res(0, out="")

        self.assertFalse(al.package_installed(
            "emulator-5554", PKG, runner=runner_missing))


class MiniTouchAppStartTest(unittest.TestCase):
    """控制层 app_start 必须能感知失败（不再静默成功）。"""

    def _mt(self):
        from backend.core.legacy.Control import MiniTouch as mt_module

        mt = bare_new(mt_module.MiniTouch)
        mt.serial = "emulator-5554"
        mt.logger = LOG
        return mt

    def test_app_start_success_delegates(self):
        mt = self._mt()
        captured = {}
        orig = al.launch_app

        def fake(serial, package, *, timeout=25.0):
            captured.update(serial=serial, package=package)
            return True, "已启动（am start -n pkg/.Main）"

        al.launch_app = fake
        try:
            mt.app_start(PKG)
        finally:
            al.launch_app = orig
        self.assertEqual(captured, {"serial": "emulator-5554", "package": PKG})

    def test_app_start_failure_raises_instead_of_silent(self):
        mt = self._mt()
        orig = al.launch_app

        def fake(serial, package, *, timeout=25.0):
            return False, "启动应用失败：monkey: inaccessible or not found"

        al.launch_app = fake
        try:
            with self.assertRaises(RuntimeError) as ctx:
                mt.app_start(PKG)
        finally:
            al.launch_app = orig
        self.assertIn("monkey", str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
