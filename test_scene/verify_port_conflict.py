# -*- coding: utf-8 -*-
"""回归：adb 端口占用诊断（Todo「雷电和 MuMu 同时运行 / 同端口被占」，统一待办 T4）。

场景：MuMu 的 adb 端口被雷电（或另一个实例）占住时，用户只会看到"串口连不上"，
不知道是谁占的。本模块把"端口 → 进程 → 模拟器家族"查出来，与配置里选的
模拟器类型比对，给出可执行提示；**纯诊断，不阻断启动**（占用也可能是同家族实例）。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.services import port_inspector as pi  # noqa: E402


class _Conn:
    """psutil 连接对象的替身（多带一个 process_name 便于注入）。"""

    def __init__(self, port, pid=0, status="LISTEN", process_name=""):
        class _Addr:
            pass

        addr = _Addr()
        addr.port = port
        self.laddr = addr
        self.pid = pid
        self.status = status
        self.process_name = process_name


class ParseTest(unittest.TestCase):
    def test_loopback_ports(self):
        self.assertEqual(pi.parse_loopback_port("127.0.0.1:16384"), 16384)
        self.assertEqual(pi.parse_loopback_port("localhost:5555"), 5555)
        self.assertEqual(pi.parse_loopback_port("127.0.0.1：16385"), 16385, "全角冒号")

    def test_non_loopback_ignored(self):
        self.assertEqual(pi.parse_loopback_port("emulator-5560"), 0)
        self.assertEqual(pi.parse_loopback_port("192.168.1.5:16384"), 0, "局域网真机不查")
        self.assertEqual(pi.parse_loopback_port(""), 0)


class FamilyTest(unittest.TestCase):
    def test_known_processes(self):
        self.assertEqual(pi.family_of_process("Ld9BoxHeadless.exe"), "ld")
        self.assertEqual(pi.family_of_process("MuMuVMMHeadless.exe"), "mumu")
        self.assertEqual(pi.family_of_process("MUMUPLAYERGLOBAL.EXE"), "mumu", "大小写无关")

    def test_unknown_process(self):
        self.assertEqual(pi.family_of_process("chrome.exe"), "")


class FindListenerTest(unittest.TestCase):
    def test_finds_listening_process(self):
        found = pi.find_listener(16384, [_Conn(16384, 111, process_name="Ld9BoxHeadless.exe")])
        self.assertEqual(found["pid"], 111)
        self.assertEqual(found["family"], "ld")

    def test_ignores_non_listen_and_other_ports(self):
        conns = [
            _Conn(16384, 0, status="ESTABLISHED", process_name="dnplayer.exe"),
            _Conn(16385, 222, process_name="MuMuPlayer.exe"),
        ]
        self.assertEqual(pi.find_listener(16384, conns), {})

    def test_empty_connections_safe(self):
        self.assertEqual(pi.find_listener(16384, []), {})
        self.assertEqual(pi.find_listener(0, []), {}, "端口 0 直接跳过")


class InspectSerialTest(unittest.TestCase):
    def test_mumu_port_held_by_ld_is_conflict(self):
        result = pi.inspect_serial("127.0.0.1:16384", "mumu",
                                   [_Conn(16384, 111, process_name="Ld9BoxHeadless.exe")])
        self.assertTrue(result["conflict"])
        self.assertIn("雷电", result["message"])
        self.assertIn("16384", result["message"])
        self.assertIn("关闭", result["message"], "要告诉用户怎么处置")

    def test_same_family_is_not_conflict(self):
        result = pi.inspect_serial("127.0.0.1:16384", "mumu",
                                   [_Conn(16384, 111, process_name="MuMuPlayer.exe")])
        self.assertFalse(result["conflict"])
        self.assertEqual(result["family"], "mumu")

    def test_unknown_expected_skips_compare(self):
        result = pi.inspect_serial("127.0.0.1:16384", "",
                                   [_Conn(16384, 111, process_name="Ld9BoxHeadless.exe")])
        self.assertFalse(result["conflict"], "不知道预期家族就不下结论")

    def test_not_listening_is_not_conflict(self):
        result = pi.inspect_serial("127.0.0.1:16384", "mumu", [])
        self.assertFalse(result["conflict"])
        self.assertEqual(result["port"], 16384)
        self.assertEqual(result["process"], "")

    def test_non_loopback_short_circuits(self):
        result = pi.inspect_serial("emulator-5560", "ld", [])
        self.assertEqual(result["port"], 0)
        self.assertFalse(result["conflict"])


class _Cfg:
    def __init__(self, serial="127.0.0.1:16384", kind=2, screen_mode=3):
        self._d = {"串口": serial, "模拟器类型": kind, "截图模式": screen_mode}

    def get_config(self, key, default=None):
        return self._d.get(key, default)


class CheckPortConflictTest(unittest.TestCase):
    def test_returns_message_on_conflict(self):
        from unittest.mock import patch

        with patch.object(pi, "find_listener",
                          return_value={"pid": 1, "process": "Ld9BoxHeadless.exe",
                                        "family": "ld"}):
            message = pi.check_port_conflict(_Cfg(serial="127.0.0.1:16384", kind=2))
        self.assertIn("雷电", message)
        self.assertIn("关闭", message)

    def test_returns_empty_when_no_conflict(self):
        from unittest.mock import patch

        with patch.object(pi, "find_listener", return_value={}):
            self.assertEqual(pi.check_port_conflict(_Cfg()), "")

    def test_other_kind_is_skipped(self):
        """模拟器类型=其他（无法判断家族）时不做比对。"""
        from unittest.mock import patch

        cfg = _Cfg(kind=3, screen_mode=0)          # 3=其他 → detect 返回 other
        with patch.object(pi, "find_listener",
                          return_value={"pid": 1, "process": "Ld9BoxHeadless.exe",
                                        "family": "ld"}) as spy:
            message = pi.check_port_conflict(cfg)
        self.assertEqual(message, "")
        self.assertFalse(spy.called, "其它类型连查都不该查")


class PrecheckWiringTest(unittest.TestCase):
    """预检把冲突当**警告**（放行启动），不拦用户。"""

    def test_conflict_becomes_warning(self):
        from unittest.mock import patch

        from backend.api import scheduler as sched_api

        class _SchedCfg:
            config_path = type("_P", (), {"stem": "Config_1"})()
            _d = {"串口": "127.0.0.1:16384", "截图模式": 3, "模拟器类型": 2}

            def get_config(self, key, default=None):
                return self._d.get(key, default)

        cfg = _SchedCfg()
        with patch.object(sched_api.scheduler_manager, "_instances", {}), \
                patch("backend.api.device.get_adb_serials",
                      return_value=["127.0.0.1:16384"]), \
                patch("backend.services.port_inspector.find_listener",
                      return_value={"pid": 1, "process": "Ld9BoxHeadless.exe",
                                    "family": "ld"}), \
                patch("backend.core.legacy.Control.adb_bootstrap.ensure_adb_device",
                      return_value=True):
            errors, warnings = sched_api._precheck_serial(cfg)
        self.assertEqual(errors, [], "端口被别的模拟器占着也不该直接拦启动")
        self.assertTrue(any("雷电" in w for w in warnings), warnings)


if __name__ == "__main__":
    unittest.main(verbosity=2)
