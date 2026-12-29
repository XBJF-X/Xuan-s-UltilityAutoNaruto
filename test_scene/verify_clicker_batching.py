# -*- coding: utf-8 -*-
"""验证「U2 弃用路由」与「连点器全局单例 + 集中批量提交」。

覆盖三个改动点：

1. ``Control.resolve_control_mode``：控制模式归一化
   - 0 → MiniTouch；1（存量 U2）→ MiniTouch（路由，不重建 U2 实例）；
   - 非法值 / 空值 / None → MiniTouch；
   - 合法值原样返回，枚举实例同样可用。
2. ``touch_batch``：集中批量提交的命令流构造
   - 单周期命令流结构（d…/c/w/u…/c）；
   - N 个周期合并为**一条**命令流，且只出现一次投递（由假控制统计）；
   - hold/interval 的组合与 ``delay_ms`` 返回值；周期数夹到上限。
3. ``ClickEngine``：全局单例 + 长驻线程 + 会话语义
   - 同一设备多次 ``start/stop`` 只创建**一条**工作线程、**一个**引擎实例；
   - 停止后线程仍存活（长驻复用），会话立即停止投递；
   - 运行中 ``update_coordinates`` 立即生效（新坐标进入下一批）；
   - 后注册的会话接管当前连点（同一时刻只有一份坐标在投递）；
   - ``MINITOUCH_MAX_LIFETIME`` 到期触发一次重建。

全部使用假设备/假控制，不触碰真实 adb 与模拟器。

运行方式（**不要把 stdout 接进管道**，受限沙箱下子进程写管道会失败）::

    .\\.venv\\Scripts\\python.exe -X utf8 test_scene\\verify_clicker_batching.py > test_scene\\_clicker_result.txt 2>&1

结果同时写入 ``test_scene/verify_clicker_batching.out.txt``，便于直接读取。
"""
import io
import logging
import os
import sys
import threading
import time
import types
import unittest
from typing import List

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)


def _stub_heavy_deps():
    """屏蔽会在导入期启动外部进程的重依赖。

    ``backend.core.legacy.Control.MiniTouch`` 在模块级 ``from adbutils import adb``，
    而导入 adbutils 会去启动随包分发的 ``adb.exe``（受限沙箱下会弹
    "python application 无法正常启动" 并被拒绝）。本验证只测纯逻辑与引擎调度，
    因此注入哑模块替代 adbutils / minidevice，避免任何外部进程与设备访问。
    """
    if "adbutils" not in sys.modules:
        adbutils = types.ModuleType("adbutils")
        adbutils.adb = types.SimpleNamespace(
            device=lambda *a, **k: None, list=lambda *a, **k: [])
        sys.modules["adbutils"] = adbutils

    if "minidevice" not in sys.modules:
        minidevice = types.ModuleType("minidevice")

        class _FakeMiniTouchCore:  # pragma: no cover - 占位，测试不实例化
            def __init__(self, *a, **k):
                raise RuntimeError("测试环境不应实例化真实 minitouch 核心")

        minidevice.MiniTouch = _FakeMiniTouchCore
        sys.modules["minidevice"] = minidevice

    if "minidevice.utils.command_builder_utils" not in sys.modules:
        utils_mod = types.ModuleType("minidevice.utils")
        cb_mod = types.ModuleType("minidevice.utils.command_builder_utils")

        class _FakeCommandBuilder:  # pragma: no cover - 占位
            def __init__(self):
                self._content = ""

            def append(self, text):
                self._content += text + "\n"

            def commit(self):
                self.append("c")

            def down(self, i, x, y, p):
                self.append(f"d {i} {x} {y} {p}")

            def up(self, i):
                self.append(f"u {i}")

            def wait(self, ms):
                self.append(f"w {ms}")

            def move(self, i, x, y, p):
                self.append(f"m {i} {x} {y} {p}")

            def publish(self, connection):
                self.commit()

            def reset(self):
                self._content = ""

        cb_mod.CommandBuilder = _FakeCommandBuilder
        utils_mod.command_builder_utils = cb_mod
        sys.modules["minidevice.utils"] = utils_mod
        sys.modules["minidevice.utils.command_builder_utils"] = cb_mod


_stub_heavy_deps()

logging.basicConfig(level=logging.CRITICAL)

from backend.core.legacy.Control import (  # noqa: E402
    ControlMode,
    resolve_control_mode,
)
from backend.core.legacy.Control import touch_batch  # noqa: E402
from backend.core.legacy.Control import clicker_engine as ce  # noqa: E402
from backend.core.legacy.Control.clicker_engine import (  # noqa: E402
    ClickEngine,
    ClickerSession,
    get_click_engine,
    shutdown_all_clickers,
)
from backend.core.legacy.Clicker import Clicker  # noqa: E402

_OUT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "verify_clicker_batching.out.txt")


class _TeeStream(io.TextIOBase):
    """把 unittest 输出同时写到内存缓冲区与项目内结果文件。

    受限沙箱下"子进程 → 管道"不可用，因此结果**落盘**而不是依赖 stdout 被捕获。
    """

    def __init__(self, buffer):
        self._buffer = buffer
        self._file = open(_OUT_FILE, "w", encoding="utf-8", errors="replace")

    def write(self, text):
        self._buffer.write(text)
        self._file.write(text)
        self._file.flush()
        return len(text)

    def flush(self):
        self._file.flush()

    def close(self):
        try:
            self._file.close()
        except Exception:
            pass



class _FakeControl:
    """假 MiniTouch 控制实例：记录每一批被投递的命令流。"""

    def __init__(self, max_contacts=10, screen=(1600, 900)):
        self.ready = True
        self.healthy = True
        self.max_contacts = max_contacts
        self._screen = screen
        self.batches: List[str] = []
        self.released = 0
        self.lifted = 0
        self._lock = threading.Lock()

    def probe_alive(self):
        return bool(self.healthy)

    def convert_point(self, x, y):
        return x, y

    def tap_command_batch(self, raw_points, command):
        with self._lock:
            self.batches.append(command)
        return True

    def up_all_contacts(self):
        self.lifted += 1
        return True

    def release(self):
        self.released += 1

    @property
    def batch_count(self):
        with self._lock:
            return len(self.batches)

    def cycles_in_batches(self):
        """统计命令流里出现的 ``d 0 `` 次数 = 实际投递的点击周期数。"""
        with self._lock:
            return sum(b.count("d 0 ") for b in self.batches)


class _FakeControlManager:
    """假控制管理器：可替换当前控制实例（模拟刷新/模式切换）。"""

    def __init__(self, control):
        self._control = control
        self._lock = threading.Lock()
        self.create_calls = 0

    def get_current_control(self):
        with self._lock:
            return self._control

    def replace_current_control(self, control):
        with self._lock:
            old = self._control
            self._control = control
            return old

    def create_control_instance(self):
        self.create_calls += 1
        return _FakeControl()


class _FakeDevice:
    """假 Device：提供 regularize_coordinate 与控制管理器。"""

    def __init__(self, manager, scale=1.0):
        self.control_manager = manager
        self._scale = scale

    def regularize_coordinate(self, x, y):
        return int(x * self._scale), int(y * self._scale)


class TestResolveControlMode(unittest.TestCase):
    """控制模式归一化：U2 一律路由到 MiniTouch。"""

    def test_minitouch_kept(self):
        for raw in (0, "0", ControlMode.MiniTouch):
            self.assertIs(resolve_control_mode(raw), ControlMode.MiniTouch)

    def test_deprecated_u2_routed(self):
        # 存量配置里的 1（U2）必须路由到 MiniTouch，而不是重建 U2
        for raw in (1, "1", " 1 ", ControlMode.U2):
            self.assertIs(
                resolve_control_mode(raw), ControlMode.MiniTouch,
                msg=f"控制模式 {raw!r} 应路由到 MiniTouch")

    def test_invalid_falls_back_to_minitouch(self):
        for raw in (None, "", "  ", "abc", 7, -1, 99, True, False, [], {}):
            self.assertIs(
                resolve_control_mode(raw), ControlMode.MiniTouch,
                msg=f"控制模式 {raw!r} 应回退到 MiniTouch")

    def test_u2_still_importable(self):
        # 枚举成员保留，避免存量代码/数据引用报错
        self.assertEqual(int(ControlMode.U2), 1)
        self.assertEqual(int(ControlMode.MiniTouch), 0)


class TestTouchBatch(unittest.TestCase):
    """集中批量提交的命令流构造。"""

    def test_single_cycle_structure(self):
        cmd, delay = touch_batch.build_tap_batch(
            [[10, 20], [30, 40]], pressure=100, hold_ms=80, cycles=1)
        self.assertEqual(
            cmd,
            "d 0 10 20 100\nd 1 30 40 100\nc\nw 80\nu 0\nu 1\nc\n")
        self.assertEqual(delay, 80)

    def test_multi_cycle_is_one_command_stream(self):
        cycles = 5
        cmd, delay = touch_batch.build_tap_batch(
            [[1, 2]], pressure=100, hold_ms=80, cycles=cycles, interval_ms=150)
        # 5 个周期 → 5 组 down/up，说明"多点同时"语义按周期重复
        self.assertEqual(cmd.count("d 0 1 2 100"), cycles)
        self.assertEqual(cmd.count("u 0"), cycles)
        # 周期之间插入间隔，但最后一个周期后不追加等待
        self.assertEqual(cmd.count("w 150"), cycles - 1)
        self.assertEqual(cmd.count("w 80"), cycles)
        self.assertEqual(delay, 5 * 80 + 4 * 150,
                         "返回值必须是整批显式等待，而不是一个周期的 hold+interval")

    def test_cycles_clamped(self):
        cmd, _ = touch_batch.build_tap_batch(
            [[1, 2]], cycles=10_000, hold_ms=10)
        self.assertEqual(
            cmd.count("d 0 1 2 100"), touch_batch.MAX_CYCLES_PER_PUBLISH)

    def test_returned_delay_equals_sum_of_real_device_waits(self):
        cmd, total = touch_batch.build_tap_batch(
            [[1, 2]], hold_ms=80, cycles=3, interval_ms=50)
        waits = [int(line.split()[1]) for line in cmd.splitlines()
                 if line.startswith("w ")]
        self.assertEqual(waits, [80, 50, 80, 50, 80])
        self.assertEqual(total, sum(waits))
        self.assertEqual(total, 3 * 80 + 2 * 50)

    def test_batch_plan_uses_real_explicit_wait_budget(self):
        """目标 500ms 按 N*hold+(N-1)*interval 选最大 N，不能快速间隔超发。"""
        expected = {
            0: (6, 480),
            20: (5, 480),
            50: (4, 470),
            100: (3, 440),
            150: (2, 310),
            230: (2, 390),
            500: (1, 80),
        }
        for interval_ms, (want_cycles, want_wait) in expected.items():
            cycles = ce._select_batch_cycles(interval_ms)
            wait_ms = ce._batch_explicit_wait_ms(cycles, interval_ms)
            self.assertEqual(cycles, want_cycles, interval_ms)
            self.assertEqual(wait_ms, want_wait, interval_ms)
            self.assertLessEqual(wait_ms, 500, interval_ms)
            if cycles < touch_batch.MAX_CYCLES_PER_PUBLISH:
                self.assertGreater(
                    ce._batch_explicit_wait_ms(cycles + 1, interval_ms), 500,
                    f"interval={interval_ms} 时还能再多一个周期，选择不是最大")

    def test_empty_points_rejected(self):
        with self.assertRaises(ValueError):
            touch_batch.build_tap_batch([], cycles=1)

    def test_hold_zero_omits_wait(self):
        cmd, delay = touch_batch.build_tap_batch(
            [[1, 2]], hold_ms=0, cycles=1)
        self.assertNotIn("w 0", cmd)
        self.assertEqual(delay, 0)


class TestClickEngine(unittest.TestCase):
    """连点引擎：线程/实例复用、会话语义、批量提交。"""

    def setUp(self):
        self.control = _FakeControl()
        self.manager = _FakeControlManager(self.control)
        self.device = _FakeDevice(self.manager)
        self.engines = []

    def tearDown(self):
        for engine in self.engines:
            engine.shutdown()
        shutdown_all_clickers()

    def _make_engine(self, serial="emulator-5558"):
        engine = ClickEngine(self.device, serial, logging.getLogger("test"))
        self.engines.append(engine)
        return engine

    def test_start_stop_reuses_single_thread(self):
        """多次 start/stop 仍复用长驻线程，但每次 start 必须是全新会话。"""
        engine = self._make_engine()
        thread = engine._thread
        thread_ids = set()
        session_ids = set()

        for _ in range(20):
            session = engine.register([(100, 200)])
            session_ids.add(session.session_id)
            thread_ids.add(engine._thread.ident)
            time.sleep(0.02)
            engine.unregister(session)
            self.assertTrue(session.revoked)
            self.assertTrue(session.done_event.wait(1.0))

        self.assertIs(engine._thread, thread, "工作线程被重建")
        self.assertEqual(len(thread_ids), 1, "start/stop 期间线程发生了切换")
        self.assertEqual(len(session_ids), 20, "每次 start 都应获得全新的 session_id")
        self.assertTrue(engine.alive, "引擎线程应长驻，不随任务 stop 退出")

    def test_get_click_engine_is_singleton_per_serial(self):
        """同一串口返回同一个引擎实例（全局单例）。"""
        e1 = get_click_engine(self.device, "emulator-5558")
        e2 = get_click_engine(self.device, "emulator-5558")
        self.engines.append(e1)
        self.assertIs(e1, e2)

        e3 = get_click_engine(self.device, "emulator-5560")
        self.engines.append(e3)
        self.assertIsNot(e1, e3)

    def test_stop_halts_delivery_immediately(self):
        """stop() 后不再投递新的批次。"""
        engine = self._make_engine()
        session = engine.register()
        session.begin([(100, 200)])
        deadline = time.perf_counter() + 2.0
        while self.control.batch_count == 0 and time.perf_counter() < deadline:
            time.sleep(0.01)
        self.assertGreater(self.control.batch_count, 0, "连点未产生任何批次")

        session.stop()
        engine.unregister(session)
        # 等在途批次收尾，之后计数必须不再增长
        time.sleep(0.3)
        settled = self.control.batch_count
        time.sleep(0.5)
        self.assertEqual(self.control.batch_count, settled, "stop 后仍在投递点击")

    def test_batch_submission_is_concentrated(self):
        """集中批量提交：每批包含多个周期，往返次数远小于周期数。"""
        engine = self._make_engine()
        session = engine.register()
        session.begin([(100, 200)])
        deadline = time.perf_counter() + 3.0
        while self.control.batch_count < 2 and time.perf_counter() < deadline:
            time.sleep(0.01)
        session.stop()
        engine.unregister(session)

        cycles = self.control.cycles_in_batches()
        batches = self.control.batch_count
        self.assertGreater(batches, 0)
        self.assertGreaterEqual(
            cycles, batches * 2,
            f"批量提交未生效：{cycles} 个周期只用了 {batches} 次往返")

    def test_update_coordinates_takes_effect_live(self):
        """运行中更新坐标立即生效（旧实现需先 stop 再 start）。"""
        engine = self._make_engine()
        session = engine.register()
        session.begin([(111, 222)])
        deadline = time.perf_counter() + 2.0
        while self.control.batch_count == 0 and time.perf_counter() < deadline:
            time.sleep(0.01)

        session.set_coordinates([(333, 444)])
        deadline = time.perf_counter() + 2.0
        while "333" not in "".join(self.control.batches[-3:]) \
                and time.perf_counter() < deadline:
            time.sleep(0.01)
        session.stop()
        engine.unregister(session)
        self.assertIn("333 444", "".join(self.control.batches),
                      "更新后的坐标未被投递")

    def test_latest_session_takes_over(self):
        """新会话接管即永久撤销旧会话；旧会话在 B 结束后也不得复活。"""
        engine = self._make_engine()
        first = engine.register([(10, 10)])
        second = engine.register([(20, 20)])
        self.assertTrue(first.revoked, "新会话接管时必须立即永久撤销旧 owner")
        self.assertTrue(first.done_event.wait(2.0), "旧 owner 应退出并记完成")

        deadline = time.perf_counter() + 2.0
        while "20 20" not in "".join(self.control.batches[-2:]) \
                and time.perf_counter() < deadline:
            time.sleep(0.01)
        settled_count = self.control.batch_count
        second.stop()
        engine.unregister(second)
        self.assertTrue(second.done_event.wait(2.0))
        time.sleep(0.2)

        self.assertIn("20 20", "".join(self.control.batches), "接管后的会话未投递")
        self.assertEqual(self.control.batch_count, settled_count,
                         "停止 B 后旧 A 被重新扶正并继续投递")
        self.assertIsNone(engine.current_session())
        with self.assertRaises(RuntimeError):
            engine.promote(first)
        with self.assertRaises(RuntimeError):
            first.begin([(30, 30)])

    def test_unhealthy_control_is_rebuilt(self):
        """健康探测失败时重建一次 minitouch 服务，并切换到新实例。"""
        engine = self._make_engine()
        session = engine.register()
        self.control.healthy = False

        session.begin([(100, 200)])
        deadline = time.perf_counter() + 3.0
        while self.manager.create_calls == 0 and time.perf_counter() < deadline:
            time.sleep(0.01)
        session.stop()
        engine.unregister(session)

        self.assertGreaterEqual(self.manager.create_calls, 1, "未触发重建")
        self.assertGreaterEqual(self.control.released, 1, "旧实例未被释放")
        self.assertGreaterEqual(self.control.lifted, 1, "重建前未抬起触点")

    def test_fast_interval_caps_actual_device_work(self):
        """50ms 默认 hold=80 时选 4 周期/470ms，而不是旧的 10 周期/1250ms。"""
        old_resolver = ce._resolve_tap_interval_seconds
        ce._resolve_tap_interval_seconds = lambda: 0.05
        try:
            engine = self._make_engine()
            session = engine.register([(100, 200)])
            deadline = time.perf_counter() + 2.0
            while self.control.batch_count == 0 and time.perf_counter() < deadline:
                time.sleep(0.01)
            self.assertGreater(self.control.batch_count, 0)
            engine.unregister(session)
            self.assertTrue(session.done_event.wait(1.0))
            first = self.control.batches[0]
            waits = [int(line.split()[1]) for line in first.splitlines()
                     if line.startswith("w ")]
            self.assertEqual(sum(1 for line in first.splitlines()
                                 if line.startswith("d 0 ")), 4)
            self.assertEqual(sum(waits), 4 * 80 + 3 * 50)
            self.assertEqual(sum(waits), 470)
        finally:
            ce._resolve_tap_interval_seconds = old_resolver

    def test_shutdown_stops_thread(self):
        """shutdown 后线程退出，引擎不再存活。"""
        engine = self._make_engine()
        self.assertTrue(engine.alive)
        engine.shutdown(timeout=3.0)
        self.assertFalse(engine.alive, "shutdown 后线程仍在运行")


class TestSessionSemantics(unittest.TestCase):
    """会话状态机：一次性开始、永久撤销。"""

    def test_begin_and_stop(self):
        session = ClickerSession()
        self.assertFalse(session.running)
        session.begin([(1, 2)])
        self.assertTrue(session.running)
        self.assertFalse(session.stop_event.is_set())
        session.stop()
        self.assertFalse(session.running)
        self.assertTrue(session.revoked)
        self.assertTrue(session.stop_event.is_set())

    def test_revoked_session_cannot_be_reactivated(self):
        session = ClickerSession()
        session.begin([(1, 2)])
        session.revoke("lost-ownership")
        with self.assertRaises(RuntimeError):
            session.begin([(1, 2)])
        self.assertEqual(session.revoke_reason, "lost-ownership")

    def test_snapshot_is_a_copy(self):
        session = ClickerSession()
        session.begin([(1, 2)])
        snap = session.snapshot()
        snap.append((9, 9))
        self.assertEqual(session.snapshot(), [(1, 2)])

    def test_session_telemetry_counters_and_failure_throttle(self):
        session = ClickerSession()
        session.begin([(1, 2)])
        first_id = session.session_id
        self.assertGreater(first_id, 0)
        session.note_ok(now=10.0)
        self.assertEqual(session.batches_ok, 1)
        self.assertEqual(session.consecutive_failures, 0)
        self.assertTrue(session.note_failure("batch-false", now=20.0))
        self.assertFalse(session.note_failure("batch-false", now=21.0))
        self.assertEqual(session.batches_failed, 2)
        self.assertEqual(session.consecutive_failures, 2)
        self.assertTrue(session.note_failure("still-broken", now=51.0))
        self.assertEqual(session.last_error, "still-broken")
        session.note_ok(now=52.0)
        self.assertEqual(session.consecutive_failures, 0)

        fresh = ClickerSession()
        fresh.begin([(3, 4)])
        self.assertNotEqual(fresh.session_id, first_id)
        self.assertEqual(fresh.batches_ok, 0)
        self.assertEqual(fresh.batches_failed, 0)
        self.assertEqual(fresh.last_error, "")


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


class TestClickerFacadeTelemetry(unittest.TestCase):
    """门面日志与快照：记录实际坐标、重复 start 不刷屏、停止/快照可追踪。"""

    def _make_clicker(self):
        parent = logging.getLogger("verify.clicker.facade")
        parent.setLevel(logging.DEBUG)
        parent.propagate = False
        handler = _ListHandler()
        parent.addHandler(handler)
        self.addCleanup(parent.removeHandler, handler)

        class _Config:
            def get_config(self, key, default=None):
                if key == "控制模式":
                    return 0
                return default

        class _Control:
            ready = True

        class _Manager:
            def get_current_control(self):
                return _Control()

        device = types.SimpleNamespace(
            serial="emulator-5558", control_manager=_Manager())
        op = types.SimpleNamespace(
            config=_Config(), device=device,
            task_name="每周胜场",
            current_scene=types.SimpleNamespace(name="决斗场-战斗中"))
        clicker = Clicker(op, parent_logger=parent)
        clicker.device_serial = "emulator-5558"

        class _Engine:
            alive = True

            def __init__(self):
                self.session = None
                self.unregistered = []
                self.on_exits = []

            def register(self, coords=None, *, task_name="", scene_getter=None,
                         on_exit=None):
                if self.session is not None:
                    self.session.revoke("被新会话取代")
                self.session = ClickerSession()
                self.session.on_exit = on_exit
                if coords is not None:
                    self.session.begin(coords, task_name=task_name,
                                       scene_getter=scene_getter)
                return self.session

            def current_session(self):
                session = self.session
                if (session is None or session.revoked
                        or not session.running or session.stop_event.is_set()):
                    return None
                return session

            def owns_session(self, session):
                return self.session is session and self.current_session() is session

            def unregister(self, session, reason="unregistered"):
                session.revoke(reason)
                if self.session is session:
                    self.session = None
                if not session.worker_active:
                    session.done_event.set()
                self.unregistered.append(session)

        engine = _Engine()
        clicker._get_engine = lambda: engine
        return clicker, engine, handler

    def test_start_logs_coords_once_and_duplicate_starts_are_throttled(self):
        clicker, engine, handler = self._make_clicker()
        clicker.update_coordinates([(111, 222), (333, 444)])
        clicker.start()
        clicker.start()
        clicker.start()
        starts = [m for m in handler.messages if "已启动 MiniTouch 多点连点" in m]
        ignored = [m for m in handler.messages if "忽略重复启动请求" in m]
        self.assertEqual(len(starts), 1)
        self.assertIn("(111,222)", starts[0])
        self.assertIn("(333,444)", starts[0])
        self.assertIn("task=每周胜场", starts[0])
        self.assertEqual(len(ignored), 1, "重复 start 只允许记首次")

        snap = clicker.telemetry_snapshot(scene="决斗场-战斗中")
        self.assertTrue(snap["active"])
        self.assertTrue(snap["session_running"])
        self.assertTrue(snap["owner"])
        self.assertFalse(snap["session_revoked"])
        self.assertFalse(snap["in_flight"])
        self.assertIsNotNone(snap["last_progress_age_ms"])
        self.assertGreater(snap["generation"], 0)
        self.assertEqual(snap["task"], "每周胜场")
        self.assertEqual(snap["coords"], [[111, 222], [333, 444]])

        clicker.stop()
        first_stop = [m for m in handler.messages if "连点已停止" in m]
        clicker.stop()
        self.assertEqual(len(first_stop), 1)
        self.assertEqual(len([m for m in handler.messages if "连点已停止" in m]), 1,
                         "重复 stop 不应再刷日志")
        self.assertFalse(clicker.telemetry_snapshot()["active"])

    def test_engine_success_updates_batch_counters(self):
        control = _FakeControl()
        manager = _FakeControlManager(control)
        device = _FakeDevice(manager)
        engine = ClickEngine(device, "emulator-5558", logging.getLogger("test"))
        try:
            session = engine.register()
            session.begin([(100, 200)])
            deadline = time.perf_counter() + 2.0
            while (session.batches_ok == 0
                   and time.perf_counter() < deadline):
                time.sleep(0.01)
            self.assertGreater(control.batch_count, 0)
            self.assertGreater(session.batches_ok, 0,
                               "成功投递必须计入遥测，而不是只靠探针")
            self.assertEqual(session.batches_failed, 0)
            snapshot = engine._telemetry_snapshot(session, event="test")
            for key in ("session_id", "generation", "task", "scene", "serial",
                        "session_running", "session_revoked", "owner",
                        "engine_alive", "control_ready", "elapsed_ms",
                        "batches_ok", "batches_failed", "consecutive_failures",
                        "in_flight", "in_flight_ms",
                        "last_dispatch_duration_ms", "last_progress_age_ms",
                        "last_ok_age_ms", "watchdog_fault", "watchdog_reason",
                        "last_error", "coords"):
                self.assertIn(key, snapshot)
            self.assertTrue(snapshot["owner"])
            self.assertFalse(snapshot["in_flight"])
            self.assertGreater(snapshot["batches_ok"], 0)
            session.stop()
            engine.unregister(session)
        finally:
            engine.shutdown(timeout=3.0)
            shutdown_all_clickers()


class _BlockingControl(_FakeControl):
    """可阻塞在 send 中的假控制；记录进入次数（含阻塞中的在途调用）。"""

    def __init__(self):
        super().__init__()
        self.block_tap = True
        self.tap_entered = threading.Event()
        self.release_tap = threading.Event()
        self.invocations = 0

    def tap_command_batch(self, raw_points, command):
        with self._lock:
            self.invocations += 1
        self.tap_entered.set()
        if self.block_tap and not self.release_tap.wait(5.0):
            raise TimeoutError("test 未释放 fake tap gate")
        with self._lock:
            self.batches.append(command)
        return True


class TestClickerOwnershipAndWatchdog(unittest.TestCase):
    """不可复活所有权、真实 stop 等待与独立 watchdog。"""

    def _make_harness(self, control=None):
        parent = logging.getLogger(
            f"verify.clicker.ownership.{id(self)}.{time.monotonic_ns()}")
        parent.setLevel(logging.DEBUG)
        parent.propagate = False
        handler = _ListHandler()
        parent.addHandler(handler)
        self.addCleanup(parent.removeHandler, handler)

        class _Config:
            def get_config(self, key, default=None):
                if key == "控制模式":
                    return 0
                if key == "串口":
                    return "emulator-5558"
                return default

        if control is None:
            control = _BlockingControl()
            control.block_tap = False
        manager = _FakeControlManager(control)
        device = types.SimpleNamespace(
            serial="emulator-5558", control_manager=manager,
            regularize_coordinate=lambda x, y: (int(x), int(y)))
        op = types.SimpleNamespace(
            config=_Config(), device=device, task_name="每周胜场",
            current_scene=types.SimpleNamespace(name="决斗场-战斗中"))
        clicker = Clicker(op, parent_logger=parent)
        clicker.device_serial = "emulator-5558"
        engine = ClickEngine(device, "emulator-5558", parent)
        clicker._get_engine = lambda: engine
        return clicker, engine, control, manager, handler

    def test_facade_start_after_stop_creates_fresh_generation(self):
        clicker, engine, control, _manager, _handler = self._make_harness()
        try:
            clicker.update_coordinates([(111, 222)])
            clicker.start()
            first = clicker._session
            self.assertTrue(engine.owns_session(first))
            clicker.stop()
            self.assertTrue(clicker.wait_stopped(1.0))
            self.assertTrue(first.revoked)
            clicker.start()
            second = clicker._session
            self.assertIsNot(second, first, "重新 start 必须得到全新 session")
            self.assertNotEqual(second.session_id, first.session_id)
            self.assertFalse(second.revoked)
            self.assertTrue(engine.owns_session(second))
            with self.assertRaises(RuntimeError):
                first.begin([(1, 1)])
            self.assertTrue(clicker.stop(wait=True, timeout=1.0))
            self.assertTrue(second.revoked)
        finally:
            control.release_tap.set()
            clicker.stop(wait=True, timeout=1.0)
            engine.shutdown(timeout=2.0)

    def test_stop_during_in_flight_waits_and_blocks_new_send(self):
        control = _BlockingControl()
        clicker, engine, _control, _manager, handler = self._make_harness(control)
        try:
            clicker.update_coordinates([(111, 222)])
            clicker.start()
            self.assertTrue(control.tap_entered.wait(2.0))
            session = clicker._session
            self.assertTrue(session.in_flight)
            invocations = control.invocations

            t0 = time.perf_counter()
            self.assertTrue(clicker.stop())
            self.assertLess(time.perf_counter() - t0, 0.5,
                            "无参 stop 必须立即返回撤销回执，不等待阻塞 send")
            self.assertTrue(session.revoked)
            self.assertIsNone(engine.current_session())

            t0 = time.perf_counter()
            self.assertFalse(clicker.wait_stopped(0.08),
                             "在途 send 未退出时 wait_stopped 必须超时返回 False")
            self.assertGreaterEqual(time.perf_counter() - t0, 0.05)
            self.assertFalse(session.done_event.is_set())
            self.assertEqual(control.invocations, invocations,
                             "已进入的唯一在途 send 不能被误报成新 send")

            control.release_tap.set()
            self.assertTrue(session.done_event.wait(2.0))
            self.assertTrue(clicker.wait_stopped(1.0))
            time.sleep(0.12)
            self.assertEqual(control.invocations, invocations,
                             "stop 后旧 owner 不得再启动下一批 send")
            self.assertFalse(session.in_flight)
            self.assertGreaterEqual(session.batches_ok, 1)
        finally:
            control.release_tap.set()
            clicker.stop(wait=True, timeout=1.0)
            engine.shutdown(timeout=2.0)

    def test_stop_wait_keyword_waits_for_inflight_exit(self):
        control = _BlockingControl()
        clicker, engine, _control, _manager, _handler = self._make_harness(control)
        results = []
        try:
            clicker.update_coordinates([(111, 222)])
            clicker.start()
            self.assertTrue(control.tap_entered.wait(2.0))
            thread = threading.Thread(
                target=lambda: results.append(
                    clicker.stop(wait=True, timeout=2.0)), daemon=True)
            thread.start()
            deadline = time.perf_counter() + 1.0
            while not (clicker._last_session and clicker._last_session.revoked) \
                    and time.perf_counter() < deadline:
                time.sleep(0.01)
            self.assertTrue(thread.is_alive(), "wait=True 不得先于在途 send 返回")
            self.assertFalse(results)
            control.release_tap.set()
            thread.join(2.0)
            self.assertFalse(thread.is_alive())
            self.assertEqual(results, [True])
        finally:
            control.release_tap.set()
            clicker.stop(wait=True, timeout=1.0)
            engine.shutdown(timeout=2.0)

    def test_watchdog_detects_blocked_send_while_worker_stays_blocked(self):
        old_interval = ce.CLICKER_WATCHDOG_INTERVAL
        old_inflight = ce.CLICKER_IN_FLIGHT_TIMEOUT_SECONDS
        old_progress = ce.CLICKER_PROGRESS_TIMEOUT_SECONDS
        ce.CLICKER_WATCHDOG_INTERVAL = 0.01
        ce.CLICKER_IN_FLIGHT_TIMEOUT_SECONDS = 0.04
        ce.CLICKER_PROGRESS_TIMEOUT_SECONDS = 1.0
        control = _BlockingControl()
        clicker, engine, _control, manager, handler = self._make_harness(control)
        try:
            clicker.update_coordinates([(111, 222)])
            clicker.start()
            self.assertTrue(control.tap_entered.wait(2.0))
            session = clicker._session
            deadline = time.perf_counter() + 2.0
            while not session.watchdog_fault and time.perf_counter() < deadline:
                time.sleep(0.01)
            self.assertTrue(session.watchdog_fault, "独立 watchdog 未发现阻塞 send")
            self.assertEqual(session.watchdog_reason, "in_flight_timeout")
            self.assertTrue(session.revoked)
            self.assertTrue(session.in_flight)
            self.assertTrue(session.worker_active)
            self.assertTrue(engine._thread.is_alive())
            self.assertFalse(session.done_event.is_set())
            self.assertIsNone(engine.current_session())
            self.assertFalse(clicker.wait_stopped(0.05),
                             "仅撤销 owner 不等于不可中断的 send 已经结束")
            snap = clicker.telemetry_snapshot()
            self.assertFalse(snap["active"])
            self.assertFalse(snap["owner"])
            self.assertTrue(snap["session_revoked"])
            self.assertTrue(snap["watchdog_fault"])
            self.assertEqual(snap["watchdog_reason"], "in_flight_timeout")
            self.assertTrue(snap["in_flight"])
            self.assertGreater(snap["in_flight_ms"], 0)
            self.assertTrue(snap["engine_alive"], "worker 阻塞时 is_alive 仍为真")
            self.assertTrue(any("连点监督发现" in m for m in handler.messages))
            self.assertEqual(manager.create_calls, 0, "watchdog 不应在 worker 持锁时重建控制")

            control.release_tap.set()
            self.assertTrue(session.done_event.wait(2.0))
            self.assertTrue(clicker.wait_stopped(1.0))
            self.assertFalse(session.in_flight)
            self.assertEqual(manager.create_calls, 0)
        finally:
            control.release_tap.set()
            ce.CLICKER_WATCHDOG_INTERVAL = old_interval
            ce.CLICKER_IN_FLIGHT_TIMEOUT_SECONDS = old_inflight
            ce.CLICKER_PROGRESS_TIMEOUT_SECONDS = old_progress
            clicker.stop(wait=True, timeout=1.0)
            engine.shutdown(timeout=2.0)

    def test_watchdog_detects_no_progress(self):
        old_progress = ce.CLICKER_PROGRESS_TIMEOUT_SECONDS
        old_wd = ce.CLICKER_WATCHDOG_INTERVAL
        ce.CLICKER_PROGRESS_TIMEOUT_SECONDS = 0.02
        ce.CLICKER_WATCHDOG_INTERVAL = 10.0  # 本用例直接驱动 check，避免时序抖动
        clicker, engine, _control, manager, handler = self._make_harness()
        try:
            clicker.update_coordinates([(111, 222)])
            clicker.start()
            session = clicker._session
            deadline = time.perf_counter() + 2.0
            while session.batches_ok == 0 and time.perf_counter() < deadline:
                time.sleep(0.01)
            self.assertGreater(session.batches_ok, 0)
            detected = False
            for _ in range(10):
                session.last_progress_mono = time.monotonic() - 1.0
                if engine._watchdog_check_once():
                    detected = True
                    break
                time.sleep(0.002)
            self.assertTrue(detected)
            self.assertEqual(session.watchdog_reason, "no_progress_timeout")
            self.assertTrue(session.revoked)
            self.assertTrue(clicker.wait_stopped(1.0))
            self.assertTrue(any("连点监督发现" in m for m in handler.messages))
            self.assertEqual(manager.create_calls, 0)
        finally:
            ce.CLICKER_PROGRESS_TIMEOUT_SECONDS = old_progress
            ce.CLICKER_WATCHDOG_INTERVAL = old_wd
            clicker.stop(wait=True, timeout=1.0)
            engine.shutdown(timeout=2.0)

    def test_concurrent_start_stop_never_revives_an_old_owner(self):
        old_target = ce._BATCH_TARGET_SECONDS
        old_hold = ce._TAP_HOLD_MS
        old_resolver = ce._resolve_tap_interval_seconds
        ce._BATCH_TARGET_SECONDS = 0.02
        ce._TAP_HOLD_MS = 5
        ce._resolve_tap_interval_seconds = lambda: 0.01
        clicker, engine, control, _manager, _handler = self._make_harness()
        created = []
        original_register = engine.register

        def tracking_register(*args, **kwargs):
            session = original_register(*args, **kwargs)
            created.append(session)
            return session

        engine.register = tracking_register
        errors = []
        barrier = threading.Barrier(3)

        def starter():
            try:
                barrier.wait(2.0)
                for i in range(70):
                    clicker.update_coordinates([(100 + i % 5, 200)])
                    clicker.start()
                    time.sleep(0.001)
            except BaseException as e:
                errors.append(f"start: {type(e).__name__}: {e}")

        def stopper():
            try:
                barrier.wait(2.0)
                for _ in range(70):
                    clicker.stop()
                    time.sleep(0.0013)
            except BaseException as e:
                errors.append(f"stop: {type(e).__name__}: {e}")

        try:
            t1 = threading.Thread(target=starter, daemon=True)
            t2 = threading.Thread(target=stopper, daemon=True)
            t1.start()
            t2.start()
            barrier.wait(2.0)
            t1.join(5.0)
            t2.join(5.0)
            self.assertFalse(t1.is_alive() or t2.is_alive(), "并发 start/stop 死锁")
            self.assertFalse(errors, errors)
            clicker.stop()
            self.assertTrue(clicker.wait_stopped(2.0))
            self.assertIsNone(engine.current_session())
            self.assertGreater(len(created), 10, "并发用例未实际创建多代会话")
            deadline = time.perf_counter() + 2.0
            while (not all(s.done_event.is_set() for s in created)
                   and time.perf_counter() < deadline):
                time.sleep(0.01)
            self.assertTrue(all(s.revoked for s in created), "存在未撤销的旧会话")
            self.assertTrue(all(s.done_event.is_set() for s in created),
                            "所有旧会话的 worker 都应已确认退出")
            settled = control.invocations
            time.sleep(0.15)
            self.assertEqual(control.invocations, settled,
                             "并发停止后旧 owner 复活并继续派发")
        finally:
            control.release_tap.set()
            try:
                clicker.stop(wait=True, timeout=2.0)
            finally:
                try:
                    engine.shutdown(timeout=2.0)
                finally:
                    ce._BATCH_TARGET_SECONDS = old_target
                    ce._TAP_HOLD_MS = old_hold
                    ce._resolve_tap_interval_seconds = old_resolver


if __name__ == "__main__":
    import traceback

    buffer = io.StringIO()
    tee = _TeeStream(buffer)
    original_stdout, original_stderr = sys.stdout, sys.stderr
    sys.stdout = sys.stderr = tee
    exit_code = 1
    try:
        result = unittest.main(verbosity=2, exit=False)
        exit_code = 0 if result.result.wasSuccessful() else 1
    except BaseException:
        traceback.print_exc()
        exit_code = 2
    finally:
        sys.stdout, sys.stderr = original_stdout, original_stderr
        tee.flush()
        tee.close()

    summary = "RESULT: PASS" if exit_code == 0 else f"RESULT: FAIL(exit={exit_code})"
    # 同时落盘与尽力打印（打印失败不影响落盘结论）
    try:
        with open(_OUT_FILE, "a", encoding="utf-8") as f:
            f.write("\n" + summary + "\n")
    except Exception:
        pass
    try:
        print(summary)
    except Exception:
        pass
    sys.exit(exit_code)
