# -*- coding: utf-8 -*-
"""回归：输入通道健康总线 + watchdog CONTROL_LOST + minitouch 重连退避。

用户第十二轮反馈：minitouch 出问题时任务仍在"空转"（`MiniTouch.click()` 未就绪时
直接 return，屏幕上什么都不发生，也没有任何人知道）。这套机制把"输入通道失效"
纳入超时监视器：健康总线（写）→ watchdog（判）→ RecoveryController（停任务/等自愈/停调度器）。

本脚本用假 device/operationer/logger 驱动，不碰真设备、不起线程。
"""

from __future__ import annotations
from _factories import bare_new

import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.control_health import ControlHealthBus, control_health  # noqa: E402
from backend.core.legacy.Device import Device  # noqa: E402
from backend.services.watchdog_service import (  # noqa: E402
    FreezeLevel, TimeoutWatchdog, _level_name,
)


class _Logger:
    """收集日志的最小 logger（watchdog/恢复流程只用到这几个方法）。"""

    def __init__(self):
        self.records = []

    def _add(self, level, msg, *args):
        try:
            text = msg % args if args else msg
        except Exception:
            text = str(msg)
        self.records.append((level, text))

    def debug(self, msg, *a, **k):
        self._add("DEBUG", msg, *a)

    def info(self, msg, *a, **k):
        self._add("INFO", msg, *a)

    def warning(self, msg, *a, **k):
        self._add("WARNING", msg, *a)

    def error(self, msg, *a, **k):
        self._add("ERROR", msg, *a)

    def exception(self, msg, *a, **k):
        self._add("ERROR", msg, *a)

    def getChild(self, name):        # noqa: N802 - 模仿 logging.Logger
        return self

    def texts(self, level=None):
        return [t for lv, t in self.records if level is None or lv == level]


class _Config:
    """看门狗已不读配置；保留最小替身只为构造签名兼容。"""

    def get_config(self, key, default=None):
        return default


class _Task:
    task_name = "任务集会所"

    def attach_watchdog(self, wd):
        pass

    def detach_watchdog(self):
        pass


class BusTest(unittest.TestCase):
    """总线本身：状态/计时/计数。"""

    def setUp(self):
        self.bus = ControlHealthBus()

    def test_fail_marks_unhealthy_and_counts(self):
        self.bus.report_fail("连接已断开", "click")
        snap = self.bus.snapshot()
        self.assertFalse(snap.ok)
        self.assertIn("连接已断开", snap.reason)
        self.assertEqual(snap.streak, 1)
        self.assertGreaterEqual(snap.failed_for(), 0.0)

    def test_ok_clears(self):
        self.bus.report_fail("x")
        self.bus.report_ok("click")
        snap = self.bus.snapshot()
        self.assertTrue(snap.ok)
        self.assertEqual(snap.streak, 0)
        self.assertEqual(snap.failed_for(), 0.0)

    def test_since_kept_across_repeated_failures(self):
        self.bus.report_fail("first")
        since = self.bus.snapshot().since
        time.sleep(0.02)
        self.bus.report_fail("second")
        snap = self.bus.snapshot()
        self.assertEqual(snap.since, since, "连续失败不应刷新计时起点")
        self.assertEqual(snap.streak, 2)

    def test_reset_restores_healthy(self):
        self.bus.report_fail("x")
        self.bus.reset()
        self.assertTrue(self.bus.snapshot().ok)

    def test_serial_buckets_are_isolated(self):
        """多配置并行：A 的 minitouch 挂了不能把 B 也判成失效。"""
        self.bus.report_fail("A 断了", "click", serial="emulator-5554")
        self.assertFalse(self.bus.snapshot("emulator-5554").ok)
        self.assertTrue(self.bus.snapshot("emulator-5560").ok,
                        "别的串口不该受影响")
        self.bus.report_ok("click", serial="emulator-5554")
        self.assertTrue(self.bus.snapshot("emulator-5554").ok)

    def test_reset_with_serial_only_clears_that_one(self):
        self.bus.report_fail("A", serial="s1")
        self.bus.report_fail("B", serial="s2")
        self.bus.reset("s1")
        self.assertTrue(self.bus.snapshot("s1").ok)
        self.assertFalse(self.bus.snapshot("s2").ok)

    def test_global_ok_does_not_clear_serial_failure(self):
        """无串口上报不能把某个串口的失败洗白（生产恢复读串口桶）。"""
        self.bus.report_fail("A 断了", "click", serial="s1")
        self.bus.report_ok("click")                 # 空串桶
        self.assertFalse(self.bus.snapshot("s1").ok)
        self.assertFalse(self.bus.snapshot().ok, "聚合读取也必须看到 s1 的失败")
        self.assertTrue(self.bus.snapshot("s2").ok)

    def test_snapshot_all_and_aggregate(self):
        self.bus.report_fail("A", serial="s1")
        self.bus.report_fail("B", serial="s2")
        all_snaps = self.bus.snapshot_all()
        self.assertEqual(set(all_snaps), {"s1", "s2"})
        agg = self.bus.aggregate()
        self.assertFalse(agg.ok)
        self.assertIn("s1", agg.reason)
        self.assertIn("s2", agg.reason)
        self.assertEqual(agg.rebuilds, 0)


class WatchdogControlTest(unittest.TestCase):
    """watchdog 是否在正确条件下产生 CONTROL_LOST。"""

    def test_watchdog_does_not_read_config(self):
        """2026-12-11 用户原则：看门狗判定参数是代码常量，不得再从 Config 读取。"""
        import inspect

        src = inspect.getsource(TimeoutWatchdog)
        self.assertNotIn("get_config", src)
        self.assertNotIn("超时检测-", src)

    def _watchdog(self, events, grace=None):
        from backend.services import watchdog_service as wd_mod

        logger = _Logger()
        saved = wd_mod.WATCHDOG_CONTROL_LOST_GRACE_SECONDS
        if grace is not None:
            wd_mod.WATCHDOG_CONTROL_LOST_GRACE_SECONDS = grace
            self.addCleanup(
                setattr, wd_mod, "WATCHDOG_CONTROL_LOST_GRACE_SECONDS", saved)
        wd = TimeoutWatchdog(_Config(), device=None, operationer=None,
                             logger=logger, on_freeze=events.append)
        return wd, logger

    def setUp(self):
        control_health.reset()
        self.addCleanup(control_health.reset)

    def test_emits_control_lost_after_grace(self):
        events = []
        wd, logger = self._watchdog(events, grace=0)
        wd.attach_task(_Task())
        control_health.report_fail("控制实例未就绪", "click")
        wd._check_once()
        self.assertEqual(len(events), 1, logger.texts())
        self.assertEqual(events[0].level, FreezeLevel.CONTROL_LOST)
        self.assertIn("输入通道失效", events[0].detail)

    def test_no_event_without_task(self):
        events = []
        wd, _ = self._watchdog(events, grace=0)
        control_health.report_fail("x")
        wd._check_once()                       # 没 attach_task → 空闲，不打扰
        self.assertEqual(events, [])

    def test_no_event_when_suspended(self):
        events = []
        wd, _ = self._watchdog(events, grace=0)
        wd.attach_task(_Task())
        wd.suspend("game-restart")
        control_health.report_fail("x")
        wd._check_once()
        self.assertEqual(events, [], "计划内重启（冻结）期间不该判输入通道事故")

    def test_no_event_before_grace(self):
        events = []
        wd, _ = self._watchdog(events, grace=60)
        wd.attach_task(_Task())
        control_health.report_fail("x")
        wd._check_once()
        self.assertEqual(events, [], "宽限期内不该立刻告警")

    def test_level_name_registered(self):
        self.assertEqual(_level_name(FreezeLevel.CONTROL_LOST), "CONTROL_LOST")


class _FakeService:
    """RecoveryController 的最小宿主。"""

    class _FailureStore:
        def __init__(self):
            self.records = []

        def record_system(self, *args):
            self.records.append(args)

    def __init__(self, logger):
        self.logger = logger
        self.running = True
        self.stopped = []
        self.recovery_in_progress = False
        self.config = _Config()
        self.watchdog = None
        self.device = None
        self.operationer = None
        self.failure_store = self._FailureStore()
        self.notified = []

    def begin_recovery(self):
        if self.recovery_in_progress:
            return False
        self.recovery_in_progress = True
        return True

    def end_recovery(self):
        self.recovery_in_progress = False

    def _notify_user(self, title, reason):
        self.notified.append((title, reason))

    def _push_snapshot(self):
        pass

    def request_stop(self, reason=""):
        """与真实 service 同名同语义：非阻塞地请求停止调度器。"""
        self.stopped.append(reason)
        self.running = False

    def stop(self, reason=""):
        self.stopped.append(reason)
        self.running = False


class RecoveryControlTest(unittest.TestCase):
    """恢复分支：条件等自愈 → 恢复 / 总预算耗尽 → 停调度器。"""

    def setUp(self):
        control_health.reset()
        self.addCleanup(control_health.reset)

    def _event(self):
        from backend.services.watchdog_service import FreezeEvent
        return FreezeEvent(level=FreezeLevel.CONTROL_LOST, task_name="任务集会所",
                           scene_name="主场景", static_seconds=0.0,
                           detail="输入通道失效 6s：连接已断开")

    def test_recovers_when_bus_flips_ok(self):
        from backend.services.scheduler import recovery as recovery_mod

        logger = _Logger()
        service = _FakeService(logger)
        service.device = SimpleNamespace(serial="emulator-5554", control_manager=None)
        controller = recovery_mod.RecoveryController(service)
        # 缩短总体恢复预算，避免测试真的等 10 分钟
        old_budget = recovery_mod.RECOVERY_TOTAL_BUDGET
        recovery_mod.RECOVERY_TOTAL_BUDGET = 3.0
        try:
            # 先置失败，确保确实等到定时器把串口桶翻成健康，避免测试提前返回
            control_health.report_fail(
                "重建中", "minitouch", serial="emulator-5554")
            threading.Timer(
                0.2,
                lambda: control_health.report_ok(
                    "click", serial="emulator-5554"),
            ).start()
            self.assertTrue(controller._recover_control(self._event()))
        finally:
            recovery_mod.RECOVERY_TOTAL_BUDGET = old_budget
        self.assertEqual(service.stopped, [], "自愈成功时不该停调度器")
        self.assertTrue(any("输入通道已恢复" in t for t in logger.texts()))

    def test_stops_scheduler_when_unrecoverable(self):
        from backend.services.scheduler import recovery as recovery_mod

        logger = _Logger()
        service = _FakeService(logger)
        service.device = SimpleNamespace(serial="emulator-5554", control_manager=None)
        controller = recovery_mod.RecoveryController(service)
        old_budget = recovery_mod.RECOVERY_TOTAL_BUDGET
        recovery_mod.RECOVERY_TOTAL_BUDGET = 0.2
        try:
            control_health.report_fail(
                "重建失败", "minitouch", serial="emulator-5554")
            self.assertFalse(controller._recover_control(self._event()))
            deadline = time.time() + 3
            while not service.stopped and time.time() < deadline:
                time.sleep(0.05)
        finally:
            recovery_mod.RECOVERY_TOTAL_BUDGET = old_budget
        self.assertEqual(len(service.stopped), 1, "超时后应停一次调度器")
        self.assertIn("输入通道不可用", service.stopped[0])
        self.assertTrue(any("输入通道不可用" in t for t in logger.texts("ERROR")), logger.texts())

    def test_control_lost_does_not_touch_picture_chain(self):
        """CONTROL_LOST 绝不能掉进 L1/L2（点 X / 重启游戏）——点都点不了。"""
        import inspect

        from backend.services.scheduler.recovery import RecoveryController

        src = inspect.getsource(RecoveryController._recover)
        head = src.split("if level == FreezeLevel.UNRECOGNIZED")[0]
        self.assertIn("CONTROL_LOST", head)
        self.assertIn("_recover_control", head)

    def test_control_recovery_has_no_fixed_self_heal_timeout(self):
        import inspect

        from backend.services.scheduler import recovery as recovery_mod
        from backend.services.scheduler import recovery_state as state_mod

        src = (inspect.getsource(recovery_mod)
               + inspect.getsource(state_mod))
        self.assertNotIn("CONTROL_RECOVER_TIMEOUT", src)
        self.assertIn("wait_control_ready", src)


class MiniTouchBackoffTest(unittest.TestCase):
    """重建退避 + 存活校验 + 上报。"""

    def setUp(self):
        control_health.reset()
        self.addCleanup(control_health.reset)

    def _minitouch(self):
        from backend.core.legacy.Control.MiniTouch import MiniTouch

        mt = MiniTouch.__new__(MiniTouch)          # 绕过 __init__（会连真设备）
        mt.logger = _Logger()
        mt._released = False
        mt._mt_core = None
        mt._core_lock = threading.RLock()
        mt._shutdown_requested = threading.Event()
        mt._reconnect_streak = 0
        mt._last_reconnect_at = 0.0
        mt.serial = "emulator-5560"
        return mt

    def test_cooldown_blocks_second_rebuild(self):
        mt = self._minitouch()
        calls = []

        def boom():
            calls.append(1)
            raise RuntimeError("still dead")

        import backend.core.legacy.Control.MiniTouch as mt_mod

        mt._build_core = boom
        mt._stop_core = lambda core, context="": None
        mt._lift_contacts_on = lambda core: True
        self.assertFalse(mt._reconnect())          # 第 1 次：内部多次握手重试后失败
        self.assertEqual(len(calls), mt_mod._REBUILD_ATTEMPTS)
        self.assertFalse(mt._reconnect())          # 冷却期内：直接跳过
        self.assertEqual(len(calls), mt_mod._REBUILD_ATTEMPTS,
                         "冷却期内不得再次 kill/重建设备端进程")

    def test_rebuild_requires_liveness(self):
        mt = self._minitouch()

        class _DeadCore:
            def send(self, _cmd):
                raise OSError(10053, "你的主机中的软件中止了一个已建立的连接")

        mt._build_core = lambda: setattr(mt, "_mt_core", _DeadCore())
        mt._stop_core = lambda core, context="": None
        mt._lift_contacts_on = lambda core: True
        self.assertFalse(mt._reconnect(), "新连接立即断开时不能报成功")
        self.assertFalse(any("重建成功" in t for t in mt.logger.texts()))

    def test_reconnect_does_not_kill_device_process(self):
        """重建只能关本地 socket：额外 pkill 会晚几秒落地，把新进程一起打死。

        现场（2026-12-07 20:09）：每次重建后第一下能点、4~8 秒后再点就 10053，
        无限循环。根因就是 `_reconnect` 里那次多余的 `core.stop()`。
        """
        mt = self._minitouch()
        stopped = []

        class _Core:
            client = None

            def send(self, _cmd):
                return b""

        mt._mt_core = _Core()
        mt._stop_core = lambda core, context="": stopped.append(context)
        mt._lift_contacts_on = lambda core: True
        mt._build_core = lambda: setattr(mt, "_mt_core", _Core())
        mt._verify_core_alive = lambda: True
        mt._check_single_minitouch = lambda: 1
        old_settle = __import__(
            "backend.core.legacy.Control.MiniTouch", fromlist=["_REBUILD_SETTLE_CHECK"]
        )._REBUILD_SETTLE_CHECK
        try:
            import backend.core.legacy.Control.MiniTouch as mt_mod
            mt_mod._REBUILD_SETTLE_CHECK = 0.01
            self.assertTrue(mt._reconnect())
        finally:
            mt_mod._REBUILD_SETTLE_CHECK = old_settle
        self.assertEqual(stopped, [], "重建路径不允许再 kill 设备端进程")
        self.assertTrue(control_health.snapshot("emulator-5560").rebuilds >= 1)

    def test_detach_keeps_device_process(self):
        """detach()（连点器定期刷新用）同样只关 socket，不杀设备端进程。"""
        mt = self._minitouch()
        stopped = []

        class _Core:
            client = None

        mt._mt_core = _Core()
        mt._stop_core = lambda core, context="": stopped.append(context)
        mt._lift_contacts_on = lambda core: True
        mt.detach()
        self.assertEqual(stopped, [], "detach 不能 kill 设备端 minitouch")
        self.assertFalse(mt.ready)
        self.assertTrue(any("已解绑" in t for t in mt.logger.texts()))

    def test_escalates_once_and_gives_up(self):
        mt = self._minitouch()
        mt._build_core = lambda: (_ for _ in ()).throw(RuntimeError("dead"))
        mt._stop_core = lambda core, context="": None
        mt._lift_contacts_on = lambda core: True
        # 关掉冷却影响：每次重建前把时间戳推远
        for _ in range(4):
            mt._last_reconnect_at = 0.0
            mt._reconnect()
        errors = [t for t in mt.logger.texts("ERROR") if "连续" in t]
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("输入通道失效", errors[0])

    def test_success_resets_streak(self):
        mt = self._minitouch()
        mt._reconnect_streak = 3
        mt._last_reconnect_at = time.monotonic()
        mt._mark_ok("click")
        self.assertEqual(mt._reconnect_streak, 0)
        self.assertTrue(control_health.snapshot().ok)

    def test_bare_stub_diagnose_does_not_touch_adb(self):
        mt = self._minitouch()
        from unittest import mock
        import backend.core.legacy.Control.MiniTouch as mt_mod

        class _Adb:
            def forward_list(self):
                raise AssertionError("替身诊断不应访问真实 adb forward")

            def device(self, serial):
                raise AssertionError("替身诊断不应访问真实 adb device")

        with mock.patch.object(mt_mod, "adb", _Adb()):
            mt._diagnose_minitouch_failure("单测替身")
        self.assertTrue(any("跳过 ADB 现场采集" in t for t in mt.logger.texts()),
                        mt.logger.texts())


class StormSuppressionTest(unittest.TestCase):
    """现场事故（19:40）：控制实例失效后重试循环 45 次/秒刷 1.2 万行 WARNING。

    这里锁住两条护栏：①告警边沿触发（一次故障只一条）；②失败时主动降速。
    """

    def _manager(self):
        from backend.core.legacy.Control.ControlManager import ControlManager

        mgr = ControlManager.__new__(ControlManager)     # 跳过 __init__（会连真设备）
        mgr.logger = _Logger()
        mgr._control_lock = threading.RLock()
        mgr._not_ready_lock = threading.Lock()
        mgr._not_ready_warned = False
        mgr.current_control = None
        return mgr

    def test_not_ready_warns_once_until_recovered(self):
        mgr = self._manager()
        for _ in range(50):
            self.assertFalse(mgr.click(10, 10))
        warns = [t for t in mgr.logger.texts("WARNING") if "控制实例未就绪" in t]
        self.assertEqual(len(warns), 1, f"50 次失败只该报警一次：{len(warns)}")

        class _Ok:
            ready = True

            def click(self, x, y):
                return None

        mgr.current_control = _Ok()
        self.assertTrue(mgr.click(10, 10))
        self.assertTrue(any("恢复可用" in t for t in mgr.logger.texts("INFO")))
        mgr.current_control = None
        mgr.click(10, 10)
        warns = [t for t in mgr.logger.texts("WARNING") if "控制实例未就绪" in t]
        self.assertEqual(len(warns), 2, "恢复后再次失效要再报一次")

    def test_click_throttles_when_control_fails(self):
        from backend.core.legacy import Device as device_mod

        dev = device_mod.Device.__new__(device_mod.Device)
        dev.logger = _Logger()
        dev.resolution = (1600, 900)
        dev._size_warned = False

        class _Dead:
            ready = False

            def click(self, x, y):
                return False

        class _Mgr:
            ready = False
            current_control = None

            def get_current_control(self):
                return None

            def click(self, x, y):
                return False

        dev.control_manager = _Mgr()
        old = device_mod._CONTROL_UNAVAILABLE_SLEEP
        device_mod._CONTROL_UNAVAILABLE_SLEEP = 0.05
        try:
            started = time.monotonic()
            for _ in range(5):
                self.assertFalse(dev.click(800, 450))
            elapsed = time.monotonic() - started
        finally:
            device_mod._CONTROL_UNAVAILABLE_SLEEP = old
        self.assertGreaterEqual(elapsed, 0.2,
                                "失败必须降速，否则上层搜索循环会空转刷屏")
        size_warns = [t for t in dev.logger.texts("WARNING") if "使用默认分辨率" in t]
        self.assertEqual(len(size_warns), 1,
                         f"坐标换算的告警也要边沿触发，实际 {len(size_warns)} 条")


class SerialRecoveryRegressionTest(unittest.TestCase):
    """恢复流程必须读设备串口桶，不能读空串桶/聚合桶误判。"""

    def setUp(self):
        control_health.reset()
        self.addCleanup(control_health.reset)

    def _event(self):
        from backend.services.watchdog_service import FreezeEvent
        return FreezeEvent(level=FreezeLevel.CONTROL_LOST, task_name="任务集会所",
                           scene_name="主场景", static_seconds=0.0,
                           detail="输入通道失效 6s：连接已断开")

    def _service(self):
        logger = _Logger()
        service = _FakeService(logger)
        device = bare_new(Device)
        device.serial = "emulator-5554"

        class _Control:
            serial = "emulator-5554"
            ready = True

        class _Manager:
            ready = True

            def get_current_control(self):
                return _Control()

        device.control_manager = _Manager()
        service.device = device
        return service

    def test_global_ok_does_not_recover_serial_failure(self):
        """旧 bug：恢复读空桶 → 全局 healthy 立即返回；现在必须等待串口桶。"""
        from backend.services.scheduler import recovery as recovery_mod

        service = self._service()
        controller = recovery_mod.RecoveryController(service)
        controller._probe_environment = lambda: recovery_mod.EnvironmentSnapshot(
            screen_ok=True, control_ok=False, foreground="", foreground_query_failed=False,
            detail="fake")
        control_health.report_fail("A 断了", "click", serial="emulator-5554")
        threading.Timer(0.1, lambda: control_health.report_ok("click")).start()
        old_budget = recovery_mod.RECOVERY_TOTAL_BUDGET
        recovery_mod.RECOVERY_TOTAL_BUDGET = 0.5
        try:
            self.assertFalse(controller._recover_control(self._event()))
        finally:
            recovery_mod.RECOVERY_TOTAL_BUDGET = old_budget
        self.assertFalse(control_health.snapshot("emulator-5554").ok)

    def test_recovers_when_serial_bucket_flips_ok(self):
        from backend.services.scheduler import recovery as recovery_mod

        service = self._service()
        controller = recovery_mod.RecoveryController(service)
        control_health.report_fail("A 断了", "click", serial="emulator-5554")
        threading.Timer(
            0.15,
            lambda: control_health.report_ok("rebuild-handshake", serial="emulator-5554"),
        ).start()
        old_budget = recovery_mod.RECOVERY_TOTAL_BUDGET
        recovery_mod.RECOVERY_TOTAL_BUDGET = 2.0
        try:
            self.assertTrue(controller._recover_control(self._event()))
        finally:
            recovery_mod.RECOVERY_TOTAL_BUDGET = old_budget


if __name__ == "__main__":
    unittest.main(verbosity=2)
