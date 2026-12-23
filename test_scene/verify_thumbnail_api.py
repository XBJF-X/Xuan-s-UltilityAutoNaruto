# -*- coding: utf-8 -*-
"""卡片墙后端能力回归：缩略图缓存 + 模拟器/游戏/一键启动（M3，全部离线）。

钉住四件事：

1. **缩略图不拖累识别**：无人看时 ``publish()`` 直接返回 None（零编码开销）；
   有人看时也按 ``min_interval`` 节流；帧被压到 ≤320 宽、JPEG 头正确。
2. **识别帧真的会喂进缓存**：``Device.screen_cap`` 里必须调用 ``frame_sink``，
   且调度器 ``_lazy_init`` 必须把 sink 挂到 ``frame_cache`` 上（源码级断言，防回退）。
3. **接口齐全**：thumbnail / emulator/start|stop / game/start / launch-chain(+status)
   都注册在 device 路由上。
4. **一键启动链的状态机**：正常路径 → ``phase=done, ok=True``；火影启动失败 →
   ``phase=error, ok=False`` 且带原因（后台线程不得吞异常）。
"""
import sys
import time
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

try:
    import numpy as np
    _HAS_NUMPY = True
except ImportError:  # pragma: no cover
    _HAS_NUMPY = False

try:
    import cv2  # noqa: F401
    _HAS_CV2 = True
except ImportError:  # pragma: no cover
    _HAS_CV2 = False


def _frame(width=1600, height=900):
    return np.zeros((height, width, 3), dtype=np.uint8)


@unittest.skipUnless(_HAS_NUMPY and _HAS_CV2, "缺少 numpy/cv2，跳过缩略图编码用例")
class FrameCacheTest(unittest.TestCase):

    def setUp(self):
        from backend.services.frame_cache import FrameCache

        self.cache = FrameCache(max_width=320, quality=60, max_age=5.0,
                                min_interval=10.0, demand_ttl=8.0)

    def test_publish_requires_demand(self):
        self.assertIsNone(self.cache.publish("Config_1", _frame()),
                          "没人看的时候必须直接跳过（否则识别循环白付编码成本）")

    def test_publish_encodes_small_jpeg(self):
        self.cache.request("Config_1")
        data = self.cache.publish("Config_1", _frame())
        self.assertIsNotNone(data)
        self.assertTrue(data.startswith(b"\xff\xd8"), "必须是 JPEG（FF D8 开头）")
        self.assertLess(len(data), 60 * 1024, "320 宽的 JPEG 应远小于 60KB")
        decoded = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertIsNotNone(decoded)
        self.assertLessEqual(decoded.shape[1], 320, "宽度应被压到 ≤320")
        self.assertAlmostEqual(decoded.shape[1] / decoded.shape[0], 16 / 9, places=1)

    def test_publish_throttled(self):
        self.cache.request("Config_1")
        first = self.cache.publish("Config_1", _frame())
        second = self.cache.publish("Config_1", _frame())
        self.assertIsNotNone(first)
        self.assertIsNone(second, "同一配置两次编码必须受 min_interval 节流")

    def test_encode_now_bypasses_throttle(self):
        self.cache.request("Config_1")
        self.assertIsNotNone(self.cache.publish("Config_1", _frame()))
        self.assertIsNotNone(self.cache.encode_now("Config_1", _frame()),
                             "接口兜底路径（encode_now）不受节流限制")

    def test_get_respects_max_age(self):
        self.cache.request("Config_1")
        self.cache.encode_now("Config_1", _frame())
        self.assertIsNotNone(self.cache.get("Config_1"))
        # time.time() 在同一微秒内可能返回相同值，先等一小段再判断过期
        time.sleep(0.02)
        self.assertIsNone(self.cache.get("Config_1", max_age=0.001),
                          "过期帧不该被当成实时画面")

    def test_clear_and_stats(self):
        self.cache.request("Config_1")
        self.cache.encode_now("Config_1", _frame())
        stats = self.cache.stats()
        self.assertGreaterEqual(stats["configs"], 1)
        self.assertGreater(stats["bytes"], 0)
        self.cache.clear("Config_1")
        self.assertIsNone(self.cache.get("Config_1"))
        self.assertEqual(self.cache.stats()["configs"], 0)


class WiringTest(unittest.TestCase):
    """源码级断言：识别帧 → 缓存的接线不能悄悄消失。"""

    def _read(self, rel: str) -> str:
        return (_PROJECT_ROOT / rel).read_text(encoding="utf-8")

    def test_device_screen_cap_calls_sink(self):
        src = self._read("backend/core/legacy/Device.py")
        self.assertIn("frame_sink", src)
        self.assertIn("sink(frame)", src,
                      "screen_cap 必须在截图成功后把帧交给 frame_sink")

    def test_scheduler_injects_sink(self):
        src = self._read("backend/services/scheduler_service.py")
        self.assertIn("frame_cache.publish", src,
                      "调度器必须把 frame_sink 挂到 frame_cache.publish 上")

    def test_thumbnail_route_registered(self):
        from backend.api import device as device_api

        paths = {getattr(r, "path", "") for r in device_api.router.routes}
        for path in ("/{config_id}/thumbnail",
                     "/{config_id}/emulator/start",
                     "/{config_id}/emulator/stop",
                     "/{config_id}/game/start",
                     "/{config_id}/launch-chain",
                     "/{config_id}/launch-chain/status"):
            with self.subTest(path=path):
                self.assertIn(path, paths, f"缺少路由 {path}")
        self.assertIn("image/jpeg", self._read("backend/api/device.py"),
                      "缩略图必须直接返回 JPEG（不要 base64 PNG）")


class EmulatorControllerTest(unittest.TestCase):
    """模拟器启停封装：只拼命令、不构造 Device（M3 真机卡死的修复）。"""

    def _ld_cfg(self, base: str, index: int = 2, serial: str = "127.0.0.1:5555"):
        class _Cfg:
            def get_config(self, key, default=None):
                table = {"模拟器类型": 1, "雷电安装路径": base,
                         "雷电实例索引": index, "串口": serial}
                return table.get(key, default)
        return _Cfg()

    def test_ld_command_shape(self):
        import tempfile

        from backend.services.emulator_control import EmulatorController

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "ldconsole.exe").write_bytes(b"")
            ctl = EmulatorController.from_config(self._ld_cfg(tmp))
            self.assertTrue(ctl.supported)
            start = ctl.build_command("start")
            stop = ctl.build_command("stop")
            self.assertEqual(Path(start[0]).name, "ldconsole.exe")
            self.assertEqual(start[1:], ["launch", "--index", "2"])
            self.assertEqual(stop[1:], ["quit", "--index", "2"])

    def test_mumu_command_shape(self):
        import tempfile

        from backend.services.emulator_control import (
            EmulatorController, EmulatorTarget,
        )
        from backend.core.emulator_env import KIND_MUMU

        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "MuMuManager.exe"
            exe.write_bytes(b"")
            ctl = EmulatorController(EmulatorTarget(KIND_MUMU, exe, 3, "127.0.0.1:7555", tmp))
            self.assertTrue(ctl.supported)
            # 首选 MuMuManager 6.x 的 control 语法；旧版顶层动作作为候补
            self.assertEqual(ctl.build_command("start")[1:],
                             ["control", "-v", "3", "launch"])
            self.assertEqual(ctl.build_command("stop")[1:],
                             ["control", "-v", "3", "shutdown"])
            self.assertEqual([c[1:] for c in ctl.build_commands("start")], [
                ["control", "-v", "3", "launch"], ["launch", "-v", "3"],
            ])
            self.assertEqual([c[1:] for c in ctl.build_commands("stop")], [
                ["control", "-v", "3", "shutdown"], ["shutdown", "-v", "3"],
            ])

    def test_mumu_controller_uses_shared_action_helper(self):
        import tempfile
        from unittest import mock

        from backend.core.emulator_env import KIND_MUMU
        from backend.services import emulator_control as ec
        from backend.services.emulator_control import (
            EmulatorController, EmulatorTarget,
        )

        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "MuMuManager.exe"
            exe.write_bytes(b"")
            ctl = EmulatorController(EmulatorTarget(KIND_MUMU, exe, 3, "x", tmp))
            with mock.patch.object(ec, "run_mumu_manager_action",
                                   return_value=(True, "")) as run:
                ok, message = ctl.stop()
            self.assertTrue(ok)
            self.assertIn("shutdown", message)
            args, kwargs = run.call_args
            self.assertEqual(args[:3], (exe, "shutdown", 3))
            self.assertNotIn("creationflags", kwargs,
                             "M-15：隐藏窗口 flags 由统一 xuan_process helper 注入，调用方不再自行传递")
            with mock.patch.object(
                    ec, "run_mumu_manager_action",
                    return_value=(False, "player index not found（errcode -200）")):
                ok, message = ctl.start()
            self.assertFalse(ok)
            self.assertIn("MuMuManager.exe launch 失败", message)
            self.assertIn("player index not found", message)

    def test_missing_console_reports_reason(self):
        import tempfile

        from backend.services.emulator_control import EmulatorController

        with tempfile.TemporaryDirectory() as tmp:
            ctl = EmulatorController.from_config(self._ld_cfg(tmp))
            self.assertFalse(ctl.supported)
            ok, message = ctl.start()
            self.assertFalse(ok)
            self.assertIn("未找到", message)
            self.assertEqual(ctl.build_command("start"), [])

    def test_unsupported_kind(self):
        from backend.services.emulator_control import (
            EmulatorController, EmulatorTarget,
        )

        ctl = EmulatorController(EmulatorTarget("other", None, 0, "x", ""))
        ok, message = ctl.stop()
        self.assertFalse(ok)
        self.assertIn("MuMu/雷电", message)

    def test_is_running_matches_serial(self):
        from backend.services.emulator_control import (
            EmulatorController, EmulatorTarget,
        )

        ctl = EmulatorController(EmulatorTarget("ld", Path("x"), 0, "127.0.0.1:5555", ""))
        orig = EmulatorController.adb_serials
        try:
            EmulatorController.adb_serials = staticmethod(lambda timeout=8: ["127.0.0.1:5555"])
            self.assertTrue(ctl.is_running())
            EmulatorController.adb_serials = staticmethod(lambda timeout=8: ["127.0.0.1:7555"])
            self.assertFalse(ctl.is_running(), "别的模拟器在跑不算这个实例就绪")
        finally:
            EmulatorController.adb_serials = orig

    def test_is_running_matches_tcp_alias_for_emulator_serial(self):
        from backend.services.emulator_control import (
            EmulatorController, EmulatorTarget,
        )

        ctl = EmulatorController(EmulatorTarget(
            "mumu", Path("x"), 2, "emulator-5558", ""))
        orig = EmulatorController.adb_serials
        try:
            EmulatorController.adb_serials = staticmethod(
                lambda timeout=8: ["127.0.0.1:5559"])
            self.assertTrue(ctl.is_running(),
                            "emulator-5558 与在线 127.0.0.1:5559 是同一设备别名")
            EmulatorController.adb_serials = staticmethod(
                lambda timeout=8: ["127.0.0.1:5557"])
            self.assertFalse(ctl.is_running(),
                             "其它实例的在线 TCP 别名不能算目标就绪")
        finally:
            EmulatorController.adb_serials = orig


class LaunchGameArgvTest(unittest.TestCase):
    """启动火影：API 层委托共享 helper（不再直接拼 monkey 命令）。

    启动方式细节（resolve-activity / am start / monkey 兜底）在
    ``verify_app_launcher.py`` 里用假 runner 逐条覆盖；这里只钉住 API 层
    串口/包名/超时透传与返回值。
    """

    def test_delegates_to_shared_launcher_with_serial(self):
        from backend.api import device as device_api
        from backend.runtime import app_launcher

        captured = {}

        class _Cfg:
            def get_config(self, key, default=None):
                return "127.0.0.1:5555" if key == "串口" else default

        class _Target:
            conflict = ""
            note = ""
            family_label = "其它"
            index = 0
            usable_serial = "127.0.0.1:5555"

        def fake_launch(serial, package, *, timeout=25.0):
            captured.update(serial=serial, package=package, timeout=timeout)
            return True, "已启动 com.tencent.KiHan（am start -n com.tencent.KiHan/.Main）"

        orig_target = device_api._resolved_target
        orig_has_game = device_api._serial_has_game
        orig_launch = app_launcher.launch_app
        device_api._resolved_target = lambda cfg: _Target()
        device_api._serial_has_game = lambda serial: True
        app_launcher.launch_app = fake_launch
        try:
            ok, message = device_api._launch_game(_Cfg())
        finally:
            device_api._resolved_target = orig_target
            device_api._serial_has_game = orig_has_game
            app_launcher.launch_app = orig_launch
        self.assertTrue(ok, message)
        self.assertEqual(captured.get("serial"), "127.0.0.1:5555")
        self.assertEqual(captured.get("package"), "com.tencent.KiHan")
        self.assertEqual(captured.get("timeout"), 25.0)
        self.assertIn("am start", message)

    def test_config_serial_normalizes_fullwidth_colon(self):
        from backend.api import device as device_api

        class _Cfg:
            def get_config(self, key, default=None):
                return "127.0.0.1：5555" if key == "串口" else default

        self.assertEqual(device_api._config_serial(_Cfg()), "127.0.0.1:5555")


class LaunchChainTest(unittest.TestCase):
    """一键启动链状态机（不真起模拟器，全部打桩）。"""

    def setUp(self):
        from backend.api import device as device_api
        from backend.services.emulator_control import EmulatorController

        self.api = device_api
        self.ctl_cls = EmulatorController
        self.api._LAUNCH_STATE.clear()
        self._orig = (EmulatorController.from_config, EmulatorController.adb_serials,
                      device_api._launch_game, device_api._resolved_target,
                      device_api.config_service.get_config)

    def tearDown(self):
        (self.ctl_cls.from_config, self.ctl_cls.adb_serials,
         self.api._launch_game, self.api._resolved_target,
         self.api.config_service.get_config) = self._orig
        self.api._LAUNCH_STATE.clear()

    def _stub(self, serials, emulator_ok=True, emulator_err="启动失败",
              game=(True, "ok"), running_first=False):
        """打桩：模拟器"启动后 adb 才出现"的真实时序（否则会白等 45s 超时）。"""
        calls = {"start": 0}
        state = {"started": False}

        class _FakeCtl:
            def describe(self):
                return "ld 实例 0"

            def is_running(self):
                return running_first or state["started"] or (
                    "127.0.0.1:5555" in serials)

            def start(self):
                calls["start"] += 1
                if emulator_ok:
                    state["started"] = True
                return (emulator_ok, "已启动" if emulator_ok else emulator_err)

        class _Cfg:
            def get_config(self, key, default=None):
                return "127.0.0.1:5555" if key == "串口" else default

        def _serials(timeout=8):
            if state["started"] or running_first:
                return ["127.0.0.1:5555"]
            return list(serials)

        class _Target:
            conflict = ""
            note = ""
            family_label = "ld"
            index = 0
            actual_serial = "127.0.0.1:5555"
            @property
            def adb_online(self):
                return (running_first or (state["started"] and emulator_ok)
                        or bool(serials))
            @property
            def online_serial(self):
                return "127.0.0.1:5555" if self.adb_online else ""
            @property
            def running(self):
                return running_first or state["started"] or (
                    "127.0.0.1:5555" in serials)

        self.ctl_cls.from_config = classmethod(lambda cls, cfg: _FakeCtl())
        self.ctl_cls.adb_serials = staticmethod(_serials)
        self.api._resolved_target = lambda cfg: _Target()
        self.api._launch_game = lambda cfg, serial="": game
        self.api.config_service.get_config = lambda cid: _Cfg()
        return calls

    def test_happy_path_skips_emulator_when_connected(self):
        calls = self._stub(["127.0.0.1:5555"])
        self.api._run_launch_chain("Config_1")
        state = self.api._launch_snapshot("Config_1")
        self.assertEqual(state["phase"], "done")
        self.assertTrue(state["ok"])
        self.assertIn("火影", state["message"])
        self.assertEqual(calls["start"], 0, "已连接时不该再启动模拟器")

    def test_starts_emulator_when_disconnected(self):
        calls = self._stub([])
        self.api._run_launch_chain("Config_1")
        state = self.api._launch_snapshot("Config_1")
        self.assertEqual(calls["start"], 1, "未连接时必须启动一次模拟器")
        self.assertEqual(state["phase"], "done")

    def test_game_failure_reports_error(self):
        self._stub(["127.0.0.1:5555"], game=(False, "启动火影失败: 包名不存在"))
        self.api._run_launch_chain("Config_1")
        state = self.api._launch_snapshot("Config_1")
        self.assertEqual(state["phase"], "error")
        self.assertFalse(state["ok"])
        self.assertIn("包名不存在", state["message"])

    def test_emulator_failure_reports_error(self):
        self._stub([], emulator_ok=False, emulator_err="未找到模拟器控制台程序")
        self.api._run_launch_chain("Config_1")
        state = self.api._launch_snapshot("Config_1")
        self.assertEqual(state["phase"], "error")
        self.assertIn("未找到模拟器控制台程序", state["message"])

    def test_serial_conflict_aborts_before_starting_emulator(self):
        calls = self._stub(["127.0.0.1:5555"])

        class _ConflictTarget:
            conflict = "实际监听端口 5561 同时被雷电实例 1 与 MuMu 实例 1 监听"
            note = ""
            family_label = "雷电"
            index = 1
            actual_serial = "emulator-5556"
            running = False
            usable_serial = ""
            adb_online = False
            online_serial = ""

        self.api._resolved_target = lambda cfg: _ConflictTarget()
        self.api._run_launch_chain("Config_1")
        state = self.api._launch_snapshot("Config_1")
        self.assertEqual(state["phase"], "error")
        self.assertIn("MuMu", state["message"])
        self.assertEqual(calls["start"], 0, "归属冲突时不能启动模拟器")

    def test_status_defaults(self):
        state = self.api._launch_snapshot("Config_unknown")
        self.assertEqual(state["phase"], "idle")
        self.assertIsNone(state["ok"])


class RuntimeStateAliasTest(unittest.TestCase):
    """统一就绪校验：只消费 SerialAuthority 快照，不再自行解析 adb 文本。"""

    @staticmethod
    def _cfg(**values):
        class _Cfg:
            def get_config(self, key, default=None):
                return values.get(key, default)
        return _Cfg()

    @staticmethod
    def _target(bindings, states):
        from backend.core.emulator_env import KIND_MUMU
        from backend.core.emulator_ports import (
            EmulatorBinding, resolve_target_from_facts,
        )
        cfg = RuntimeStateAliasTest._cfg(**{
            "模拟器类型": 2, "截图模式": 3,
            "MuMu实例索引": 2, "串口": "emulator-5558",
        })
        if bindings is True:
            bindings = [EmulatorBinding(KIND_MUMU, 2, "emulator-5558",
                                        pid=7428, port=5559,
                                        source="process")]
        return cfg, resolve_target_from_facts(cfg, bindings or [], states)

    def test_alias_online_runtime_state_detects_emulator_and_game(self):
        from types import SimpleNamespace
        from unittest import mock
        from backend.api import device as device_api

        cfg, target = self._target(True, {"127.0.0.1:5559": "device"})
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="4321\n", stderr="")

        with mock.patch.object(device_api.config_service, "get_config",
                               return_value=cfg), \
                mock.patch.object(device_api, "_resolved_target",
                                  return_value=target), \
                mock.patch.object(device_api.subprocess, "run",
                                  side_effect=fake_run):
            data = device_api.get_runtime_state("Config_mumu_alias")
        self.assertTrue(data["emulator"])
        self.assertTrue(data["game"])
        self.assertTrue(data["adb_online"])
        self.assertTrue(data["instance_running"])
        self.assertEqual(data["serial"], "127.0.0.1:5559")
        self.assertEqual(data["online_serial"], "127.0.0.1:5559")
        self.assertEqual(data["configured_serial"], "emulator-5558")
        self.assertEqual(len(calls), 1, "在线判定不能再次调用 adb devices")
        cmd = calls[0]
        self.assertIn("shell", cmd)
        self.assertIn("pidof", cmd)
        self.assertEqual(cmd[cmd.index("-s") + 1], "127.0.0.1:5559")
        self.assertNotIn("emulator-5558", cmd)

    def test_running_instance_without_adb_alias_is_not_ready(self):
        from unittest import mock
        from backend.api import device as device_api

        cfg, target = self._target(True, {})
        with mock.patch.object(device_api.config_service, "get_config",
                               return_value=cfg), \
                mock.patch.object(device_api, "_resolved_target",
                                  return_value=target), \
                mock.patch.object(device_api, "_try_connect_offline_target",
                                  return_value=None), \
                mock.patch.object(device_api.subprocess, "run") as run_mock:
            data = device_api.get_runtime_state("Config_mumu_offline")
        self.assertFalse(data["emulator"])
        self.assertFalse(data["game"])
        self.assertTrue(data["instance_running"])
        self.assertEqual(data["serial"], "emulator-5558")
        self.assertEqual(data["online_serial"], "")
        self.assertIn("尚未在 ADB 在线", data["detail"])
        run_mock.assert_not_called()

    def test_conflict_blocks_runtime_state_without_adb_call(self):
        from unittest import mock
        from backend.api import device as device_api
        from backend.core.emulator_env import KIND_MUMU
        from backend.core.emulator_ports import (
            EmulatorBinding, resolve_target_from_facts,
        )

        cfg = self._cfg(**{
            "模拟器类型": 2, "截图模式": 3,
            "MuMu实例索引": 2, "串口": "emulator-5560",
        })
        target = resolve_target_from_facts(cfg, [
            EmulatorBinding(KIND_MUMU, 2, "emulator-5558",
                            pid=7428, port=5559, source="process"),
            EmulatorBinding(KIND_MUMU, 2, "emulator-5560",
                            pid=7429, port=5561, source="process"),
        ], {"127.0.0.1:5559": "device"})
        self.assertTrue(target.conflict)
        with mock.patch.object(device_api.config_service, "get_config",
                               return_value=cfg), \
                mock.patch.object(device_api, "_resolved_target",
                                  return_value=target), \
                mock.patch.object(device_api.subprocess, "run") as run_mock:
            data = device_api.get_runtime_state("Config_mumu_conflict")
        self.assertFalse(data["emulator"])
        self.assertFalse(data["game"])
        self.assertTrue(data["conflict"])
        self.assertEqual(data["detail"], target.conflict)
        run_mock.assert_not_called()

    def test_launch_chain_alias_online_runs_game_on_online_serial(self):
        from unittest import mock
        from backend.api import device as device_api
        from backend.services.emulator_control import EmulatorController

        cfg, before = self._target(False, {})
        _cfg2, after = self._target(True, {"127.0.0.1:5559": "device"})
        self.assertFalse(before.running)
        self.assertTrue(after.adb_online)
        state = {"started": False}
        started_calls = []
        launched = []

        class _FakeController:
            def describe(self):
                return "MuMu 实例 2"

            def start(self):
                started_calls.append(1)
                state["started"] = True
                return True, "已启动"

        def resolve_after(c):
            return after if state["started"] else before

        def fake_game(c, serial=""):
            launched.append(serial)
            return True, "已启动 com.tencent.KiHan"

        device_api._LAUNCH_STATE.clear()
        try:
            with mock.patch.object(device_api.config_service, "get_config",
                                   return_value=cfg), \
                    mock.patch.object(device_api, "_resolved_target",
                                      side_effect=resolve_after), \
                    mock.patch.object(device_api, "_launch_game",
                                      side_effect=fake_game), \
                    mock.patch.object(EmulatorController, "from_config",
                                      new=staticmethod(lambda c: _FakeController())), \
                    mock.patch.object(device_api, "LAUNCH_WAIT_DEVICE_SECONDS",
                                      0.05):
                device_api._run_launch_chain("Config_mumu_alias")
            result = device_api._launch_snapshot("Config_mumu_alias")
            self.assertEqual(result["phase"], "done")
            self.assertTrue(result["ok"])
            self.assertEqual(started_calls, [1])
            self.assertEqual(launched, ["127.0.0.1:5559"],
                             "启动火影必须用权威快照的在线 TCP 别名")
        finally:
            device_api._LAUNCH_STATE.clear()


class ThrottleTimingTest(unittest.TestCase):
    def test_interval_respected_in_time(self):
        from backend.services.frame_cache import FrameCache

        cache = FrameCache(min_interval=0.3, demand_ttl=5.0)
        cache.request("C")
        self.assertIsNotNone(cache.publish("C", _frame(width=320, height=180)))
        self.assertIsNone(cache.publish("C", _frame(width=320, height=180)))
        time.sleep(0.35)
        self.assertIsNotNone(cache.publish("C", _frame(width=320, height=180)),
                             "过了节流间隔应能再次编码")


class SingleFlightTest(unittest.TestCase):
    """缩略图接口的 single-flight：慢截图时并发请求必须被挡掉。"""

    def test_single_flight(self):
        from backend.api.device import _SingleFlight

        guard = _SingleFlight()
        self.assertTrue(guard.acquire("C1"))
        self.assertFalse(guard.acquire("C1"), "同一配置不允许两个取画面在飞")
        self.assertTrue(guard.acquire("C2"), "不同配置互不影响")
        guard.release("C1")
        self.assertTrue(guard.acquire("C1"))
        self.assertEqual(guard.busy(), {"C1", "C2"})

    def test_route_uses_single_flight(self):
        src = (_PROJECT_ROOT / "backend/api/device.py").read_text(encoding="utf-8")
        self.assertIn("_thumb_flight.acquire", src)
        self.assertIn("正在取画面", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
