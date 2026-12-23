# -*- coding: utf-8 -*-
"""回归：一键启动期间按钮改为“停止一键启动”，按阶段反向停调度器/模拟器。

覆盖：
* 后端停止接口取消活动 launch-chain（含真实 adb 等待循环取消）；
* 停止严格先 scheduler 收尾、再关闭模拟器；失败时不关模拟器；
* phase=done（前端调度器启动中）仍可停止并回写 cancelled；
* 卡片右键菜单“一键启动”→ 进行中“停止一键启动”→ 完整结束/停止后恢复；
* 调度器启动中保持停止按钮，直到 running 或停止回执才恢复。
"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from PySide6.QtCore import QObject, Signal
    _HAS_QT = True
except Exception:  # pragma: no cover
    QObject = object
    Signal = None
    _HAS_QT = False


def _target(ctl=None):
    class _Target:
        conflict = ""
        family = "ld"
        family_label = "雷电"
        index = 3
        actual_serial = "127.0.0.2:5561"
        online_serial = ""
        usable_serial = "127.0.0.2:5561"
        note = ""

        @property
        def running(self):
            return bool(ctl is not None and getattr(ctl, "started", False))

        @property
        def adb_online(self):
            return False

    return _Target()


class _FakeCtl:
    def __init__(self, events, stop_ok=True):
        self.events = events
        self.stop_ok = stop_ok
        self.started = False
        self.stop_calls = 0

    def start(self):
        self.events.append("emulator_start")
        self.started = True
        return True, "已启动模拟器"

    def stop(self):
        self.events.append("emulator_stop")
        self.stop_calls += 1
        return self.stop_ok, "已关闭模拟器" if self.stop_ok else "关闭失败"

    def describe(self):
        return "雷电实例 3"


class _FakeMgr:
    def __init__(self, events, stop_ok=True, stop_error="调度器停止超时"):
        self.events = events
        self.stop_ok = stop_ok
        self.stop_error = stop_error
        self.calls = []

    @contextmanager
    def config_lock(self, config_id):
        self.events.append(f"lock_enter:{config_id}")
        try:
            yield
        finally:
            self.events.append(f"lock_exit:{config_id}")

    def stop_instance_and_finalize(self, config_id, reason="", timeout=0.0):
        self.events.append("scheduler_stop")
        self.calls.append((config_id, reason, timeout))
        return self.stop_ok, "" if self.stop_ok else self.stop_error


class LaunchChainStopBackendTest(unittest.TestCase):
    def setUp(self):
        from backend.api import device as device_api

        self.api = device_api
        self.cfg = SimpleNamespace()
        self._clear()
        self.addCleanup(self._clear)
        patches = [
            mock.patch.object(self.api.config_service, "get_config",
                              return_value=self.cfg),
            mock.patch.object(self.api, "_invalidate_authority"),
            mock.patch.object(self.api, "_global_action_pending",
                              return_value=False),
            mock.patch.object(self.api, "_launch_block_reason", return_value=""),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def _clear(self):
        if not hasattr(self, "api"):
            return
        with self.api._LAUNCH_LOCK:
            for event in list(self.api._LAUNCH_CANCEL.values()):
                event.set()
            threads = list(self.api._LAUNCH_THREADS.values())
        for thread in threads:
            if thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=2.0)
        with self.api._LAUNCH_LOCK:
            self.api._LAUNCH_STATE.clear()
            self.api._LAUNCH_THREADS.clear()
            self.api._LAUNCH_CANCEL.clear()

    def test_stop_during_active_chain_cancels_then_scheduler_then_emulator(self):
        entered = threading.Event()
        events: list[str] = []

        def fake_chain(config_id):
            event = self.api._launch_cancel_event(config_id)
            self.assertIsNotNone(event)
            self.api._launch_update(config_id, phase="adb", message="等待 adb")
            entered.set()
            if event.wait(3.0):
                events.append("worker_cancelled")
            else:
                events.append("worker_timeout")

        mgr = _FakeMgr(events)
        ctl = _FakeCtl(events)
        with mock.patch.object(self.api, "_run_launch_chain", side_effect=fake_chain), \
                mock.patch("backend.services.scheduler_manager.get_scheduler_manager",
                           return_value=mgr), \
                mock.patch.object(self.api, "_resolved_target", return_value=_target()), \
                mock.patch.object(self.api, "_emulator", return_value=ctl):
            accepted = self.api.request_launch_chain("Config_1", "manual")
            self.assertTrue(accepted["accepted"])
            self.assertTrue(entered.wait(2.0))
            result = self.api.stop_launch_chain("Config_1")
        self.assertTrue(result["ok"])
        self.assertTrue(result["stopped"])
        self.assertTrue(result["scheduler_stopped"])
        self.assertEqual(result["state"]["phase"], "cancelled")
        self.assertFalse(result["state"]["ok"])
        self.assertFalse(result["state"]["working"])
        self.assertFalse(result["state"]["stopping"])
        self.assertEqual(events, ["worker_cancelled", "lock_enter:Config_1",
                                  "scheduler_stop", "emulator_stop",
                                  "lock_exit:Config_1"])
        self.assertLess(events.index("scheduler_stop"), events.index("emulator_stop"))
        self.assertEqual(ctl.stop_calls, 1)
        self.assertEqual(len(mgr.calls), 1)
        self.assertGreater(mgr.calls[0][2], 0.0)
        self.assertIn("停止一键启动", mgr.calls[0][1])
        self.assertNotIn("Config_1", self.api._LAUNCH_THREADS)
        self.assertNotIn("Config_1", self.api._LAUNCH_CANCEL)

    def test_stop_interrupts_real_adb_wait_without_error_or_game_launch(self):
        events: list[str] = []
        ctl = _FakeCtl(events)
        game_called = []
        target = _target(ctl)

        from backend.services.emulator_control import EmulatorController

        def fake_game(*args, **kwargs):
            game_called.append(1)
            return True, "不应进入火影启动"

        mgr = _FakeMgr(events)
        with mock.patch.object(EmulatorController, "from_config", return_value=ctl), \
                mock.patch.object(self.api, "_resolved_target", return_value=target), \
                mock.patch.object(self.api, "_try_connect_offline_target",
                                  return_value=None), \
                mock.patch.object(self.api, "_launch_game", side_effect=fake_game), \
                mock.patch.object(self.api, "_emulator", return_value=ctl), \
                mock.patch("backend.services.scheduler_manager.get_scheduler_manager",
                           return_value=mgr):
            accepted = self.api.request_launch_chain("Config_1", "manual")
            self.assertTrue(accepted["accepted"])
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if self.api._launch_snapshot("Config_1").get("phase") == "adb":
                    break
                time.sleep(0.02)
            self.assertEqual(self.api._launch_snapshot("Config_1").get("phase"), "adb")
            result = self.api.stop_launch_chain("Config_1")
            self.assertTrue(result["ok"])
            self.assertEqual(result["state"]["phase"], "cancelled")
            self.assertNotIn("error", [e for e in events if e.startswith("error")])
            self.assertFalse(game_called, "取消后不能继续启动火影")
            self.assertEqual(events.count("emulator_start"), 1)
            self.assertEqual(events.count("emulator_stop"), 1)
            self.assertEqual(events.count("scheduler_stop"), 1)
            self.assertLess(events.index("scheduler_stop"), events.index("emulator_stop"))

    def test_stop_after_backend_done_still_stops_scheduler_then_emulator(self):
        events: list[str] = []
        mgr = _FakeMgr(events)
        ctl = _FakeCtl(events)
        self.api._LAUNCH_STATE["Config_1"] = {
            "phase": "done", "ok": True, "working": False, "started_at": 100.0,
            "message": "模拟器+火影已就绪"}
        with mock.patch("backend.services.scheduler_manager.get_scheduler_manager",
                        return_value=mgr), \
                mock.patch.object(self.api, "_resolved_target", return_value=_target()), \
                mock.patch.object(self.api, "_emulator", return_value=ctl):
            result = self.api.stop_launch_chain("Config_1")
        self.assertTrue(result["stopped"])
        self.assertEqual(result["state"]["phase"], "cancelled")
        self.assertEqual(events, ["lock_enter:Config_1", "scheduler_stop",
                                  "emulator_stop", "lock_exit:Config_1"])
        self.assertEqual(ctl.stop_calls, 1)

    def test_scheduler_stop_failure_does_not_close_emulator_or_report_success(self):
        events: list[str] = []
        mgr = _FakeMgr(events, stop_ok=False, stop_error="收尾超时")
        ctl = _FakeCtl(events)
        self.api._LAUNCH_STATE["Config_1"] = {
            "phase": "done", "ok": True, "working": False, "started_at": 100.0}
        with mock.patch("backend.services.scheduler_manager.get_scheduler_manager",
                        return_value=mgr), \
                mock.patch.object(self.api, "_resolved_target", return_value=_target()), \
                mock.patch.object(self.api, "_emulator", return_value=ctl):
            with self.assertRaises(HTTPException) as caught:
                self.api.stop_launch_chain("Config_1")
        self.assertEqual(caught.exception.status_code, 500)
        self.assertIn("停止一键启动前停止调度器失败", caught.exception.detail)
        self.assertEqual(ctl.stop_calls, 0)
        self.assertNotIn("emulator_stop", events)
        state = self.api._launch_snapshot("Config_1")
        self.assertEqual(state["phase"], "error")
        self.assertFalse(state["stopping"])
        self.assertIn("停止一键启动失败", state["message"])

    def test_stopping_blocks_new_launch_and_idle_stop_is_noop(self):
        events: list[str] = []
        mgr = _FakeMgr(events)
        ctl = _FakeCtl(events)
        idle = self.api.stop_launch_chain("Config_1")
        self.assertTrue(idle["ok"])
        self.assertFalse(idle["stopped"])
        self.assertEqual(events, [], "空闲时停止接口不得关闭任何资源")
        self.api._LAUNCH_STATE["Config_1"] = {
            "phase": "done", "ok": True, "working": False, "stopping": True,
            "started_at": 100.0}
        blocked = self.api.request_launch_chain("Config_1", "manual")
        self.assertTrue(blocked["already_running"])
        self.assertFalse(blocked["accepted"])
        with mock.patch("backend.services.scheduler_manager.get_scheduler_manager",
                        return_value=mgr), \
                mock.patch.object(self.api, "_resolved_target", return_value=_target()), \
                mock.patch.object(self.api, "_emulator", return_value=ctl):
            duplicate = self.api.stop_launch_chain("Config_1")
        self.assertTrue(duplicate["stopping"])
        self.assertFalse(duplicate["stopped"])
        self.assertEqual(events, [])


if _HAS_QT:
    class _UiFakeHttp(QObject):
        json_ready = Signal(str, object)
        failed = Signal(str, str)
        json_tagged = Signal(str, object, object)
        failed_tagged = Signal(str, object, str)

        def __init__(self):
            super().__init__()
            self.calls = []

        def get(self, path, timeout=None, tag=None):
            self.calls.append(("get", path))

        def post(self, path, payload=None, timeout=None, tag=None):
            self.calls.append(("post", path, timeout))

        def last(self, method, path_contains):
            for call in reversed(self.calls):
                if call[0] == method and path_contains in call[1]:
                    return call
            return None

        def emit_json(self, path, data):
            self.json_ready.emit(path, data)

        def emit_failed(self, path, message):
            self.failed.emit(path, message)


@unittest.skipUnless(_HAS_QT, "未安装 PySide6")
class LaunchChainStopUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ui.app import build_app

        cls.app = build_app(["test"])

    def _window(self):
        from ui.app import MainWindow

        win = MainWindow(demo=True)
        self.addCleanup(win.deleteLater)
        win._http = _UiFakeHttp()
        card = next(c for c in win._all_cards if c.kind == "account")
        return win, win._http, card.id

    def _menu_texts(self, win, cid):
        view = win.home
        model = view.model()
        cards = model.cards()
        row = next(i for i, c in enumerate(cards) if c.id == cid)
        menu = view.build_menu(model.index(row, 0))
        return [action.text() for action in menu.actions()
                if not action.isSeparator() and action.text()]

    def test_menu_button_changes_to_stop_then_restores_after_stop_response(self):
        win, fake, cid = self._window()
        base_text = "一键启动（模拟器+火影+调度）"
        self.assertIn(base_text, self._menu_texts(win, cid))
        self.assertNotIn("停止一键启动", self._menu_texts(win, cid))

        win._prepare_launch_attempt(cid)
        self.app.processEvents()
        texts = self._menu_texts(win, cid)
        self.assertIn("停止一键启动", texts)
        self.assertNotIn(base_text, texts)

        view = win.home
        model = view.model()
        row = next(i for i, c in enumerate(model.cards()) if c.id == cid)
        menu = view.build_menu(model.index(row, 0))
        stop_action = next(a for a in menu.actions()
                           if a.text() == "停止一键启动")
        self.assertTrue(stop_action.isEnabled())
        stop_action.trigger()
        self.app.processEvents()
        post = fake.last("post", f"/api/device/{cid}/launch-chain/stop")
        self.assertIsNotNone(post)
        self.assertTrue(win._ui_get(cid, "launch_stopping", False))
        self.assertTrue(win._launch_busy(cid))
        self.assertIn("停止一键启动", self._menu_texts(win, cid))

        fake.emit_json(post[1], {
            "ok": True, "stopped": True, "scheduler_stopped": True,
            "message": "已停止一键启动",
            "state": {"phase": "cancelled", "message": "已停止一键启动",
                      "stopping": False},
        })
        self.app.processEvents()
        self.assertFalse(win._ui_get(cid, "launch_chain_active", False))
        self.assertFalse(win._ui_get(cid, "launch_stopping", False))
        self.assertEqual(win._ui_get(cid, "launch_phase", ""), "cancelled")
        self.assertFalse(win._launch_busy(cid))
        self.assertIn(base_text, self._menu_texts(win, cid))
        self.assertNotIn("停止一键启动", self._menu_texts(win, cid))

    def test_button_stays_stop_while_scheduler_starting_and_can_cancel_then(self):
        win, fake, cid = self._window()
        base_text = "一键启动（模拟器+火影+调度）"
        win._ui_set(cid, "launch_started_at", 100.0)
        win._prepare_launch_attempt(cid)
        win._on_launch_status(cid, {
            "phase": "adb", "started_at": 200.0, "message": "等待 adb"})
        win._on_launch_status(cid, {
            "phase": "done", "ok": True, "started_at": 200.0,
            "message": "模拟器+火影已就绪"})
        self.app.processEvents()
        self.assertTrue(fake.last("post", f"/api/scheduler/start/{cid}"))
        self.assertTrue(win._ui_get(cid, "launch_waiting_scheduler", False))
        self.assertIn("停止一键启动", self._menu_texts(win, cid),
                      "后端 launch-chain 完成后，调度器启动中仍保持停止按钮")

        # 调度器启动中点击停止：先停调度器再关模拟器由后端 stop 接口完成
        win._stop_launch_chain(cid)
        stop = fake.last("post", f"/api/device/{cid}/launch-chain/stop")
        self.assertIsNotNone(stop)
        fake.emit_json(stop[1], {
            "ok": True, "stopped": True, "scheduler_stopped": True,
            "message": "已停止一键启动",
            "state": {"phase": "cancelled", "stopping": False},
        })
        self.app.processEvents()
        self.assertFalse(win._launch_busy(cid))
        self.assertFalse(win._ui_get(cid, "launch_waiting_scheduler", False))
        self.assertIn(base_text, self._menu_texts(win, cid))
        win._ui_set(cid, "lifecycle_polls", None)

    def test_button_restores_when_scheduler_running_completes_one_click(self):
        win, fake, cid = self._window()
        base_text = "一键启动（模拟器+火影+调度）"
        win._prepare_launch_attempt(cid)
        win._on_launch_status(cid, {
            "phase": "done", "ok": True, "started_at": 300.0,
            "message": "模拟器+火影已就绪"})
        self.app.processEvents()
        self.assertTrue(win._launch_busy(cid))
        self.assertIn("停止一键启动", self._menu_texts(win, cid))
        # 取消/错误回执恢复
        win._on_launch_status(cid, {
            "phase": "error", "ok": False, "started_at": 300.0,
            "message": "调度器启动失败"})
        self.app.processEvents()
        self.assertFalse(win._launch_busy(cid))
        self.assertIn(base_text, self._menu_texts(win, cid))
        win._ui_set(cid, "lifecycle_polls", None)

        # 新一轮：调度器真正 running 才恢复
        win._prepare_launch_attempt(cid)
        win._ui_set(cid, "launch_started_at", 300.0)
        win._on_launch_status(cid, {
            "phase": "done", "ok": True, "started_at": 400.0,
            "message": "就绪"})
        self.app.processEvents()
        self.assertTrue(win._ui_get(cid, "launch_waiting_scheduler", False))
        self.assertTrue(win._launch_busy(cid))
        win._apply_snapshot({"config_id": cid, "running": True,
                             "status": "running", "tasks": []})
        self.app.processEvents()
        self.assertFalse(win._ui_get(cid, "launch_chain_active", False))
        self.assertFalse(win._launch_busy(cid))
        self.assertIn(base_text, self._menu_texts(win, cid))
        win._ui_set(cid, "lifecycle_polls", None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
