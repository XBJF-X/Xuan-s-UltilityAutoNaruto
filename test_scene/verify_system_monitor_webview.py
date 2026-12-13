# -*- coding: utf-8 -*-
"""v0.18.1 内存优化 C 项回归：System.log 真实口径（含 WebView2 归属 + 分项 + 只写活跃配置）。

纯离线：假进程表 + 假 handler，不依赖真实进程，也不需要 WebView2 真的在跑。

覆盖：
1. 命令行解析：`--mojo-named-platform-channel-pipe` 宿主 PID、`--user-data-dir`；
2. 归属：mojo 命中祖先链即归属；同机其它应用的 WebView2 **不得**计入；
   显式给出用户数据目录时可作兜底；browser 的子孙（renderer/gpu/utility）跟随归属；
3. 分组：backend / launcher / webview / ocr_worker / other 是**划分**，各项之和 == 合计；
4. 输出：`XUAN rss=... procs=... (backend=... launcher=... ...)`，且分项之和等于合计；
5. 只写活跃配置：两个 writer 时只有活跃那份收到记录；活跃被删除后自动回退；
6. 归属失败（psutil 抛异常）时退回"只统计进程树"，不抛异常、不影响采样。
"""
import logging
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.services import process_groups as pg  # noqa: E402
from backend.services import system_monitor as sm  # noqa: E402

MB = 1024 * 1024
GB = 1024 * MB


class _FakeMem:
    def __init__(self, rss):
        self.rss = rss


class _FakeProc:
    """进程替身：name/cmdline/ppid/memory_info/cpu_percent/parent/children/info。"""

    def __init__(self, pid, name, rss=0, cpu=0.0, parent=None, cmdline=None):
        self.pid = pid
        self._name = name
        self.rss = rss
        self.cpu = cpu
        self._parent = parent
        self._cmdline = list(cmdline or [])
        self._children = []

    def name(self):
        return self._name

    def cmdline(self):
        return list(self._cmdline)

    def ppid(self):
        return self._parent.pid if self._parent is not None else 0

    def parent(self):
        return self._parent

    def memory_info(self):
        return _FakeMem(self.rss)

    def cpu_percent(self, interval=None):
        return self.cpu

    def children(self, recursive=False):
        out = []
        for child in self._children:
            out.append(child)
            if recursive:
                out.extend(child.children(recursive=True))
        return out

    @property
    def info(self):
        return {"pid": self.pid, "name": self._name, "memory_info": _FakeMem(self.rss)}


class _FakePsutil:
    def __init__(self, me, all_procs, browser_procs=None):
        self.me = me
        self.all_procs = all_procs
        self.browser_procs = list(browser_procs or [])

    def Process(self, pid=None):
        return self.me

    def process_iter(self, attrs=None):
        return list(self.browser_procs)

    def cpu_percent(self, interval=None):
        return 12.5

    def virtual_memory(self):
        return SimpleNamespace(percent=50.0, used=16 * GB, total=32 * GB)


class _CaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


BROWSER_CMD = [
    r"C:/EdgeWebView/msedgewebview2.exe",
    "--embedded-browser-webview=1",
    "--mojo-named-platform-channel-pipe=500.12.34",
    r"--user-data-dir=C:/WINDOWS/TEMP/tmpabc/EBWebView",
]
RENDERER_CMD = [r"C:/EdgeWebView/msedgewebview2.exe", "--type=renderer",
                r"--user-data-dir=C:/WINDOWS/TEMP/tmpabc/EBWebView"]
FOREIGN_BROWSER_CMD = [
    r"C:/EdgeWebView/msedgewebview2.exe",
    "--embedded-browser-webview=1",
    "--mojo-named-platform-channel-pipe=900.1.2",
    r"--user-data-dir=C:/WINDOWS/TEMP/other/EBWebView",
]


def _build_world():
    """XUAN 栈 + 本程序 webview（被 explorer 收养）+ 另一应用的 webview。"""
    me_pid = os.getpid()
    launcher = _FakeProc(500, "python.exe", rss=120 * MB, cpu=0.4,
                         cmdline=["python.exe", "launcher.py"])
    shim_uvicorn = _FakeProc(498, "python.exe", rss=5 * MB, cpu=0.1,
                             parent=launcher, cmdline=["python.exe", "-m", "uvicorn", "backend.main:app"])
    shim_launcher = _FakeProc(499, "python.exe", rss=5 * MB, cpu=0.0, parent=launcher,
                              cmdline=["python.exe", "launcher.py"])
    backend = _FakeProc(me_pid, "python.exe", rss=530 * MB, cpu=1.0, parent=shim_uvicorn,
                        cmdline=["python.exe", "-m", "uvicorn", "backend.main:app"])
    conhost = _FakeProc(501, "conhost.exe", rss=10 * MB, cpu=0.0, parent=backend)
    launcher._children = [shim_uvicorn, shim_launcher]
    shim_uvicorn._children = [backend]
    backend._children = [conhost]

    # 本程序 WebView：browser 的父进程是 explorer（链外），mojo 宿主 = launcher(500)
    explorer = _FakeProc(900, "explorer.exe", rss=300 * MB)
    browser = _FakeProc(600, "msedgewebview2.exe", rss=200 * MB, cpu=0.5, parent=explorer,
                        cmdline=BROWSER_CMD)
    renderer = _FakeProc(601, "msedgewebview2.exe", rss=180 * MB, cpu=0.3, parent=browser,
                         cmdline=RENDERER_CMD)
    gpu = _FakeProc(602, "msedgewebview2.exe", rss=70 * MB, cpu=0.1, parent=browser,
                    cmdline=["msedgewebview2.exe", "--type=gpu-process"])
    browser._children = [renderer, gpu]

    # 另一应用（宿主 900）——绝不能被算进来
    foreign_browser = _FakeProc(700, "msedgewebview2.exe", rss=400 * MB,
                                cmdline=FOREIGN_BROWSER_CMD)
    foreign_renderer = _FakeProc(701, "msedgewebview2.exe", rss=300 * MB, parent=foreign_browser,
                                 cmdline=["msedgewebview2.exe", "--type=renderer"])
    foreign_browser._children = [foreign_renderer]

    tree_procs = [launcher, shim_launcher, shim_uvicorn, backend, conhost]
    candidates = [browser, renderer, gpu, foreign_browser, foreign_renderer]
    return {
        "me_pid": me_pid, "launcher": launcher, "backend": backend, "conhost": conhost,
        "browser": browser, "renderer": renderer, "gpu": gpu,
        "forest": [browser, renderer, gpu, foreign_browser, foreign_renderer],
        "tree_procs": tree_procs, "candidates": candidates,
    }


class CmdlineParsingTest(unittest.TestCase):
    def test_mojo_host_pid(self):
        self.assertEqual(pg.mojo_host_pid(BROWSER_CMD), 500)
        self.assertIsNone(pg.mojo_host_pid(["--type=renderer"]))
        self.assertIsNone(pg.mojo_host_pid(["--mojo-named-platform-channel-pipe=abc.1.2"]),
                          "非数字宿主必须是 None，不能抛异常")

    def test_user_data_dir_normalized(self):
        self.assertEqual(pg.user_data_dir(BROWSER_CMD),
                         r"c:\windows\temp\tmpabc\ebwebview")

    def test_is_browser(self):
        browser = _FakeProc(1, "msedgewebview2.exe", cmdline=BROWSER_CMD)
        renderer = _FakeProc(2, "msedgewebview2.exe", cmdline=RENDERER_CMD)
        notepad = _FakeProc(3, "notepad.exe", cmdline=["notepad.exe"])
        self.assertTrue(pg.is_browser(browser))
        self.assertFalse(pg.is_browser(renderer))
        self.assertFalse(pg.is_browser(notepad))


class AttributionTest(unittest.TestCase):
    def setUp(self):
        self.w = _build_world()

    def test_only_our_webview_by_mojo_host(self):
        owned = pg.webview_pid_set(self.w["candidates"], {500, 498, 499})
        self.assertEqual(owned, {600, 601, 602},
                         "只归属宿主 500 那一套（含 renderer/gpu），另一应用 700/701 不得计入")

    def test_ignored_when_host_not_our_ancestor(self):
        owned = pg.webview_pid_set(self.w["candidates"], {12345})
        self.assertEqual(owned, set())

    def test_user_data_dir_fallback(self):
        owned = pg.webview_pid_set(self.w["candidates"], set(),
                                   [r"C:/WINDOWS/TEMP/tmpabc/EBWebView"])
        self.assertEqual(owned, {600, 601, 602})
        foreign = pg.webview_pid_set(self.w["candidates"], set(),
                                     [r"C:/WINDOWS/TEMP/other/EBWebView"])
        self.assertEqual(foreign, {700, 701}, "显式给出别的目录时只归属那一套（兜底语义）")


class ClassifyTest(unittest.TestCase):
    def setUp(self):
        self.w = _build_world()

    def test_groups_partition_and_sum(self):
        # 生产形状：entries = 进程树 ∪ 已归属的 WebView2（另一应用的进程根本不会进来）
        entries = list(self.w["tree_procs"]) + [self.w["browser"], self.w["renderer"], self.w["gpu"]]
        groups = pg.classify(entries, self.w["me_pid"], [500, 498, 499, self.w["me_pid"]],
                            {600, 601, 602})
        self.assertEqual(groups["backend"]["rss"], 530 * MB)
        # launcher 组 = 跑 launcher.py 的进程（含 venv 垫片，二者都是"launcher 角色"）
        self.assertEqual(groups["launcher"]["rss"], (120 + 5) * MB)
        self.assertEqual(groups["webview"]["rss"], (200 + 180 + 70) * MB)
        self.assertIn("other", groups)  # conhost + 两个 shim
        self.assertEqual(groups["other"]["rss"], (10 + 5) * MB, "other = conhost + 无角色垫片")
        total = pg.total(groups)
        self.assertEqual(total["rss"],
                         (530 + 125 + 450 + 15) * MB,
                         "划分语义：各项之和必须等于合计")
        self.assertEqual(total["count"], 8)

    def test_unowned_webview_falls_into_other(self):
        foreign = self.w["candidates"][3]  # 另一应用的 browser
        groups = pg.classify([foreign], self.w["me_pid"], [500])
        self.assertNotIn("webview", groups, "未归属的同名 webview 不得计入 webview 组")
        self.assertEqual(groups["other"]["rss"], 400 * MB)

    def test_tree_child_webview_counts_without_mojo(self):
        # 兼容旧口径：webview 若是进程树里的子进程（无 mojo 信息），仍归 webview
        launcher = self.w["launcher"]
        child = _FakeProc(650, "msedgewebview2.exe", rss=50 * MB, parent=launcher)
        groups = pg.classify([launcher, child], self.w["me_pid"], [500])
        self.assertEqual(groups["webview"]["rss"], 50 * MB)

    def test_ui_process_grouped_separately(self):
        me_pid = os.getpid()
        ui = _FakeProc(810, "python.exe", rss=300 * MB,
                       cmdline=["python.exe", "-m", "ui.main", "--port", "4199"])
        groups = pg.classify([ui], me_pid, [])
        self.assertEqual(groups["ui"]["rss"], 300 * MB,
                         "Qt UI 进程必须单列 ui 组，不能混入 other")

    def test_worker_group_single_listed(self):
        me_pid = os.getpid()
        worker = _FakeProc(800, "ocr_worker.exe", rss=376 * MB, cpu=1.0,
                           cmdline=["ocr_worker.exe", "--mode=serve"])
        groups = pg.classify([worker], me_pid, [])
        self.assertEqual(groups["ocr_worker"]["rss"], 376 * MB, "worker 必须单列一组")


class WebviewRoleSplitTest(unittest.TestCase):
    """P1：分项内部拆分——webview 要能看出是 browser 还是 renderer 在涨。"""

    def setUp(self):
        self.w = _build_world()

    def test_roles_and_pids(self):
        groups = pg.classify(
            list(self.w["tree_procs"]) + [self.w["browser"], self.w["renderer"], self.w["gpu"]],
            self.w["me_pid"], [500, 498, 499, self.w["me_pid"]], {600, 601, 602})
        roles = groups["webview"]["roles"]
        self.assertEqual(roles["browser"], 200 * MB)
        self.assertEqual(roles["renderer"], 180 * MB)
        self.assertEqual(roles["gpu"], 70 * MB)
        self.assertEqual(sum(roles.values()), groups["webview"]["rss"],
                         "角色拆分之和必须等于 webview 分项")
        pids = [pid for pid, _rss in groups["webview"]["pids"]]
        self.assertEqual(pids, [600, 601, 602], "pids 按 RSS 降序")

    def test_launcher_pids(self):
        groups = pg.classify(self.w["tree_procs"], self.w["me_pid"], [500, 498, 499, self.w["me_pid"]])
        pids = [pid for pid, _rss in groups["launcher"]["pids"]]
        self.assertIn(500, pids, "launcher 组必须给出 pid 明细")

    def test_breakdown_contains_wv_and_launcher(self):
        monitor = sm.SystemMonitor(logger=logging.getLogger("verify.wvsplit"))
        fake = _FakePsutil(self.w["backend"], self.w["tree_procs"] + self.w["candidates"],
                           self.w["candidates"])
        with mock.patch.object(sm.psutil, "Process", fake.Process), \
                mock.patch.object(sm.psutil, "process_iter", fake.process_iter), \
                mock.patch.object(sm.psutil, "virtual_memory", fake.virtual_memory), \
                mock.patch.object(sm.psutil, "cpu_percent", fake.cpu_percent):
            data = monitor._collect()
        text = monitor._auto_breakdown(data)
        self.assertIn("wv=b:", text, "breakdown 必须带 webview 角色拆分")
        self.assertIn("/r:", text)
        self.assertIn("lp=", text, "breakdown 必须带 launcher 的 pid 明细")
        self.assertIn("th=", text, "breakdown 必须带线程数")


class StatsAndFormatTest(unittest.TestCase):
    def setUp(self):
        self.w = _build_world()
        self.fake = _FakePsutil(self.w["backend"], self.w["tree_procs"] + self.w["candidates"],
                                self.w["candidates"])
        self.monitor = sm.SystemMonitor(logger=logging.getLogger("verify.webview"))
        self.monitor.logger.setLevel(logging.DEBUG)

    def test_xuan_stats_includes_webview_not_foreign(self):
        # 只让 _xuan_chain 看到 launcher 链：用假 psutil 的 me.parent() 链
        with mock.patch.object(sm.psutil, "Process", self.fake.Process), \
                mock.patch.object(sm.psutil, "process_iter", self.fake.process_iter):
            stats = self.monitor._xuan_stats()
        self.assertEqual(stats["groups"]["webview"]["rss"], (200 + 180 + 70) * MB,
                         "本程序 WebView 必须计入")
        self.assertNotIn(400 * MB, [stats["groups"][g]["rss"] for g in stats["groups"]],
                         "另一应用的 400MB WebView 绝不能计入")
        self.assertEqual(stats["rss"], sum(g["rss"] for g in stats["groups"].values()))

    def test_format_parts_sum_to_total(self):
        with mock.patch.object(sm.psutil, "Process", self.fake.Process), \
                mock.patch.object(sm.psutil, "process_iter", self.fake.process_iter), \
                mock.patch.object(sm.psutil, "virtual_memory", self.fake.virtual_memory), \
                mock.patch.object(sm.psutil, "cpu_percent", self.fake.cpu_percent):
            data = self.monitor._collect()
        line = self.monitor._format(data, "periodic")
        self.assertIn("XUAN rss=", line)
        self.assertIn("procs=", line)
        self.assertIn("(backend=", line)
        self.assertIn("webview=", line)
        self.assertIn("launcher=", line)
        self.assertIn("other=", line)
        # 分项之和 == 合计（数值层面）
        groups = data["xuan"]["groups"]
        self.assertEqual(sum(g["rss"] for g in groups.values()), data["xuan"]["rss"])

    def test_attribution_failure_falls_back_to_tree(self):
        def boom(attrs=None):
            raise RuntimeError("process_iter 失败")
        with mock.patch.object(sm.psutil, "Process", self.fake.Process), \
                mock.patch.object(sm.psutil, "process_iter", boom):
            stats = self.monitor._xuan_stats()
        self.assertNotIn("webview", stats["groups"], "归属失败时退回只统计进程树，不抛异常")


class ActiveConfigTest(unittest.TestCase):
    def setUp(self):
        self.monitor = sm.SystemMonitor(logger=logging.getLogger("verify.active"))
        self.monitor.logger.setLevel(logging.DEBUG)
        self.h1 = _CaptureHandler()
        self.h2 = _CaptureHandler()
        self.monitor.register_writer("Config_1", "user1")
        self.monitor.register_writer("Config_2", "user2")

    def _emit_once(self, line="hello"):
        with mock.patch.object(sm, "get_program_file_handler",
                               return_value=self.h1):
            self.monitor._emit(line)

    def test_defaults_to_first_registered(self):
        self.assertEqual(self.monitor.active_config(), "Config_1")
        self._emit_once()
        self.assertEqual(len(self.h1.records), 1)
        self.assertEqual(len(self.h2.records), 0)

    def test_set_active_switches_metadata_not_file(self):
        self.monitor.set_active("Config_2")
        self.assertEqual(self.monitor.active_config(), "Config_2")
        self._emit_once()
        self.assertEqual(len(self.h1.records), 1, "System.log 程序级只有一份")

    def test_unknown_active_ignored(self):
        self.monitor.set_active("Config_404")
        self.assertEqual(self.monitor.active_config(), "Config_1",
                         "未注册的配置不得成为活跃目标")

    def test_unregister_active_falls_back(self):
        self.monitor.set_active("Config_2")
        self.monitor.unregister_writer("Config_2")
        self.assertEqual(self.monitor.active_config(), "Config_1")

if __name__ == "__main__":
    unittest.main(verbosity=2)
