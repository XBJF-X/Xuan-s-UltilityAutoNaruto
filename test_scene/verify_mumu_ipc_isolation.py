# -*- coding: utf-8 -*-
"""MuMu external_renderer_ipc 串线修复回归（2026-12-29）。

现场：Config_10（MuMu 实例 5，串口 127.0.0.1:16544）首个运行轮次读到的是
Config_7（实例 3，串口 127.0.0.1:16480）的画面；Config_10 的 release 又让
Config_7 的 nemu_get_display_id 返回 -1（共享 RPC 被 disconnect 打断）。

修复：
  * 进程级 RLock 串行化所有 nemu_* 原生调用与 load/connect/init_screencap/reload 序列；
  * 显式 release 后递增进程级 IPC epoch → 其它实例下一帧前重连；
    _reload 不抬升 epoch（避免所有实例互相触发无限重连阶梯）；
  * 原生截图在锁内复制像素，cvtColor/resize/flip 在锁外；
  * 日志带 config_id / 实例 / serial / handle / epoch / 入口。

本测试全部使用 fake DLL 函数指针：不 import/加载真实 DLL，不触碰 ADB/模拟器。
"""
from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.legacy.Screen import MuMu as mumu_mod  # noqa: E402
from backend.core.legacy.Screen.MuMu import MuMu  # noqa: E402


# 每实例一帧的 RGBA 纯色：cvtColor(RGBA2BGR) 后应得到 (b, g, r)。
_COLORS_RGBA = {
    3: (30, 60, 90, 255),      # Config_7 / 实例 3 → BGR (90, 60, 30)
    5: (150, 200, 250, 255),   # Config_10 / 实例 5 → BGR (250, 200, 150)
    1: (200, 40, 10, 255),     # Config_3 / 实例 1 → BGR (10, 40, 200)
}


class _Cfg:
    def __init__(self, config_id, **values):
        self.config_id = config_id
        self._values = values

    def get_config(self, key, default=None):
        return self._values.get(key, default)


class FakeNemuDll:
    """模拟进程内唯一 DLL 的共享原生状态。

    disconnect 会像真实现场一样把其它 handle 一并失效（共享 RPC 被断开）；
    修复后其它实例应在调用原生 API 之前先按 epoch 重连。
    """

    def __init__(self, width=16, height=9):
        self.width = int(width)
        self.height = int(height)
        self._state_lock = threading.Lock()
        self._active_lock = threading.Lock()
        self.handles = {}
        self.next_handle = 10
        self.active = 0
        self.max_active = 0
        self.overlap = False
        self.slow = 0.0
        self.connect_log = []
        self.disconnect_calls = 0
        self.capture_calls = 0
        self.display_id_calls = 0
        self.invalid_capture_calls = 0
        self.invalid_display_calls = 0
        self.native_without_ipc_lock = 0
        self.lock_probe = None
        self.invalidate_all_on_disconnect = True

    # -- 原生调用计数（测试断言用） -------------------------------------
    def _begin(self):
        if self.lock_probe is not None and not self.lock_probe():
            with self._state_lock:
                self.native_without_ipc_lock += 1
        with self._active_lock:
            self.active += 1
            if self.active > self.max_active:
                self.max_active = self.active
            if self.active > 1:
                self.overlap = True

    def _end(self):
        with self._active_lock:
            self.active -= 1

    # -- fake nemu_* ----------------------------------------------------
    def connect(self, path, index):
        self._begin()
        try:
            if self.slow:
                time.sleep(self.slow)
            with self._state_lock:
                handle = self.next_handle
                self.next_handle += 1
                self.connect_log.append(int(index))
                self.handles[handle] = int(index)
                return handle
        finally:
            self._end()

    def disconnect(self, handle):
        self._begin()
        try:
            with self._state_lock:
                self.disconnect_calls += 1
                self.handles.pop(handle, None)
                if self.invalidate_all_on_disconnect:
                    # 现场 12:55:48：Config_10 的 nemu_disconnect(handle=3)
                    # 让 Config_7 正在用的 handle 全部失效。
                    self.handles.clear()
        finally:
            self._end()

    def get_display_id(self, handle, pkg, app_index):
        with self._state_lock:
            self.display_id_calls += 1
            valid = handle in self.handles
            if not valid:
                self.invalid_display_calls += 1
            return 0 if valid else -1

    def capture_display(self, handle, display_id, buffer_size, width_ptr, height_ptr, pixels):
        self._begin()
        try:
            if self.slow:
                time.sleep(self.slow)
            with self._state_lock:
                self.capture_calls += 1
                valid = handle in self.handles
                index = self.handles.get(handle)
                if not valid:
                    self.invalid_capture_calls += 1
            if not valid:
                return 2
            # width/height 是 _init_screencap / screencap 传进来的 c_int 临时对象。
            width_ptr._obj.value = self.width
            height_ptr._obj.value = self.height
            if buffer_size == 0 or pixels is None:
                return 0
            rgba = _COLORS_RGBA[index]
            data = bytes(rgba) * (self.width * self.height)
            ctypes.memmove(pixels, data, len(data))
            return 0
        finally:
            self._end()


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        try:
            self.messages.append(record.getMessage())
        except Exception:
            self.messages.append(str(record.msg))


def _make_screen(dll, index, config_id, serial):
    cfg = _Cfg(
        config_id,
        **{
            "MuMu安装路径": "C:/fake_mumu",
            "MuMu实例索引": index,
            "MuMu操作应用包名": "com.tencent.KiHan",
        }
    )
    logger = logging.getLogger(f"verify.mumu_ipc_isolation.{config_id}.{index}")
    logger.handlers[:] = []
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    handler = _ListHandler()
    logger.addHandler(handler)

    screen = MuMu(cfg, logger)
    screen.current_inst_index = index
    screen._effective_serial = serial
    # 绕过真实 DLL 加载：只替换 load，其余走真实 MuMu.init/_reload/screencap 链路。
    screen._load_mumu_library = lambda: True
    screen.connect_func = dll.connect
    screen.disconnect_func = dll.disconnect
    screen.get_display_id_func = dll.get_display_id
    screen.capture_display_func = dll.capture_display
    screen._test_logs = handler.messages
    return screen


def _assert_instance_frame(test, frame, index):
    test.assertIsNotNone(frame)
    test.assertEqual(tuple(frame.shape), (900, 1600, 3))
    # 纯色帧，取中心像素验证颜色 → 画面归属实例 index。
    bgr = _COLORS_RGBA[index]
    expected = (bgr[2], bgr[1], bgr[0])
    got = tuple(int(v) for v in frame[450, 800])
    test.assertEqual(got, expected, f"画面不属于 MuMu 实例 {index}: {got}")


class MuMuIpcIsolationTest(unittest.TestCase):
    def setUp(self):
        self._epoch_before = mumu_mod._current_nemu_ipc_epoch()
        self.addCleanup(self._restore_epoch)

    def _restore_epoch(self):
        # 本测试文件的每个用例都用一个独立 fake DLL；恢复进程级世代，避免
        # 用例间残留状态影响后续脚本（只改测试进程内存变量）。
        with mumu_mod._NEMU_IPC_LOCK:
            mumu_mod._NEMU_IPC_EPOCH = self._epoch_before

    # ------------------------------------------------------------------
    def test_01_concurrent_init_and_capture_are_serialized(self):
        dll = FakeNemuDll()
        dll.lock_probe = lambda: mumu_mod._NEMU_IPC_LOCK._is_owned()
        screens = [
            _make_screen(dll, 3, "Config_7", "127.0.0.1:16480"),
            _make_screen(dll, 5, "Config_10", "127.0.0.1:16544"),
            _make_screen(dll, 1, "Config_3", "127.0.0.1:16416"),
        ]
        dll.slow = 0.01
        barrier = threading.Barrier(len(screens))
        errors = []

        def init_one(s):
            try:
                barrier.wait(timeout=5)
                s.init()
            except Exception as e:  # 记录线程异常，主线程断言
                errors.append(e)

        threads = [threading.Thread(target=init_one, args=(s,)) for s in screens]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
            self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        for s in screens:
            self.assertTrue(s.inited)
            self.assertTrue(s.ready)

        # 没加锁时 fake connect/capture 的 sleep 会让 active 同时 >1。
        self.assertFalse(dll.overlap, "并发原生调用未串行化")
        self.assertEqual(dll.max_active, 1)
        self.assertEqual(dll.native_without_ipc_lock, 0)

        # 并发取帧：返回值必须是各自实例的颜色；不能读到别的实例。
        dll.slow = 0.004
        barrier2 = threading.Barrier(len(screens))
        frames = [None] * len(screens)
        cap_errors = []

        def cap_one(i):
            try:
                barrier2.wait(timeout=5)
                frames[i] = screens[i].screencap()
            except Exception as e:
                cap_errors.append(e)

        threads = [threading.Thread(target=cap_one, args=(i,)) for i in range(len(screens))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
            self.assertFalse(t.is_alive())
        self.assertEqual(cap_errors, [])
        self.assertFalse(dll.overlap, "并发 screencap 原生调用未串行化")
        self.assertEqual(dll.max_active, 1)
        self.assertEqual(dll.native_without_ipc_lock, 0)
        for screen, frame in zip(screens, frames):
            _assert_instance_frame(self, frame, screen.current_inst_index)
        for s in screens:
            s.release()

    # ------------------------------------------------------------------
    def test_02_release_bumps_epoch_and_peers_reload_once_before_capture(self):
        dll = FakeNemuDll()
        a = _make_screen(dll, 3, "Config_7", "127.0.0.1:16480")
        b = _make_screen(dll, 5, "Config_10", "127.0.0.1:16544")
        c = _make_screen(dll, 1, "Config_3", "127.0.0.1:16416")
        for s in (a, b, c):
            s.init()
        # 初始化阶段 + 第一帧都不应触发重连（初始 connect 不 bump epoch）。
        _assert_instance_frame(self, b.screencap(), 5)
        _assert_instance_frame(self, c.screencap(), 1)
        counts = Counter(dll.connect_log)
        self.assertEqual(counts[3], 1)
        self.assertEqual(counts[5], 1)
        self.assertEqual(counts[1], 1)

        epoch_before = mumu_mod._current_nemu_ipc_epoch()
        a.release()
        self.assertEqual(mumu_mod._current_nemu_ipc_epoch(), epoch_before + 1)

        # a.release() 的 nemu_disconnect 清空了共享 handle；b 必须在下一帧
        # 之前先按 epoch 重连，不能拿失效 handle 调 display_id/capture。
        _assert_instance_frame(self, b.screencap(), 5)
        self.assertEqual(dll.invalid_display_calls, 0)
        self.assertEqual(dll.invalid_capture_calls, 0)
        self.assertEqual(Counter(dll.connect_log)[5], 2, "Config_10 应重连一次")
        self.assertEqual(Counter(dll.connect_log)[3], 1, "已 release 的实例不应被重连")

        # c 第一次看到 epoch 变化，重连一次。
        _assert_instance_frame(self, c.screencap(), 1)
        self.assertEqual(Counter(dll.connect_log)[1], 2)
        self.assertEqual(dll.invalid_display_calls, 0)
        self.assertEqual(dll.invalid_capture_calls, 0)

        # 之后所有实例都稳定在同一 epoch，多次取帧不再有任何重连（无阶梯）。
        stable = Counter(dll.connect_log)
        for _ in range(4):
            _assert_instance_frame(self, b.screencap(), 5)
            _assert_instance_frame(self, c.screencap(), 1)
        self.assertEqual(Counter(dll.connect_log), stable)
        self.assertEqual(mumu_mod._current_nemu_ipc_epoch(), epoch_before + 1)
        b.release()
        c.release()

    # ------------------------------------------------------------------
    def test_03_release_without_handle_and_double_release(self):
        dll = FakeNemuDll()
        never = _make_screen(dll, 3, "Config_7", "127.0.0.1:16480")
        e0 = mumu_mod._current_nemu_ipc_epoch()
        never.release()
        self.assertEqual(mumu_mod._current_nemu_ipc_epoch(), e0,
                         "没有 handle 的 release 不应抬升 epoch")

        s = _make_screen(dll, 5, "Config_10", "127.0.0.1:16544")
        s.init()
        e1 = mumu_mod._current_nemu_ipc_epoch()
        s.release()
        s.release()  # ScreenManager.release + __del__ 这类重复释放
        self.assertEqual(mumu_mod._current_nemu_ipc_epoch(), e1 + 1,
                         "同一句柄重复 release 只能抬升一次")

    # ------------------------------------------------------------------
    def test_04_capture_after_release_is_rejected_without_native_call(self):
        dll = FakeNemuDll()
        s = _make_screen(dll, 5, "Config_10", "127.0.0.1:16544")
        s.init()
        s.release()
        before = dll.capture_calls
        self.assertIsNone(s.screencap())
        self.assertEqual(dll.capture_calls, before,
                         "release 后不得再用旧 handle 调 nemu_capture_display")
        self.assertTrue(any("连接已释放" in m for m in s._test_logs))

    # ------------------------------------------------------------------
    def test_05_reload_repair_does_not_advance_epoch_or_cascade(self):
        dll = FakeNemuDll()
        a = _make_screen(dll, 3, "Config_7", "127.0.0.1:16480")
        b = _make_screen(dll, 5, "Config_10", "127.0.0.1:16544")
        a.init()
        b.init()
        e0 = mumu_mod._current_nemu_ipc_epoch()
        self.assertTrue(a._reload())
        self.assertEqual(mumu_mod._current_nemu_ipc_epoch(), e0,
                         "_reload 不能抬升 epoch（否则其它实例全部过期→无限重连）")
        self.assertEqual(a._ipc_epoch, e0)
        # 另一个实例不会因为 a 的局部重连而重连。
        before = Counter(dll.connect_log)
        _assert_instance_frame(self, b.screencap(), 5)
        self.assertEqual(Counter(dll.connect_log), before)
        a.release()
        b.release()

    # ------------------------------------------------------------------
    def test_06_log_fields_are_complete_and_never_bleed_config_id(self):
        dll = FakeNemuDll()
        a = _make_screen(dll, 3, "Config_7", "127.0.0.1:16480")
        b = _make_screen(dll, 5, "Config_10", "127.0.0.1:16544")
        a.init()
        b.init()
        logs_a = "\n".join(a._test_logs)
        logs_b = "\n".join(b._test_logs)

        for text, cid, idx, serial in (
            (logs_a, "Config_7", "实例=3", "serial=127.0.0.1:16480"),
            (logs_b, "Config_10", "实例=5", "serial=127.0.0.1:16544"),
        ):
            self.assertIn(f"config_id={cid}", text)
            self.assertIn(idx, text)
            self.assertIn(serial, text)
            self.assertIn("handle=", text)
            self.assertIn("epoch=", text)
            self.assertIn("入口=init", text)
        self.assertNotIn("Config_10", logs_a, "Config_7 的日志串入了 Config_10")
        self.assertNotIn("Config_7", logs_b, "Config_10 的日志串入了 Config_7")

        a.release()
        logs_b = "\n".join(b._test_logs)
        self.assertNotIn("Config_7", logs_b)
        self.assertIn("config_id=Config_7", "\n".join(a._test_logs))
        self.assertIn("连接世代递增", "\n".join(a._test_logs))
        self.assertIn("入口=release", "\n".join(a._test_logs))

        _assert_instance_frame(self, b.screencap(), 5)
        logs_b = "\n".join(b._test_logs)
        self.assertIn("连接世代变化", logs_b)
        self.assertIn("入口=screencap", logs_b)
        self.assertIn("入口=reload", logs_b)
        self.assertIn("config_id=Config_10", logs_b)
        self.assertNotIn("Config_7", logs_b)
        b.release()

    # ------------------------------------------------------------------
    def test_07_cvtcolor_runs_outside_ipc_lock_but_native_inside(self):
        dll = FakeNemuDll()
        dll.lock_probe = lambda: mumu_mod._NEMU_IPC_LOCK._is_owned()
        s = _make_screen(dll, 5, "Config_10", "127.0.0.1:16544")
        s.init()
        seen = {}
        real_cvt = mumu_mod.cv2.cvtColor

        def probe_cvt(*args, **kwargs):
            seen["lock_held_during_cvt"] = mumu_mod._NEMU_IPC_LOCK._is_owned()
            return real_cvt(*args, **kwargs)

        with mock.patch.object(mumu_mod.cv2, "cvtColor", side_effect=probe_cvt):
            frame = s.screencap()
        _assert_instance_frame(self, frame, 5)
        self.assertFalse(seen.get("lock_held_during_cvt"),
                         "cvtColor/numpy 转换不能持全局 IPC 锁")
        self.assertEqual(dll.native_without_ipc_lock, 0,
                         "原生 nemu_* 调用必须在全局 IPC 锁内")
        s.release()


if __name__ == "__main__":
    unittest.main(verbosity=2)
