# -*- coding: utf-8 -*-
"""阶段内存采样回归：基线/delta、截图低频节拍、历史快照。"""
from __future__ import annotations

import logging
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.runtime import memory_probe as mp  # noqa: E402


class _Collect(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record.getMessage())


class MemoryProbeTest(unittest.TestCase):
    def setUp(self):
        self.probe = mp.MemoryProbe()
        self.logger = logging.getLogger("test-memory-probe")
        self.logger.setLevel(logging.DEBUG)
        self.handler = _Collect()
        self.logger.addHandler(self.handler)
        self.addCleanup(self.logger.removeHandler, self.handler)

    def test_baseline_and_delta(self):
        with mock.patch.object(mp, "_rss_mb", side_effect=[100.0, 160.0, 170.0]):
            first = self.probe.mark("p1", logger_=self.logger)
            second = self.probe.mark("p2", logger_=self.logger)
            third = self.probe.mark("p3", logger_=self.logger)
        self.assertEqual(first["baseline_mb"], 100.0)
        self.assertEqual(second["delta_mb"], 60.0)
        self.assertEqual(third["since_last_mb"], 10.0)
        self.assertTrue(any("phase=p1" in m for m in self.handler.records))

    def test_screenshot_first_and_throttled(self):
        with mock.patch.object(mp, "_rss_mb", return_value=100.0):
            with mock.patch.object(mp.time, "monotonic", side_effect=[100.0, 101.0, 102.0]):
                self.probe.note_screenshot("Config_1", logger_=self.logger)
                self.probe.note_screenshot("Config_1", logger_=self.logger)
                self.probe.note_screenshot("Config_1", logger_=self.logger)
        messages = self.handler.records
        self.assertEqual(sum("screenshot:first" in m for m in messages), 1)
        self.assertEqual(self.probe.snapshot()["screenshot_frames"], 3)

    def test_reset_clears(self):
        with mock.patch.object(mp, "_rss_mb", return_value=100.0):
            self.probe.mark("p1", logger_=self.logger)
        self.probe.reset()
        snap = self.probe.snapshot()
        self.assertEqual(snap["history"], [])
        self.assertIsNone(snap["baseline_mb"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
