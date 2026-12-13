# -*- coding: utf-8 -*-
"""v0.18 System.log 资源监控回归（纯离线：假 psutil + 假 handler，不依赖真实进程）。

覆盖：
1. 采样内容：系统 CPU/内存、XUAN 进程树合并、模拟器进程合并（多开）、内存 TOP5 排序；
2. 输出行格式（tag/CPU/MEM/XUAN/EMU/TOP5）与容量格式化；
3. 事件快照同一秒去重；缺 psutil 时降级不抛异常；
4. 写入目标：只挂 System.log 文件 handler、`propagate=False`（不进 Main.log/日志面板）；
5. `log_setup.get_config_log_handlers` 成对创建 Xuan.log + System.log，同参数、同目录、可复用；
6. 采样间隔下限与非法值兜底。
"""
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend import log_setup  # noqa: E402
from backend.services import system_monitor as sm  # noqa: E402

MB = 1024 * 1024
GB = 1024 * MB


class _FakeMem:
    def __init__(self, rss):
        self.rss = rss


class _FakeProc:
    """进程替身：支持 parent/children/memory_info/cpu_percent/info。"""

    def __init__(self, pid, name, rss=0, cpu=0.0, parent=None):
        self.pid = pid
        self._name = name
        self.rss = rss
        self.cpu = cpu
        self._parent = parent
        self._children = []

    def name(self):
        return self._name

    def memory_info(self):
        return _FakeMem(self.rss)

    def cpu_percent(self, interval=None):
        return self.cpu

    def parent(self):
        return self._parent

    def children(self, recursive=False):
        result = []
        for child in self._children:
            result.append(child)
            if recursive:
                result.extend(child.children(recursive=True))
        return result

    @property
    def info(self):
        return {"pid": self.pid, "name": self._name,
                "memory_info": _FakeMem(self.rss)}


class _FakePsutil:
    def __init__(self, me, all_procs):
        self.me = me
        self.all_procs = all_procs

    def Process(self, pid=None):
        return self.me

    def process_iter(self, attrs=None):
        return list(self.all_procs)

    def cpu_percent(self, interval=None):
        return 12.5

    def virtual_memory(self):
        return SimpleNamespace(percent=50.0, used=16 * GB, total=32 * GB)


def _build_tree():
    """XUAN 进程树：launcher(50) + backend(100) + webview(101)，另加模拟器/其它进程。"""
    launcher = _FakeProc(50, "Xuan.exe", rss=200 * MB, cpu=2.0)
    backend = _FakeProc(100, "python.exe", rss=100 * MB, cpu=1.0, parent=launcher)
    webview = _FakeProc(101, "msedgewebview2.exe", rss=50 * MB, cpu=0.5, parent=launcher)
    launcher._children = [backend, webview]
    others = [
        _FakeProc(200, "MuMuVMMHeadless.exe", rss=1800 * MB, cpu=10.0),
        _FakeProc(201, "dnplayer.exe", rss=500 * MB, cpu=5.0),
        _FakeProc(202, "chrome.exe", rss=700 * MB),
        _FakeProc(203, "notepad.exe", rss=10 * MB),
    ]
    all_procs = [launcher, backend, webview] + others
    return launcher, all_procs


class _CaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


class CollectAndFormatTest(unittest.TestCase):
    def setUp(self):
        launcher, all_procs = _build_tree()
        self.me = launcher._children[0]
        self.fake = _FakePsutil(self.me, all_procs)
        self.monitor = sm.SystemMonitor(logger=logging.getLogger("verify.sysmon"))
        self.monitor.logger.setLevel(logging.DEBUG)

    def test_xuan_tree_merges_launcher_and_children(self):
        with mock.patch.object(sm, "psutil", self.fake):
            data = self.monitor._collect()
        self.assertEqual(data["xuan"]["count"], 3, "launcher + backend + webview")
        self.assertEqual(data["xuan"]["rss"], (200 + 100 + 50) * MB)
        self.assertAlmostEqual(data["xuan"]["cpu"], 3.5)

    def test_emulator_processes_merged(self):
        with mock.patch.object(sm, "psutil", self.fake):
            data = self.monitor._collect()
        emu = data["emu"]
        self.assertEqual(emu["count"], 2)
        self.assertEqual(emu["rss"], (1800 + 500) * MB)
        self.assertEqual(emu["kind"], "mixed", "MuMu + 雷电同时存在时标 mixed")

    def test_top5_sorted_and_limited(self):
        with mock.patch.object(sm, "psutil", self.fake):
            data = self.monitor._collect()
        top = data["top"]
        self.assertEqual(len(top), 5)
        rss_list = [item["rss"] for item in top]
        self.assertEqual(rss_list, sorted(rss_list, reverse=True))
        self.assertEqual(top[0]["name"], "MuMuVMMHeadless.exe")

    def test_format_contains_required_fields(self):
        with mock.patch.object(sm, "psutil", self.fake):
            line = self.monitor._format(self.monitor._collect(), "periodic")
        self.assertIn("tag=periodic", line)
        self.assertIn("CPU=12.5%", line)
        self.assertIn("MEM=50.0%", line)
        self.assertIn("(16.00GB/32.00GB)", line)
        self.assertIn("XUAN rss=350.0MB cpu=3.5% procs=3", line)
        self.assertIn("EMU(mixed) rss=2.25GB", line)
        self.assertIn("TOP5=MuMuVMMHeadless.exe(200):1.76GB", line)

    def test_xuan_chain_stops_at_non_xuan_parent(self):
        parent = _FakeProc(10, "pwsh.exe")
        me = _FakeProc(100, "python.exe", parent=parent)
        parent._children = [me]
        with mock.patch.object(sm, "psutil", _FakePsutil(me, [me])):
            procs = self.monitor._xuan_processes()
        self.assertEqual([p.pid for p in procs], [100],
                         "终端/explorer 等非 XUAN 父进程不得计入")

    def test_missing_psutil_degrades(self):
        with mock.patch.object(sm, "psutil", None):
            self.assertEqual(self.monitor.sample("periodic"), {})
        self.assertTrue(self.monitor._missing_warned)


class EmitAndDedupeTest(unittest.TestCase):
    def setUp(self):
        launcher, all_procs = _build_tree()
        self.fake = _FakePsutil(launcher._children[0], all_procs)
        self.monitor = sm.SystemMonitor(logger=logging.getLogger("verify.sysmon.emit"))
        self.monitor.logger.setLevel(logging.DEBUG)
        self.handler = _CaptureHandler()
        self.monitor.register_writer("Config_1", "user1")

    def test_writes_to_system_handler_only(self):
        with mock.patch.object(sm, "psutil", self.fake), \
                mock.patch.object(sm, "get_program_file_handler", return_value=self.handler):
            self.monitor.sample("periodic")
        logger = self.monitor._system_logger
        self.assertIn(self.handler, logger.handlers)
        self.assertFalse(logger.propagate, "System.log 不得传播到 root（不进 Main.log/日志面板）")
        self.assertEqual(len(self.handler.records), 1)
        self.assertIn("tag=periodic", self.handler.records[0].getMessage())

    def test_event_dedupe_same_second(self):
        with mock.patch.object(sm, "psutil", self.fake), \
                mock.patch.object(sm, "get_program_file_handler", return_value=self.handler):
            self.monitor.sample("watchdog:SCENE_STUCK")
            second = self.monitor.sample("watchdog:SCENE_STUCK")
        self.assertEqual(second, {}, "同一秒内的第二次事件快照应被丢弃")
        self.assertEqual(len(self.handler.records), 1)

    def test_register_writer_idempotent(self):
        self.monitor.register_writer("Config_1", "user1")
        self.assertEqual(self.monitor.registered_configs(), ["Config_1"])
        first = self.monitor._writers["Config_1"]
        self.monitor.register_writer("Config_1", "user1")
        self.assertIs(self.monitor._writers["Config_1"], first)


class HandlerPairTest(unittest.TestCase):
    def test_program_system_log_is_separate_from_user_xuan_log(self):
        with tempfile.TemporaryDirectory() as td:
            log_root = Path(td) / "log"
            with mock.patch("backend.runtime.log_paths.log_root", return_value=log_root):
                xuan, system = log_setup.get_config_log_handlers("verify_user")
                xuan2, system2 = log_setup.get_config_log_handlers("verify_user")
                self.assertIs(xuan, xuan2)
                self.assertIs(system, system2)
                # 触发一次写入，确保文件创建
                lg = logging.getLogger("verify.xuan")
                lg.addHandler(xuan)
                lg.setLevel(logging.DEBUG)
                lg.propagate = False
                lg.info("x")
                lg.removeHandler(xuan)
                self.assertTrue(any(p.startswith("202") for p in
                                    Path(xuan.baseFilename).parts))
                self.assertTrue(str(Path(xuan.baseFilename)).endswith("Xuan.log"))
                self.assertIn("verify_user", str(Path(xuan.baseFilename)))
                self.assertEqual(Path(xuan.baseFilename).parent.parent.name,
                                 Path(system.baseFilename).parent.name)
                self.assertTrue(Path(system.baseFilename).name == "System.log")
                self.assertEqual(system.maxBytes, 100 * 1024 * 1024)
                system.close()
                xuan.close()
                log_setup._config_file_handler_cache.clear()
                log_setup._program_handler_cache.clear()

    def test_interval_clamped(self):
        self.assertEqual(sm.SystemMonitor(interval=0).interval,
                         sm.MIN_INTERVAL_SECONDS)
        self.assertEqual(sm.SystemMonitor(interval="bad").interval,
                         sm.DEFAULT_INTERVAL_SECONDS)
        self.assertEqual(sm.SystemMonitor(interval=60).interval, 60.0)

if __name__ == "__main__":
    unittest.main(verbosity=2)
