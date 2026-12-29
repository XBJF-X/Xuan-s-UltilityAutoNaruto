"""连点器门面（对外 API 保持不变）。

重构要点（v0.17.60）
-------------------
旧实现每个 ``Operationer`` 各持一个 ``Clicker``，``start()`` 新建线程、
``stop()`` join 线程，并且每次 start 都可能重建设备端 minitouch 服务。
任务里 ``start/stop`` 会被调用几十次，于是"线程 + 设备端进程"被反复建销，
每个触点周期还各自发包一次——这正是"性能弱、耗线程"的来源。

现在 ``Clicker`` 只是**门面**：真正的执行体是按设备串口全局唯一的
:class:`~backend.core.legacy.Control.clicker_engine.ClickEngine`（一条长驻
线程、单周期主机节拍）。本类保持 ``update_coordinates`` / ``start`` / ``stop`` /
``running`` 的调用兼容；``wait_stopped`` 现在等待本会话 worker 真正退出
（含在途 send），不再只等 stop 自己置的事件。每次真实 start 创建新会话，
旧会话一经接管／停止永久撤销，不能重新激活。
"""
import enum
import logging
import threading
import time
from typing import List, Optional, Tuple

from backend.core.legacy.Control import resolve_control_mode
from backend.core.legacy.Control.clicker_engine import (
    ClickerSession,
    get_click_engine,
)


class ClickerState(enum.Enum):
    """连点状态（v0.19：running 保留兼容，状态判断用枚举）。"""

    IDLE = "idle"
    RUNNING = "running"


class Clicker:
    """连点器门面：把调用转交给按设备全局唯一的连点引擎。"""

    def __init__(self, operationer, parent_logger=None):
        """
        初始化连点器
        :param operationer: 操作器实例
        :param parent_logger: 父日志器
        """
        self.logger = parent_logger.getChild("连点器") if parent_logger else logging.getLogger("连点器")
        self.operationer = operationer
        self.config = operationer.config
        # U2 已弃用：存量配置里的 1 归一化为 MiniTouch（见 resolve_control_mode）
        self.control_mode = resolve_control_mode(
            self.config.get_config('控制模式'), self.logger)
        # M-05：不缓存构造时的 device.serial；控制串口每次经 control_health 解析。
        self._device_serial_override = ""

        self.running = False

        self._engine = None
        self._session: Optional[ClickerSession] = None
        # stop 后保留最后一个会话用于 wait_stopped／超时现场；它已 revoked，不参与派发。
        self._last_session: Optional[ClickerSession] = None
        self._state_lock = threading.Lock()
        self._coordinates: List[Tuple[int, int]] = []
        self._coord_lock = threading.Lock()
        # 兼容旧内部读者保留；是否真正停止只以会话 done_event／引擎确认为准。
        self._stopped_event = threading.Event()
        self._stopped_event.set()
        # 同一 active 会话的重复 start 调用只记首次，防止战斗循环每秒刷屏
        self._duplicate_start_logged = False

    # ------------------------- 引擎与会话 -------------------------
    def _resolve_device_serial(self) -> str:
        if self._device_serial_override:
            return str(self._device_serial_override).strip().replace("：", ":")
        device = getattr(self.operationer, "device", None)
        serial = ""
        if device is not None:
            try:
                from backend.core.control_health import resolve_control_serial
                serial = resolve_control_serial(device) or ""
            except Exception:
                serial = ""
            if not serial:
                serial = str(getattr(device, "serial", "") or "")
        if not serial:
            serial = str(self.config.get_config("串口", "") or "")
        return serial.strip().replace("：", ":")

    @property
    def device_serial(self) -> str:
        """当前有效控制串口（动态解析；仅测试兼容 setter 可覆盖）。"""
        return self._resolve_device_serial()

    @device_serial.setter
    def device_serial(self, value) -> None:
        self._device_serial_override = str(value or "")

    def _get_engine(self):
        """取（或创建）本设备共享的连点引擎。"""
        device = getattr(self.operationer, "device", None)
        if device is None:
            raise RuntimeError("操作器未持有设备实例，无法启动连点")
        serial = self._resolve_device_serial()
        if not serial:
            raise RuntimeError("设备串口为空，无法启动连点")
        return get_click_engine(device, serial, self.logger, config=self.config)

    def _current_session(self) -> Optional[ClickerSession]:
        with self._state_lock:
            return self._session

    def _scene_name(self) -> str:
        scene = getattr(getattr(self.operationer, "current_scene", None), "name", "")
        return str(scene or "")

    @property
    def state(self) -> ClickerState:
        """当前连点状态（running 的枚举化只读视图）。"""
        session = self._current_session()
        if session is not None and getattr(session, "revoked", False):
            return ClickerState.IDLE
        if session is not None and getattr(session, "running", False):
            return ClickerState.RUNNING
        if self.running and session is None:
            # 兼容裸替身只设置 running 的旧状态用例；真实流程 start 会绑定会话。
            return ClickerState.RUNNING
        return ClickerState.IDLE

    def _on_session_exit(self, session: ClickerSession) -> None:
        """引擎 worker 完全退出后同步门面状态（由引擎在释放其锁后回调）。"""
        with self._state_lock:
            if self._session is session:
                self.running = False
                self._duplicate_start_logged = False
                self._last_session = session
                self._stopped_event.set()
            elif self._session is None:
                self._stopped_event.set()

    # ------------------------- 对外 API -------------------------
    def start(self):
        """启动连点：每次真实启动注册全新、不可复活的会话。

        同一活动会话上的重复 start 仍幂等忽略（保留日志限频）；凡是会话
        已失效／已撤销／失去 current 的情况都创建新会话，绝不 promote 旧会话。
        """
        with self._coord_lock:
            coords_copy = self._coordinates.copy()
        if not coords_copy:
            self.logger.warning("坐标列表为空，无法启动点击线程")
            return

        with self._state_lock:
            existing = self._session
            if (existing is not None and existing.running
                    and not getattr(existing, "revoked", False)
                    and self._engine is not None and self._engine.alive
                    and self._engine.current_session() is existing):
                if not self._duplicate_start_logged:
                    self._duplicate_start_logged = True
                    self.logger.debug(
                        "连点会话运行中，忽略重复启动请求（本会话后续重复调用不再记录）")
                return
            old_engine = self._engine
            try:
                engine = self._get_engine()
            except Exception as e:
                self.logger.error(f"获取连点引擎失败: {e}")
                return
            task_name = str(getattr(self.operationer, "task_name", "") or "")
            # register() 在引擎锁内先撤销此前全部会话（含同设备其他 Clicker 的
            # current），再把新对象挂入；begin 只发生在全新对象内且只执行一次。
            session = engine.register(
                coords_copy, task_name=task_name,
                scene_getter=self._scene_name, on_exit=self._on_session_exit)
            if existing is not None and existing is not session:
                # 设备串口切换时旧会话在另一个 engine；显式注销保证旧 owner 永久失效。
                if old_engine is not None and old_engine is not engine:
                    old_engine.unregister(existing, reason="切换连点引擎")
                else:
                    engine.unregister(existing, reason="被新会话取代")
            self._engine = engine
            self._session = session
            self._last_session = session
            self._stopped_event.clear()
            self.running = True
            self._duplicate_start_logged = False
        coords_text = ", ".join(f"({x},{y})" for x, y in coords_copy)
        self.logger.debug(
            "已启动 MiniTouch 多点连点（共享引擎）：session=%s task=%s serial=%s "
            "坐标数量=%d coords=[%s]",
            session.session_id, task_name, self.device_serial,
            len(coords_copy), coords_text)

    def stop(self, *, wait: bool = False, timeout: float = 3.0) -> bool:
        """撤销并原子注销当前会话；默认非阻塞，``wait=True`` 等待其真正退出。

        返回 True 表示会话已撤销且已原子注销 current；若 ``wait=True``，返回值
        等同于 :meth:`wait_stopped`（在途 send 阻塞／超时则 False）。
        """
        with self._state_lock:
            session = self._session
            if session is None:
                self.running = False
                self._stopped_event.set()
                self._duplicate_start_logged = False
                was_active = False
            else:
                was_active = bool(session.running or self.running)
                engine = self._engine
                self.running = False
                self._duplicate_start_logged = False
                self._session = None
                self._last_session = session
                # 与 start 互斥地撤销 + 清除引用；unregister 只按对象身份撤销，
                # 绝不会 promote 旧会话，也不会误伤随后注册的新会话。
                if engine is not None:
                    engine.unregister(session, reason="Clicker.stop")
                self._stopped_event.set()
        if was_active:
            elapsed_ms = int(max(0.0, time.time() - float(
                getattr(session, "started_at", 0.0) or 0.0)) * 1000)
            self.logger.debug(
                "连点已停止受理（会话已撤销；引擎线程保留复用）：session=%s task=%s "
                "batches_ok=%s batches_failed=%s elapsed_ms=%s last_error=%s",
                session.session_id, session.task_name, session.batches_ok,
                session.batches_failed, elapsed_ms,
                session.last_error or "-")
        if wait:
            return self.wait_stopped(timeout)
        return True

    def telemetry_snapshot(self, scene: str = "") -> dict:
        """当前连点会话的只读现场快照（超时/停止/告警日志使用）。"""
        with self._state_lock:
            session = self._session
            engine = self._engine
            facade_running = self.running
        manager = getattr(getattr(self.operationer, "device", None),
                          "control_manager", None)
        control = None
        if manager is not None:
            try:
                control = manager.get_current_control()
            except Exception:
                control = None
        if not scene:
            scene = self._scene_name()
        now_mono = time.monotonic()
        last_ok = float(getattr(session, "last_ok_mono", 0.0) or 0.0) if session else 0.0
        started = float(getattr(session, "started_mono", 0.0) or 0.0) if session else 0.0
        last_progress = float(
            getattr(session, "last_progress_mono", 0.0) or 0.0) if session else 0.0
        in_flight_since = float(
            getattr(session, "in_flight_since", 0.0) or 0.0) if session else 0.0
        revoked = bool(getattr(session, "revoked", False)) if session else False
        owned = False
        when = getattr(engine, "owns_session", None) if engine is not None else None
        if callable(when) and session is not None:
            try:
                owned = bool(when(session))
            except Exception:
                owned = False
        try:
            serial = str(self.device_serial or "")
        except Exception as e:
            serial = f"<serial_error:{type(e).__name__}>"
        return {
            "session_id": int(getattr(session, "session_id", 0) or 0) if session else 0,
            "generation": int(getattr(session, "session_id", 0) or 0) if session else 0,
            "task": str(getattr(session, "task_name", "") or
                        getattr(self.operationer, "task_name", "") or ""),
            "scene": str(scene or ""),
            "serial": serial,
            "active": bool(
                facade_running and session is not None and session.running
                and not revoked and owned),
            "session_running": bool(session is not None and session.running),
            "session_revoked": revoked,
            "owner": owned,
            "engine_alive": bool(engine is not None and engine.alive),
            "control_ready": bool(control is not None and
                                  getattr(control, "ready", False)),
            "elapsed_ms": (int((now_mono - started) * 1000) if started else 0),
            "batches_ok": int(getattr(session, "batches_ok", 0) or 0) if session else 0,
            "batches_failed": int(
                getattr(session, "batches_failed", 0) or 0) if session else 0,
            "consecutive_failures": int(
                getattr(session, "consecutive_failures", 0) or 0) if session else 0,
            "in_flight": bool(getattr(session, "in_flight", False)) if session else False,
            "in_flight_ms": (
                int(max(0.0, now_mono - in_flight_since) * 1000)
                if in_flight_since else 0),
            "last_dispatch_duration_ms": int(
                getattr(session, "last_dispatch_duration_ms", 0) or 0) if session else 0,
            "last_progress_age_ms": (
                int(max(0.0, now_mono - last_progress) * 1000)
                if last_progress else None),
            "last_ok_age_ms": (
                int(max(0.0, now_mono - last_ok) * 1000) if last_ok else None),
            "watchdog_fault": bool(
                getattr(session, "watchdog_fault", False)) if session else False,
            "watchdog_reason": (
                str(getattr(session, "watchdog_reason", "") or "") if session else ""),
            "last_error": str(getattr(session, "last_error", "") or "") if session else "",
            "coords": ([list(p) for p in session.snapshot()] if session else []),
        }

    def wait_stopped(self, timeout: float = 3.0) -> bool:
        """等待目标会话的 worker 完全退出（含在途 send 与抬起触点）。

        等的是引擎在 ``_run`` finally 设置的 ``session.done_event``，不是
        ``stop()`` 自己置的 Event。stop 后仍被阻塞的 send、尚未返回的
        ``up_all_contacts`` 都会让本方法在超时后返回 False 并留下明确现场。

        :param timeout: 最长等待秒数
        :return: True=本会话已不再派发且 worker 已退出；False=超时未确认
        """
        with self._state_lock:
            target = self._session if self._session is not None else self._last_session
            engine = self._engine
        if target is None:
            return True
        timeout = max(float(timeout), 0.0)
        deadline = time.monotonic() + timeout
        target_done = target.done_event.wait(timeout)
        remaining = max(0.0, deadline - time.monotonic())
        engine_idle = True
        wait_idle = getattr(engine, "wait_idle", None) if engine is not None else None
        if callable(wait_idle):
            engine_idle = bool(wait_idle(remaining))
        if target_done and engine_idle:
            with self._state_lock:
                if self._session is target or self._session is None:
                    self.running = False
            return True
        now = time.monotonic()
        in_flight_since = float(getattr(target, "in_flight_since", 0.0) or 0.0)
        last_progress = float(getattr(target, "last_progress_mono", 0.0) or 0.0)
        self.logger.warning(
            "等待连点停止超时（%.2fs）：session=%s task=%s done=%s revoked=%s "
            "in_flight=%s in_flight_ms=%s last_progress_age_ms=%s "
            "engine_idle=%s last_error=%s",
            timeout, getattr(target, "session_id", 0),
            getattr(target, "task_name", "") or "-",
            bool(target_done),
            bool(getattr(target, "revoked", False)),
            bool(getattr(target, "in_flight", False)),
            int(max(0.0, now - in_flight_since) * 1000) if in_flight_since else 0,
            int(max(0.0, now - last_progress) * 1000) if last_progress else None,
            bool(engine_idle),
            getattr(target, "last_error", "") or "-")
        return False

    def update_coordinates(self, coordinates: List[Tuple[int, int]]):
        """更新坐标列表。

        与旧实现不同：**运行中更新会立即生效**（旧实现需要先 stop 再 start）。
        当前会话直接替换坐标，引擎下一批即按新坐标投递。
        """
        coords = [(int(x), int(y)) for x, y in coordinates]
        with self._coord_lock:
            self._coordinates = coords
        session = self._current_session()
        if session is not None:
            session.set_coordinates(coords)
