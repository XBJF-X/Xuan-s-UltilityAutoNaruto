# -*- coding: utf-8 -*-
"""v0.18 反馈包「可选包含 System.log」回归（纯离线：临时目录 + 假线程）。

覆盖：
1. `run_package(include_system_log=False)`：不打包 System.log（默认行为不变）；
2. `run_package(include_system_log=True)`：额外打包同日期目录的 System.log*；
3. `start_package` 把开关透传给后台线程；
4. 路由 `/feedback/package` 透传 `include_system_log`（缺省 False）；
5. 前端接线：复选框默认不勾、3 秒隐私确认、payload 带 include_system_log。
"""
import asyncio
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.api.utils import feedback as feedback_api  # noqa: E402
from backend.services import feedback_service as fs  # noqa: E402

FEEDBACK_DIALOG = _PROJECT_ROOT / "frontend" / "src" / "components" / "FeedbackDialog.vue"
DATE = "2026-01-02"


class _TempLogTree:
    """构造 log/<日期>/{Main.log,System.log} + log/<日期>/<config_id>/{Xuan.log,screenshot}。"""

    def __init__(self, root: Path, username: str = "verify_user"):
        self.root = root
        self.username = username
        self.log_root = root / "log"
        self.date_dir = self.log_root / DATE
        self.config_dir = self.date_dir / "Config_1"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        (self.date_dir / "Main.log").write_text("main\n", encoding="utf-8")
        (self.date_dir / "System.log").write_text("system log\n", encoding="utf-8")
        (self.date_dir / "System.log.1").write_text("system log old\n", encoding="utf-8")
        (self.config_dir / "Xuan.log").write_text("xuan log\n", encoding="utf-8")
        (self.config_dir / "screenshot" / "任务A").mkdir(parents=True, exist_ok=True)
        (self.config_dir / "screenshot" / "任务A" / "a.png").write_bytes(b"png")
        self.legacy_screens_root = root / "screenshots"
        self.legacy_screens_root.mkdir(parents=True, exist_ok=True)


class RunPackageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.tree = _TempLogTree(self.root)
        self.save_dir = self.root / "out"
        self.save_dir.mkdir()
        fs.FEEDBACK_STATUS.update({"running": False, "error": ""})

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, include_system_log: bool):
        with mock.patch("backend.runtime.app_paths.log_root",
                        return_value=self.tree.log_root), \
                mock.patch("backend.runtime.app_paths.screenshots_root",
                           return_value=self.tree.legacy_screens_root), \
                mock.patch.object(fs, "_config_username", return_value=self.tree.username), \
                mock.patch.object(fs, "_flush_logs", lambda: None):
            fs.run_package("Config_1", DATE, ["任务A"], str(self.save_dir),
                           include_system_log=include_system_log)
        zip_path = self.save_dir / f"XuanFeedBook_{self.tree.username}_20260102.zip"
        self.assertTrue(zip_path.exists(), fs.FEEDBACK_STATUS)
        with zipfile.ZipFile(zip_path) as zf:
            return zf.namelist()

    def test_default_excludes_system_log(self):
        names = self._run(False)
        self.assertTrue(any(name.endswith("Xuan.log") for name in names))
        self.assertFalse(any("System.log" in name for name in names),
                         f"默认不得包含 System.log：{names}")
        self.assertIn("Config_1/screenshot/任务A/a.png", names)

    def test_include_system_log_adds_all_rotated_files(self):
        names = self._run(True)
        system = [name for name in names if "System.log" in name]
        self.assertEqual(len(system), 2, f"System.log 与 .1 都应打包：{names}")
        self.assertIn("System.log", names)
        self.assertIn("System.log.1", names)

    def test_no_system_log_file_is_not_an_error(self):
        (self.tree.date_dir / "System.log").unlink()
        (self.tree.date_dir / "System.log.1").unlink()
        names = self._run(True)
        self.assertFalse(any("System.log" in name for name in names))
        self.assertEqual(fs.FEEDBACK_STATUS.get("error"), "", "缺 System.log 不应报错")


class StartPackageTest(unittest.TestCase):
    def test_flag_passed_to_thread(self):
        captured = {}

        class _FakeThread:
            def __init__(self, target=None, args=(), daemon=None):
                captured["args"] = args

            def start(self):
                captured["started"] = True

        fs.FEEDBACK_STATUS.update({"running": False})
        with mock.patch.object(fs.threading, "Thread", _FakeThread):
            result = fs.start_package("Config_1", DATE, [], "C:/out",
                                      include_system_log=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(captured["args"], ("Config_1", DATE, [], "C:/out", True))
        self.assertTrue(captured.get("started"))
        self.assertTrue(fs.FEEDBACK_STATUS["running"],
                        "启动打包后 running 应为 True（由后台线程收尾）")
        fs.FEEDBACK_STATUS.update({"running": False})


class RouteTest(unittest.TestCase):
    def _call(self, payload):
        with mock.patch.object(feedback_api, "start_package",
                               return_value={"ok": True}) as start:
            asyncio.run(feedback_api.feedback_package(payload))
        return start.call_args

    def test_include_system_log_forwarded(self):
        args = self._call({
            "config_id": "Config_1", "date": DATE, "task_names": ["A"],
            "save_path": "C:/out", "include_system_log": True,
        })
        self.assertEqual(args.args[4], True)

    def test_default_false(self):
        args = self._call({
            "config_id": "Config_1", "date": DATE, "task_names": [],
            "save_path": "C:/out",
        })
        self.assertEqual(args.args[4], False)


class FrontendWiringTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vue = FEEDBACK_DIALOG.read_text(encoding="utf-8")

    def test_checkbox_default_off(self):
        self.assertIn("const includeSystemLog = ref(false)", self.vue)
        self.assertIn("包含 System.log（CPU / 内存 / 进程列表）", self.vue)
        self.assertIn("如果是程序/电脑卡死，请勾选该项", self.vue)

    def test_privacy_confirm_requires_three_seconds(self):
        self.assertIn("const SYSTEM_LOG_CONFIRM_SECONDS = 3", self.vue)
        self.assertIn("该日志包含进程名和内存占用信息，可能涉及隐私", self.vue)
        self.assertIn(":mask-closable=\"false\"", self.vue)
        self.assertIn(":closable=\"false\"", self.vue)
        self.assertIn(":close-on-esc=\"false\"", self.vue)
        self.assertIn(":disabled=\"systemLogConfirm.countdown > 0\"", self.vue)
        self.assertIn("if (systemLogConfirm.value.countdown > 0) return", self.vue)

    def test_payload_includes_flag(self):
        self.assertIn("include_system_log: includeSystemLog.value", self.vue)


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
        if "frontend" in _source:
            globals()[_name] = _unittest_skip.skipUnless(
                False, "frontend/ 已停止跟踪（v18 Qt-only）")(_obj)


if __name__ == "__main__":
    unittest.main(verbosity=2)
