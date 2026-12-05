# -*- coding: utf-8 -*-
"""v0.18.1 内存优化 E 项回归：运行期计数器 + 事件采样 + breakdown。

纯离线：不依赖设备/真实进程（采样时替换成假 psutil + 假 handler）。

覆盖：
1. note_ocr 累计次数/像素、最大 ROI、增强级计数；
2. note_probe 区分"真实探测"与"按策略跳过"；note_release 累计回收量；note_worker 状态；
3. breakdown 字段齐全、prefix 生效、同名键覆盖（不得出现两个 worker=）；
4. sample(tag, extra_text=...) 把 breakdown 写进 System.log 行；
5. periodic 自动 breakdown 带 sg=（无共享图时降级 sg=none）；
6. emit_event 成功写事件、异常时返回 False 且不抛。
"""
import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from backend.services import runtime_stats as rs  # noqa: E402
from backend.services import system_monitor as sm  # noqa: E402

MB = 1024 * 1024
GB = 1024 * MB


class _FakeProc:
    def __init__(self, pid, name, rss=0, cpu=0.0):
        self.pid = pid
        self._name = name
        self.rss = rss
        self.cpu = cpu

    def name(self):
        return self._name

    def cmdline(self):
        return []

    def ppid(self):
        return 0

    def parent(self):
        return None

    def children(self, recursive=False):
        return []

    def memory_info(self):
        return SimpleNamespace(rss=self.rss)

    def cpu_percent(self, interval=None):
        return self.cpu

    @property
    def info(self):
        return {"pid": self.pid, "name": self._name,
                "memory_info": SimpleNamespace(rss=self.rss)}


class _FakePsutil:
    def __init__(self, me):
        self.me = me

    def Process(self, pid=None):
        return self.me

    def process_iter(self, attrs=None):
        return []

    def cpu_percent(self, interval=None):
        return 5.0

    def virtual_memory(self):
        return SimpleNamespace(percent=40.0, used=16 * GB, total=32 * GB)


class _CaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


class CounterTest(unittest.TestCase):
    def setUp(self):
        rs.reset()

    def test_note_ocr_accumulates_and_tracks_max(self):
        rs.note_ocr(203, 756)
        rs.note_ocr(1065, 227, enhance=1)
        rs.note_ocr(60, 45)
        snap = rs.snapshot()
        self.assertEqual(snap["ocr_calls"], 3)
        self.assertEqual(snap["ocr_pixels"], 203 * 756 + 1065 * 227 + 60 * 45)
        self.assertEqual((snap["ocr_max_w"], snap["ocr_max_h"]), (1065, 227))
        self.assertEqual(snap["ocr_enhance"], 1)

    def test_note_ocr_tolerates_bad_values(self):
        rs.note_ocr(None, "bad")
        snap = rs.snapshot()
        self.assertEqual(snap["ocr_calls"], 1)
        self.assertEqual(snap["ocr_pixels"], 0)
        self.assertEqual(snap["ocr_max_area"], 0)

    def test_note_probe_real_vs_skipped(self):
        rs.note_probe(0, True)
        rs.note_probe(skipped="cpu_mode")
        snap = rs.snapshot()
        self.assertEqual(snap["probe_count"], 1, "跳过的探测不计入真实探测数")
        self.assertEqual(snap["probe_skipped"], 1)
        self.assertEqual(snap["probe_last"], "skipped:cpu_mode")

    def test_note_release_and_worker(self):
        rs.note_release("sched:stop", 300 * MB)
        rs.note_release("exit", 10 * MB)
        rs.note_worker("alive", 1234)
        snap = rs.snapshot()
        self.assertEqual(snap["release_count"], 2)
        self.assertEqual(snap["released_bytes"], 310 * MB)
        self.assertEqual(snap["worker_state"], "alive")
        self.assertEqual(snap["worker_pid"], 1234)


class BreakdownTest(unittest.TestCase):
    def setUp(self):
        rs.reset()

    def test_fields_and_prefix(self):
        rs.note_ocr(1600, 900)
        text = rs.breakdown("sg=200场景/445元素 ocr=CPU")
        for needle in ("sg=200场景/445元素", "ocr=CPU", "calls=1", "pixels=1440000",
                       "max_roi=1600x900", "engine=0", "probes=0", "released=0",
                       "worker=off"):
            self.assertIn(needle, text)

    def test_override_has_no_duplicate_key(self):
        text = rs.breakdown("", worker="circuit_open")
        self.assertNotIn("worker=off", text, "覆盖后不得残留旧值")
        self.assertEqual(text.count("worker="), 1)

    def test_no_roi_renders_placeholder(self):
        self.assertIn("max_roi=-", rs.breakdown(""))


class SampleAndEventTest(unittest.TestCase):
    def setUp(self):
        rs.reset()
        self.me = _FakeProc(100, "python.exe", rss=100 * MB, cpu=1.0)
        self.fake = _FakePsutil(self.me)
        self.monitor = sm.SystemMonitor(logger=logging.getLogger("verify.stats"))
        self.monitor.logger.setLevel(logging.DEBUG)
        self.handler = _CaptureHandler()
        self.monitor.register_writer("Config_1", "user1")

    def _patched(self):
        return [mock.patch.object(sm, "psutil", self.fake),
                mock.patch.object(sm, "get_config_system_handler", return_value=self.handler)]

    def test_sample_writes_breakdown(self):
        rs.note_ocr(203, 756)
        patchers = self._patched()
        for p in patchers:
            p.start()
        try:
            self.monitor.sample("periodic")
        finally:
            for p in patchers:
                p.stop()
        self.assertEqual(len(self.handler.records), 1)
        line = self.handler.records[0].getMessage()
        self.assertIn("breakdown=", line)
        self.assertIn("calls=1", line)
        self.assertIn("sg=", line, "periodic 自动 breakdown 必须带场景图规模（无图时 sg=none）")

    def test_sample_custom_extra_text(self):
        patchers = self._patched()
        for p in patchers:
            p.start()
        try:
            self.monitor.sample("probe:dml", extra_text="index=#0 ok=True")
        finally:
            for p in patchers:
                p.stop()
        line = self.handler.records[0].getMessage()
        self.assertIn("breakdown=index=#0 ok=True", line)

    def test_emit_event_writes_through_monitor(self):
        # emit_event 内部取"全局单例"，测试里把它替换成本用例的 monitor
        patchers = self._patched() + [
            mock.patch("backend.services.system_monitor.get_system_monitor",
                       return_value=self.monitor)]
        for p in patchers:
            p.start()
        try:
            ok = rs.emit_event("ocr:init", "device=CPU")
        finally:
            for p in patchers:
                p.stop()
        self.assertTrue(ok)
        self.assertEqual(len(self.handler.records), 1)
        line = self.handler.records[0].getMessage()
        self.assertIn("tag=ocr:init", line)
        self.assertIn("device=CPU", line)

    def test_emit_event_never_raises(self):
        with mock.patch("backend.services.system_monitor.get_system_monitor",
                        side_effect=RuntimeError("monitor 未就绪")):
            self.assertFalse(rs.emit_event("probe:dml"))
        # 事件去抖窗口内的第二次事件也不会抛
        self.assertIn(rs.emit_event("probe:dml"), (True, False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
