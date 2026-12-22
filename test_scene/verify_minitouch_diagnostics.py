# -*- coding: utf-8 -*-
"""MiniTouch 握手失败扩展诊断回归（全 fake，不连接真实 adb/设备/socket）。

覆盖现场无法定位的四类信息：
1. minitouch 启动子进程退出码 / 是否仍在运行 + stdout/stderr 尾部；
2. 握手原始响应字节（长度/repr/hex）；
3. adb forward --list 中本设备相关转发；
4. 旧抽象 socket/进程占用（ps / /proc/net/unix / PID status/fd）。
"""
from _factories import bare_new
import logging
import sys
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

try:
    from backend.core.legacy.Control import MiniTouch as mt_module
    _MT_IMPORT_ERROR = None
except Exception as e:  # pragma: no cover - minidevice 缺失时跳过
    mt_module = None
    _MT_IMPORT_ERROR = e

LOG = logging.getLogger("verify.minitouch.diagnostics")
LOG.propagate = False


class _CaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


class _FakeProc:
    def __init__(self, poll_result=None, out=b"", err=b"", communicate_error=None):
        self._poll = poll_result
        self._out = out
        self._err = err
        self._communicate_error = communicate_error

    def poll(self):
        return self._poll

    def communicate(self, timeout=None):
        if self._communicate_error is not None:
            raise self._communicate_error
        return self._out, self._err


class _FakeRealSubprocess:
    PIPE = -1
    DEVNULL = -2

    def __init__(self, proc):
        self.proc = proc
        self.kwargs = None

    def Popen(self, *args, **kwargs):
        self.kwargs = kwargs
        return self.proc


class _FakeDevice:
    def __init__(self, outputs, fail=False):
        self.outputs = outputs
        self.fail = fail

    def shell(self, command, *args, **kwargs):
        if self.fail:
            raise RuntimeError("shell boom")
        return self.outputs.get(command, "")


class _FakeReader:
    def __init__(self, lines):
        self.lines = list(lines)
        self.closed = False

    def readline(self):
        return self.lines.pop(0) if self.lines else b""

    def close(self):
        self.closed = True


class _FakeSocket:
    def __init__(self, lines):
        self.reader = _FakeReader(lines)
        self.timeout = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def settimeout(self, timeout):
        self.timeout = timeout

    def makefile(self, mode):
        return self.reader


class _FakeAdb:
    def __init__(self, device=None, forwards=None, forward_error=None):
        self.device_obj = device
        self.forwards = forwards or []
        self.forward_error = forward_error

    def device(self, serial):
        return self.device_obj

    def forward_list(self, serial=None):
        if self.forward_error is not None:
            raise self.forward_error
        return list(self.forwards)


def _make_mt(serial="emulator-5554"):
    mt = bare_new(mt_module.MiniTouch)
    mt.logger = LOG
    mt.serial = serial
    mt._last_minitouch_start = ""
    # 本文件注入 fake adb，显式开启真实实例的 ADB 现场诊断开关。
    mt._capture_evidence_enabled = True
    return mt


@unittest.skipIf(mt_module is None,
                 f"缺少 minidevice（{_MT_IMPORT_ERROR}）：MiniTouch 诊断用例无法导入被测模块")
class StartCaptureTest(unittest.TestCase):
    """验证 minidevice Popen 包装与启动进程摘要（不启动真实进程）。"""

    def test_proxy_redirects_stdio_only_when_sink_active(self):
        proc = _FakeProc(poll_result=None)
        real = _FakeRealSubprocess(proc)
        proxy = mt_module._MinitouchPopenProxy(real)
        cmd = ["adb.exe", "-s", "emulator-5554", "shell", "/data/local/tmp/minitouch"]
        with mock.patch.object(mt_module, "_MINITOUCH_START_CAPTURE",
                               threading.local()):
            # 无 sink：完全透传，保持 minidevice 原本的 DEVNULL
            proxy.Popen(cmd, stdout=real.DEVNULL, stderr=real.DEVNULL)
            self.assertEqual(real.kwargs["stdout"], real.DEVNULL)
            self.assertEqual(real.kwargs["stderr"], real.DEVNULL)
            # 有 sink：改管道并记录句柄
            sink = []
            mt_module._MINITOUCH_START_CAPTURE.sink = sink
            try:
                proxy.Popen(cmd, stdout=real.DEVNULL, stderr=real.DEVNULL)
            finally:
                mt_module._MINITOUCH_START_CAPTURE.sink = None
        self.assertEqual(real.kwargs["stdout"], real.PIPE)
        self.assertEqual(real.kwargs["stderr"], real.PIPE)
        self.assertEqual(len(sink), 1)
        self.assertIs(sink[0]["proc"], proc)
        self.assertEqual(sink[0]["args"], [cmd])

    def test_summary_reports_exit_code_and_output_tail(self):
        mt = _make_mt()
        proc = _FakeProc(poll_result=2, out=b"stdout-data", err=b"stderr-line\n")
        summary = mt._summarize_start_capture([{
            "args": (["adb.exe", "-s", "emulator-5554", "shell",
                      "/data/local/tmp/minitouch"],),
            "proc": proc,
        }])
        self.assertIn("exit_code=2", summary)
        self.assertIn("stdout_tail='stdout-data'", summary)
        self.assertIn("stderr_tail='stderr-line\\n'", summary)
        self.assertIn("/data/local/tmp/minitouch", summary)

    def test_summary_reports_running_process_without_exit_code(self):
        mt = _make_mt()
        summary = mt._summarize_start_capture([{
            "args": (["adb.exe", "-s", "emulator-5554", "shell",
                      "/data/local/tmp/minitouch"],),
            "proc": _FakeProc(poll_result=None),
        }])
        self.assertIn("exit_code=<未退出：进程仍在运行>", summary)

    def test_summary_handles_launch_error_and_empty_capture(self):
        mt = _make_mt()
        self.assertIn("启动子进程异常: OSError: boom",
                      mt._summarize_start_capture([{
                          "args": [], "proc": None,
                          "error": "OSError: boom"}]))
        self.assertIn("未捕获到 minitouch 启动子进程",
                      mt._summarize_start_capture([]))

    def test_build_core_sets_and_clears_capture_sink_on_failure(self):
        mt = _make_mt()
        seen = []

        class _FailingCore:
            def __init__(self, serial):
                sink = getattr(mt_module._MINITOUCH_START_CAPTURE, "sink", None)
                seen.append(sink is not None)
                raise ValueError("handshake failed")

        with mock.patch.object(mt_module, "MiniTouchCore", _FailingCore):
            with self.assertRaises(RuntimeError):
                mt._build_core()
        self.assertEqual(seen, [True], "构造 minidevice 核心期间应启用线程捕获 sink")
        self.assertIsNone(
            getattr(mt_module._MINITOUCH_START_CAPTURE, "sink", None),
            "构造结束必须清除 sink，避免影响后续 Popen")
        self.assertIn("未捕获到 minitouch 启动子进程", mt._last_minitouch_start)


@unittest.skipIf(mt_module is None,
                 f"缺少 minidevice（{_MT_IMPORT_ERROR}）：MiniTouch 诊断用例无法导入被测模块")
class DiagnoseCollectionTest(unittest.TestCase):
    """验证 _diagnose_minitouch_failure 采集四类现场信息（全 fake）。"""

    def setUp(self):
        self.handler = _CaptureHandler()
        LOG.addHandler(self.handler)
        self.mt = _make_mt()
        self.mt._last_minitouch_start = (
            "cmd=adb.exe -s emulator-5554 shell /data/local/tmp/minitouch; "
            "exit_code=<未退出：进程仍在运行>")
        self.forwards = [
            types.SimpleNamespace(serial="emulator-5554", local="tcp:23456",
                                  remote="localabstract:minitouch"),
            types.SimpleNamespace(serial="emulator-5556", local="tcp:23457",
                                  remote="localabstract:minitouch"),
        ]
        outputs = {
            "ls -ld /data/local/tmp/minitouch":
                "-rwxrwxrwx 1 shell shell 27464 2026-12-20 15:48 /data/local/tmp/minitouch",
            "pidof minitouch": "10159",
            "getprop ro.product.cpu.abi": "x86_64",
            "getprop ro.build.version.sdk": "32",
            "ps -A": (
                "USER PID PPID VSZ RSS WCHAN ADDR S NAME\n"
                "shell 10159 1 12345 6789 0 0 S minitouch\n"
                "shell 222 1 1 1 0 0 S unrelated-daemon\n"),
            "cat /proc/net/unix": (
                "Num RefCount Protocol Flags Type St Inode Path\n"
                "0000: 00000002 00000000 00010000 0001 01 12345 @minitouch\n"
                "0000: 00000002 00000000 00010000 0001 01 12346 @other\n"),
            "cat /proc/10159/status": (
                "Name:\tminitouch\nState:\tS (sleeping)\nPPid:\t1\n"
                "Uid:\t2000\t2000\t2000\t2000\nThreads:\t1\n"),
            "ls -l /proc/10159/fd": (
                "lrwx------ 1 shell shell 64 2026-12-20 15:48 3 -> socket:[12345]\n"
                "lrwx------ 1 shell shell 64 2026-12-20 15:48 4 -> /dev/null\n"),
        }
        self.device = _FakeDevice(outputs)
        self.adb = _FakeAdb(device=self.device, forwards=self.forwards)
        self.sock = _FakeSocket([b"v 1\n", b""])
        self.connect_args = []

        def fake_connect(address, timeout=None):
            self.connect_args.append((address, timeout))
            return self.sock

        self.patches = [
            mock.patch.object(mt_module, "adb", self.adb),
            mock.patch.object(mt_module.socket, "create_connection", fake_connect),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        LOG.removeHandler(self.handler)

    def _logs(self):
        return "\n".join(self.handler.messages)

    def test_collects_forward_raw_handshake_socket_and_process_info(self):
        self.mt._diagnose_minitouch_failure("启动 minidevice minitouch 核心（推送/转发/socket 握手）")
        logs = self._logs()
        # 1) 启动进程退出码/运行状态
        self.assertIn("启动进程: cmd=adb.exe", logs)
        self.assertIn("exit_code=<未退出：进程仍在运行>", logs)
        # 2) adb forward --list：列出本设备与其它实例的 minitouch 转发（便于看旧转发/串扰），
        #    但握手探测只连接本设备匹配项，不碰其它实例。
        self.assertIn("adb forward --list: serial=emulator-5554 local=tcp:23456", logs)
        self.assertIn("adb forward --list: serial=emulator-5556 local=tcp:23457", logs)
        # 3) 握手原始字节
        self.assertEqual(self.connect_args, [(("127.0.0.1", 23456), 1.0)])
        self.assertIn("握手原始 line1 len=4 repr=b'v 1\\n'", logs)
        self.assertIn("hex=7620310a", logs)
        self.assertIn("握手原始 line2 len=0 repr=b''", logs)
        # 4) 旧抽象 socket / 进程占用
        self.assertIn("$ ps -A ->", logs)
        self.assertIn("minitouch", logs)
        self.assertIn("$ cat /proc/net/unix ->", logs)
        self.assertIn("@minitouch", logs)
        self.assertNotIn("@other", logs)
        self.assertIn("$ cat /proc/10159/status ->", logs)
        self.assertIn("State:", logs)
        self.assertIn("Name:", logs)
        self.assertNotIn("Threads:", logs)
        self.assertIn("$ ls -l /proc/10159/fd ->", logs)
        self.assertIn("socket:[12345]", logs)
        self.assertNotIn("/dev/null", logs)
        # 原基础诊断保留
        self.assertIn("getprop ro.product.cpu.abi", logs)
        self.assertIn("x86_64", logs)

    def test_diagnose_never_raises_when_adb_and_probe_fail(self):
        self.adb.forward_error = RuntimeError("forward boom")
        self.device.fail = True
        self.mt._last_minitouch_start = ""
        self.mt._diagnose_minitouch_failure("重建尝试 3/3")
        logs = self._logs()
        self.assertIn("adb forward --list 失败: forward boom", logs)
        self.assertIn("启动进程: 未捕获到 minitouch 启动子进程", logs)
        # 单条 adb shell 命令失败只降级记录该条，不应让整个诊断抛异常
        self.assertIn("$ pidof minitouch -> <执行失败: shell boom>", logs)
        self.assertIn("无可用 minitouch forward，跳过探测", logs)

    def test_missing_forward_skips_raw_probe(self):
        self.adb.forwards = []
        self.mt._diagnose_minitouch_failure("单测")
        logs = self._logs()
        self.assertIn("adb forward --list: 空", logs)
        self.assertIn("无可用 minitouch forward，跳过探测", logs)
        self.assertEqual(self.connect_args, [], "无匹配 forward 时不应发起 socket 连接")


if __name__ == "__main__":
    unittest.main(verbosity=2)
