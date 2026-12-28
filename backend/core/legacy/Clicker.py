"""连点器门面（对外 API 保持不变）。

重构要点（v0.17.60）
-------------------
旧实现每个 ``Operationer`` 各持一个 ``Clicker``，``start()`` 新建线程、
``stop()`` join 线程，并且每次 start 都可能重建设备端 minitouch 服务。
任务里 ``start/stop`` 会被调用几十次，于是"线程 + 设备端进程"被反复建销，
每个触点周期还各自发包一次——这正是"性能弱、耗线程"的来源。

现在 ``Clicker`` 只是**门面**：真正的执行体是按设备串口全局唯一的
:class:`~backend.core.legacy.Control.clicker_engine.ClickEngine`（一条长驻
线程、集中批量提交）。本类保持 ``update_coordinates`` / ``start`` / ``stop`` /
``wait_stopped`` / ``running`` 的原有语义，因此所有任务代码无需改动。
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
        self._state_lock = threading.Lock()
        self._coordinates: List[Tuple[int, int]] = []
        self._coord_lock = threading.Lock()
        # 停止等待：引擎线程长驻，会话失效即视为"已停止"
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
        if self.running:
            return ClickerState.RUNNING
        session = self._current_session()
        if session is not None and getattr(session, "running", False):
            return ClickerState.RUNNING
        return ClickerState.IDLE

    # ------------------------- 对外 API -------------------------
    def start(self):
        """启动连点（注册/接管全局引擎的当前连点会话）。"""
        with self._coord_lock:
            coords_copy = self._coordinates.copy()
        if not coords_copy:
            self.logger.warning("坐标列表为空，无法启动点击线程")
            return

        with self._state_lock:
            existing = self._session
            if existing is not None and existing.running:
                if not self._duplicate_start_logged:
                    self._duplicate_start_logged = True
                    self.logger.debug(
                        "连点会话运行中，忽略重复启动请求（本会话后续重复调用不再记录）")
                return
            try:
                engine = self._get_engine()
            except Exception as e:
                self.logger.error(f"获取连点引擎失败: {e}")
                return
            self._engine = engine
            if existing is None:
                session = engine.register()
                self._session = session
            else:
                session = existing
                engine.promote(session)
            task_name = str(getattr(self.operationer, "task_name", "") or "")
            session.begin(coords_copy, task_name=task_name,
                          scene_getter=self._scene_name)
            self._stopped_event.clear()
            self.running = True
            self._duplicate_start_logged = False
        coords_text = ", ".join(f"({x},{y})" for x, y in coords_copy)
        self.logger.debug(
            "已启动 MiniTouch 多点连点（共享引擎）：session=%s task=%s serial=%s "
            "坐标数量=%d coords=[%s]",
            session.session_id, task_name, self.device_serial,
            len(coords_copy), coords_text)

    def stop(self):
        """停止连点：会话立即失效，引擎线程保留待下次复用。"""
        with self._state_lock:
            session = self._session
            if session is None:
                self.running = False
                self._stopped_event.set()
                return
            was_active = bool(session.running or self.running)
            session.stop()
            engine = self._engine
            self.running = False
            self._stopped_event.set()
            self._duplicate_start_logged = False
        if engine is not None:
            engine.unregister(session)
        if was_active:
            elapsed_ms = int(max(0.0, time.time() - float(
                getattr(session, "started_at", 0.0) or 0.0)) * 1000)
            self.logger.debug(
                "连点已停止（引擎线程保留复用）：session=%s task=%s "
                "batches_ok=%s batches_failed=%s elapsed_ms=%s last_error=%s",
                session.session_id, session.task_name, session.batches_ok,
                session.batches_failed, elapsed_ms,
                session.last_error or "-")

    def telemetry_snapshot(self, scene: str = "") -> dict:
        """当前连点会话的只读现场快照（超时/停止/告警日志使用）。"""
        session = self._current_session()
        engine = self._engine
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
        try:
            serial = str(self.device_serial or "")
        except Exception as e:
            serial = f"<serial_error:{type(e).__name__}>"
        return {
            "session_id": int(getattr(session, "session_id", 0) or 0) if session else 0,
            "task": str(getattr(session, "task_name", "") or
                        getattr(self.operationer, "task_name", "") or ""),
            "scene": str(scene or ""),
            "serial": serial,
            "active": bool(self.running and session is not None and session.running),
            "session_running": bool(session is not None and session.running),
            "engine_alive": bool(engine is not None and engine.alive),
            "control_ready": bool(control is not None and
                                  getattr(control, "ready", False)),
            "elapsed_ms": (int((now_mono - started) * 1000) if started else 0),
            "batches_ok": int(getattr(session, "batches_ok", 0) or 0) if session else 0,
            "batches_failed": int(
                getattr(session, "batches_failed", 0) or 0) if session else 0,
            "consecutive_failures": int(
                getattr(session, "consecutive_failures", 0) or 0) if session else 0,
            "last_ok_age_ms": (
                int((now_mono - last_ok) * 1000) if last_ok else None),
            "last_error": str(getattr(session, "last_error", "") or "") if session else "",
            "coords": ([list(p) for p in session.snapshot()] if session else []),
        }

    def wait_stopped(self, timeout: float = 3.0) -> bool:
        """等待连点真正停下（不再发包）。

        引擎线程长驻，因此这里等待的是"本会话不再投递点击"而不是线程退出；
        会话失效是即时的，唯一的延迟来自在途批次（设备端已在执行的命令流，
        上限见 ``_BATCH_TARGET_SECONDS``）。

        :param timeout: 最长等待秒数
        :return: True=已停止
        """
        deadline = time.perf_counter() + max(float(timeout), 0.0)
        while time.perf_counter() < deadline:
            if self._stopped_event.is_set():
                self.running = False
                return True
            time.sleep(0.02)
        if self._stopped_event.is_set():
            self.running = False
            return True
        self.running = True
        self.logger.warning("等待连点停止超时")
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
