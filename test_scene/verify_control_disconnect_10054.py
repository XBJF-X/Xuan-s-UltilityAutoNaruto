# -*- coding: utf-8 -*-
"""回归：WinError 10054（远程主机强迫关闭连接）必须走控制重建，而不是每帧 WARNING。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _factories import bare_new  # noqa: E402
from backend.core.legacy.Control.MiniTouch import MiniTouch  # noqa: E402


class _Logger:
    def __init__(self):
        self.records = []

    def _add(self, level, msg, *args):
        try:
            text = msg % args if args else msg
        except Exception:
            text = str(msg)
        self.records.append((level, text))

    def info(self, msg, *args):
        self._add("INFO", msg, *args)

    def warning(self, msg, *args):
        self._add("WARNING", msg, *args)

    def error(self, msg, *args):
        self._add("ERROR", msg, *args)

    def debug(self, msg, *args):
        self._add("DEBUG", msg, *args)


class _Core:
    def __init__(self):
        self.calls = []

    def click(self, x, y, duration=100):
        self.calls.append((x, y))
        raise OSError(10054, "远程主机强迫关闭了一个现有的连接。", None, 10054)


def _mt():
    mt = bare_new(MiniTouch)
    mt.logger = _Logger()
    mt.serial = "emulator-5560"
    mt._released = False
    mt._shutdown_requested = mock.Mock()
    mt._shutdown_requested.is_set.return_value = False
    mt._core_lock = __import__("threading").RLock()
    mt._mt_core = _Core()
    mt._reconnect = mock.Mock(return_value=False)
    return mt


class DisconnectDetectionTest(unittest.TestCase):
    def test_10054_is_disconnect(self):
        mt = _mt()
        self.assertTrue(mt._is_disconnect_error(
            OSError(10054, "远程主机强迫关闭了一个现有的连接。", None, 10054)))
        self.assertTrue(mt._is_disconnect_error(
            OSError(10053, "你的主机中的软件中止了一个已建立的连接。", None, 10053)))
        self.assertTrue(mt._is_disconnect_error(
            RuntimeError("ConnectionResetError: [WinError 10054]")))
        self.assertFalse(mt._is_disconnect_error(RuntimeError("元素未定义")))

    def test_click_10054_triggers_reconnect_and_returns_false(self):
        mt = _mt()
        result = mt.click(100, 200)
        self.assertFalse(result)
        mt._reconnect.assert_called_once()
        self.assertEqual(mt._mt_core.calls, [(100, 200)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
