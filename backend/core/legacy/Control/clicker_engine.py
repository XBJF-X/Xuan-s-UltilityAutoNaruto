"""连点器执行引擎（全局单例 + 长驻线程 + 集中批量提交）。

旧实现的三处浪费
----------------
1. **每个任务一个 Clicker、每次 start 新建线程**：``Operationer`` 各持一个
   ``Clicker``，``start()`` 起线程、``stop()`` join 线程。一个任务里
   ``start/stop`` 会调用几十次（见 ``Task/WuChaBieYuXuanSai.py`` 等），
   线程对象反复创建销毁，且每次都要重新进入循环、重新校验控制实例。
2. **设备端服务被反复杀掉重启**：``MiniTouch`` 的启停都会 ``pidof minitouch``
   + kill，一次 start/stop 就是一轮设备端进程与 socket 的建销。
3. **每个触点周期单独发包**：``multi_tap`` 一轮一个 ``publish``，而
   ``sendall + recv`` 每次都要一次 Python 侧往返，连点速度被往返次数限住。

本模块的做法
------------
* **全局单例**：按设备串口（``serial``）维护**唯一** ``ClickEngine``，
  同一台设备上的所有任务共享同一个连点执行体与同一条设备端 minitouch 连接
  （``get_click_engine`` / ``shutdown_device_clickers``）。
* **长驻线程**：每个引擎只有**一条**工作线程，跨越所有任务的 start/stop 存活，
  空闲时阻塞等待；任务切换不再创建/销毁线程。
* **会话语义**：每次 ``start()`` 注册一个 :class:`ClickerSession`，同一时刻只有
  一个"当前连点会话"在投递点击（后注册者接管，先前会话自动失效），因此
  "多个任务同时连点导致坐标互相打架"不会发生。
* **集中批量提交**：与设备端无关的构造逻辑放在
  :mod:`backend.core.legacy.Control.touch_batch`，一次 ``publish`` 投递多个
  点击周期，把 N 次往返压成 1 次；Python 侧按设备端实际耗时补偿，节奏更稳。
"""
import itertools
import json
import logging
import threading
import time
from typing import Dict, List, Optional, Sequence, Tuple

from backend.core.legacy.Control import touch_batch, touch_residue

# 连点健康巡检间隔（秒）。不再按固定存活上限无条件重建 minitouch：
# 每 30s 在投递批次之间做一次探测，只有失败才重建；点击失败仍立即触发恢复。
HEALTH_CHECK_INTERVAL = 30.0

# 连点投递遥测/失败告警的限频间隔（秒）。只对状态变化和低频摘要写日志，
# 不再每条点击周期/每轮 start 都刷一条。
CLICKER_TELEMETRY_INTERVAL = 30.0
CLICKER_FAILURE_WARN_INTERVAL = 30.0

# 独立进度监督：worker 卡在 send 中时仍由独立线程检查并告警。
# 阈值在正常周期（最长约 2s/周期）之上；测试可 monkeypatch 这些模块级常量。
CLICKER_WATCHDOG_INTERVAL = 1.0
CLICKER_PROGRESS_TIMEOUT_SECONDS = 30.0
CLICKER_IN_FLIGHT_TIMEOUT_SECONDS = 5.0

# 空闲等待轮询间隔（秒）：仅在没有连点会话时使用，开销可忽略
_IDLE_POLL_INTERVAL = 0.25

# 停止响应粒度（秒）：等待期间以该粒度检查停止信号，保证停止及时
_STOP_POLL_INTERVAL = 0.01

# 默认连点周期（秒）：与旧实现 time.sleep(0.15) + duration 0.08 的节奏一致
DEFAULT_TAP_INTERVAL_SECONDS = 0.23
_MIN_TAP_INTERVAL_SECONDS = 0.02
_MAX_TAP_INTERVAL_SECONDS = 2.0

# 单周期按下保持时长（毫秒）：与旧实现 multi_tap(duration=0.08) 等价
_TAP_HOLD_MS = 80

# 每批批量提交的目标设备端工作时长（秒）：越大则往返次数越少、停止延迟越大。
# 0.5s 是折中：往返次数比"一轮一发"少 1~2 个数量级，同时停止最多多等 0.5s。
_BATCH_TARGET_SECONDS = 0.5

# 全局设置项（[助手设置] 连点间隔），单位毫秒；留空/非法时用默认值
_SETTING_SECTION = "助手设置"
_SETTING_TAP_INTERVAL_MS = "连点间隔"

_engines_lock = threading.Lock()
_engines: Dict[str, "ClickEngine"] = {}
_session_seq = itertools.count(1)

_logger = logging.getLogger("连点器")


def normalize_serial(serial) -> str:
    """串口归一化：全角冒号换半角，去首尾空白。"""
    return str(serial or "").strip().replace("：", ":")


def _select_batch_cycles(interval_ms: int) -> int:
    """选择满足“设备端显式等待不超过批次预算”的最大周期数。

    当前协议下设备端一批 N 个周期的显式等待为
    ``N * hold + (N - 1) * interval``（最后一个周期后不加 interval）。
    旧实现按 ``round(target / interval)`` 反推周期数，快速间隔会把设备端
    工作量放大到数秒，而主机仍按 ``N * interval`` 发下一批，必然超发。
    """
    interval_ms = max(0, int(interval_ms))
    hold_ms = max(0, int(_TAP_HOLD_MS))
    budget_ms = max(1, int(round(_BATCH_TARGET_SECONDS * 1000.0)))
    period_ms = hold_ms + interval_ms
    if period_ms <= 0:
        return touch_batch.MAX_CYCLES_PER_PUBLISH
    # N*hold + (N-1)*interval <= budget
    # <=> N*(hold+interval) <= budget+interval
    cycles = (budget_ms + interval_ms) // period_ms
    return max(1, min(int(cycles), touch_batch.MAX_CYCLES_PER_PUBLISH))


def _batch_explicit_wait_ms(cycles: int, interval_ms: int) -> int:
    """设备端一批 ``cycles`` 个周期的显式等待总毫秒数。"""
    cycles = max(1, int(cycles))
    return (cycles * max(0, int(_TAP_HOLD_MS))
            + (cycles - 1) * max(0, int(interval_ms)))


def _resolve_tap_interval_seconds() -> float:
    """读取全局设置里的连点间隔（毫秒），失败/非法时用默认值并夹到安全区间。"""
    ms: Optional[float] = None
    try:
        from backend.core.settings_store import SettingsService
        raw = SettingsService().get(_SETTING_SECTION, _SETTING_TAP_INTERVAL_MS) or ""
        value = float(str(raw).strip())
        # 兼容"填成秒"的写法：< 5 视为秒（例如填 0.3 秒），否则视为毫秒
        ms = value * 1000.0 if 0 < value < 5 else value
    except Exception:
        ms = None
    seconds = DEFAULT_TAP_INTERVAL_SECONDS if ms is None else ms / 1000.0
    return max(_MIN_TAP_INTERVAL_SECONDS, min(seconds, _MAX_TAP_INTERVAL_SECONDS))


def get_click_engine(device, serial: str, logger=None, *, config=None) -> "ClickEngine":
    """取（或创建）某设备的全局连点引擎。

    :param device: ``Device`` 实例（引擎据此取控制实例、转换坐标）
    :param serial: 设备串口（引擎单例的键）
    :param logger: 可选日志器
    """
    from backend.core.control_health import stable_control_key
    normalized_serial = normalize_serial(serial)
    key = stable_control_key(device, normalized_serial, config)
    if not normalized_serial or not key:
        raise ValueError("设备串口为空，无法创建连点引擎")
    with _engines_lock:
        engine = _engines.get(key)
        if engine is None or not engine.alive:
            engine = ClickEngine(device, normalized_serial, logger)
            engine.identity_key = key
            _engines[key] = engine
        else:
            # 同一串口复用引擎：只更新设备引用（调度器重建 Device 后仍指向新实例）
            engine.device = device
            if normalized_serial:
                engine.serial = normalized_serial
        return engine


def shutdown_device_clickers(serial: str, logger=None, *, device=None,
                             config=None) -> None:
    """关闭并移除某设备的连点引擎（设备/调度器释放时调用）。

    只应在对应设备的任务确实停下后调用；调用后该串口的连点会话全部失效。
    """
    from backend.core.control_health import stable_control_key
    normalized = normalize_serial(serial)
    key = stable_control_key(device, normalized, config)
    keys: list[str] = []
    with _engines_lock:
        for registry_key, candidate in list(_engines.items()):
            identity = str(getattr(candidate, "identity_key", registry_key) or registry_key)
            if registry_key == key or identity == key:
                keys.append(registry_key)
        engines = [_engines.pop(k) for k in keys]
    if not engines:
        logger = logger or _logger
        logger.debug(f"[{normalized or key}] 未发现连点引擎，无需关闭")
        return
    for engine in engines:
        engine.shutdown()
    (logger or _logger).debug(f"[{normalized or key}] 连点引擎已关闭")


def shutdown_all_clickers(logger=None):
    """关闭所有连点引擎（程序/调度器整体停止时调用）。"""
    with _engines_lock:
        engines = list(_engines.values())
        _engines.clear()
    for engine in engines:
        engine.shutdown()


class ClickerSession:
    """一次连点会话（``Clicker.start()`` ~ ``Clicker.stop()``）。

    坐标与"是否仍在连点"由会话自己持有，引擎只负责挑选当前会话并投递点击，
    因此任务侧的 ``update_coordinates`` / ``running`` 语义与旧实现一致。
    """

    __slots__ = (
        "coords", "stop_event", "running", "_coords_lock",
        "session_id", "task_name", "scene_getter", "started_at",
        "started_mono", "batches_ok", "batches_failed",
        "consecutive_failures", "last_ok_mono", "last_error",
        "last_error_at", "last_failure_log_mono",
        "revoked", "revoke_reason", "_begun", "done_event",
        "worker_active", "on_exit", "in_flight", "in_flight_since",
        "last_dispatch_started_mono", "last_dispatch_duration_ms",
        "last_progress_mono", "watchdog_fault", "watchdog_reason",
    )

    def __init__(self):
        self.coords: List[Tuple[int, int]] = []
        self.stop_event = threading.Event()
        self.running = False
        self._coords_lock = threading.Lock()
        self.session_id = 0
        self.task_name = ""
        self.scene_getter = None
        self.started_at = 0.0
        self.started_mono = 0.0
        self.batches_ok = 0
        self.batches_failed = 0
        self.consecutive_failures = 0
        self.last_ok_mono = 0.0
        self.last_error = ""
        self.last_error_at = 0.0
        self.last_failure_log_mono = 0.0
        # 所有权是一次性的：开始后不可再次 begin；revoke 后永不可复活。
        self.revoked = False
        self.revoke_reason = ""
        self._begun = False
        self.done_event = threading.Event()
        self.worker_active = False
        self.on_exit = None
        # 独立监督可见的派发现场：在真正调用 send 前置位、返回/异常后清除。
        self.in_flight = False
        self.in_flight_since = 0.0
        self.last_dispatch_started_mono = 0.0
        self.last_dispatch_duration_ms = 0.0
        self.last_progress_mono = 0.0
        self.watchdog_fault = False
        self.watchdog_reason = ""

    def set_coordinates(self, coords: Sequence[Tuple[int, int]]):
        with self._coords_lock:
            self.coords = [(int(x), int(y)) for x, y in coords]

    def snapshot(self) -> List[Tuple[int, int]]:
        with self._coords_lock:
            return list(self.coords)

    def begin(self, coords: Optional[Sequence[Tuple[int, int]]] = None, *,
              task_name: str = "", scene_getter=None):
        """仅初始化一个全新会话；已开始或已撤销的会话不可重新激活。"""
        if self.revoked:
            raise RuntimeError(
                "已撤销的连点会话不可重新激活（%s）" % (self.revoke_reason or "revoked"))
        if self._begun:
            raise RuntimeError("连点会话只允许 begin 一次；重新连点必须 register 新会话")
        self._begun = True
        now = time.monotonic()
        if coords is not None:
            self.set_coordinates(coords)
        self.stop_event.clear()
        self.running = True
        self.session_id = next(_session_seq)
        self.task_name = str(task_name or "")
        self.scene_getter = scene_getter
        self.started_at = time.time()
        self.started_mono = time.monotonic()
        self.batches_ok = 0
        self.batches_failed = 0
        self.consecutive_failures = 0
        self.last_ok_mono = 0.0
        self.last_error = ""
        self.last_error_at = 0.0
        self.last_failure_log_mono = 0.0
        self.last_dispatch_started_mono = 0.0
        self.last_dispatch_duration_ms = 0.0
        self.last_progress_mono = now
        self.watchdog_fault = False
        self.watchdog_reason = ""

    def stop(self):
        """停止并永久撤销本会话（便利入口；所有权由 engine.unregister 统一收回）。"""
        self.revoke("stopped")

    def revoke(self, reason: str = "revoked") -> None:
        """永久撤销本会话；重复调用幂等，保留第一次原因。"""
        if not self.revoked:
            self.revoked = True
            self.revoke_reason = str(reason or "revoked")
        self.stop_event.set()
        self.running = False

    def note_ok(self, now: Optional[float] = None) -> None:
        """记录一批成功投递。"""
        mono = time.monotonic() if now is None else float(now)
        self.batches_ok += 1
        self.consecutive_failures = 0
        self.last_ok_mono = mono
        self.last_progress_mono = mono

    def note_failure(self, reason: str, *, now: Optional[float] = None) -> bool:
        """记录一批失败；返回本批是否应输出 WARNING（首失败/限频重告警）。"""
        mono = time.monotonic() if now is None else float(now)
        self.batches_failed += 1
        self.consecutive_failures += 1
        self.last_error = str(reason or "unknown")
        self.last_error_at = mono
        should_log = (
            self.consecutive_failures == 1
            or mono - self.last_failure_log_mono >= CLICKER_FAILURE_WARN_INTERVAL
        )
        if should_log:
            self.last_failure_log_mono = mono
        return should_log

    def note_error(self, reason: str, *, now: Optional[float] = None) -> None:
        """记录一次非投递失败的控制异常（探针失败等），不计入批次失败数。"""
        self.last_error = str(reason or "unknown")
        self.last_error_at = time.monotonic() if now is None else float(now)


class ClickEngine:
    """单设备的连点执行体：一条长驻线程 + 多个会话。

    线程生命周期与"连点是否在跑"解耦——引擎只在设备/调度器释放时退出，
    任务反复 start/stop 不再付出线程与设备端服务的启停代价。
    """

    def __init__(self, device, serial: str, logger=None):
        self.device = device
        self.serial = normalize_serial(serial)
        self.identity_key = self.serial
        self.logger = (logger or _logger).getChild("ClickEngine")
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._sessions: List[ClickerSession] = []
        self._current: Optional[ClickerSession] = None
        self._active_session: Optional[ClickerSession] = None
        self._shutdown_event = threading.Event()
        self._watchdog_stop = threading.Event()
        # 当前控制实例的"首次见到"时刻（仅用于记录/诊断；不再据此无条件重建）
        self._control_seen: Optional[object] = None
        self._control_seen_at: float = 0.0
        self._thread = threading.Thread(
            target=self._run, name=f"click-engine-{self.serial}", daemon=True)
        self._thread.start()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            name=f"click-engine-watchdog-{self.serial}", daemon=True)
        self._watchdog_thread.start()

    # ------------------------- 生命周期 -------------------------
    @property
    def alive(self) -> bool:
        return not self._shutdown_event.is_set() and self._thread.is_alive()

    def shutdown(self, timeout: float = 3.0):
        """停止引擎：发出退出信号、失效全部会话并等待线程收尾。"""
        self._shutdown_event.set()
        self._watchdog_stop.set()
        with self._cond:
            self._current = None
            for session in self._sessions:
                self._revoke_locked(session, "engine_shutdown")
            active = self._active_session
            if active is not None:
                self._revoke_locked(active, "engine_shutdown")
            self._sessions.clear()
            self._cond.notify_all()
        # 线程在设备端批量命令执行完（最多一个批次的保持时长）后退出
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            self.logger.warning("连点引擎线程未在超时内退出，将在其自然结束后回收")
        watchdog = getattr(self, "_watchdog_thread", None)
        if watchdog is not None and watchdog.is_alive():
            watchdog.join(timeout=min(max(float(timeout), 0.0), 1.0))

    # ------------------------- 会话管理 -------------------------
    def register(self, coords=None, *, task_name: str = "", scene_getter=None,
                 on_exit=None) -> ClickerSession:
        """注册全新会话并原子接管；此前所有会话立即永久撤销、绝不复活。"""
        with self._cond:
            for old in self._sessions:
                self._revoke_locked(old, "被新会话取代")
            self._sessions.clear()
            session = ClickerSession()
            session.on_exit = on_exit
            if coords is not None:
                # 新对象只 begin 一次；失败也不得把半初始化会话挂成 current。
                session.begin(coords, task_name=task_name,
                              scene_getter=scene_getter)
            self._sessions.append(session)
            self._current = session
            self._cond.notify_all()
        return session

    def unregister(self, session: Optional[ClickerSession],
                   reason: str = "unregistered"):
        """撤销并注销会话；让出 current，但绝不从旧列表扶正任何 owner。"""
        if session is None:
            return
        with self._cond:
            self._revoke_locked(session, reason)
            if session in self._sessions:
                self._sessions.remove(session)
            if self._current is session:
                self._current = None
            self._cond.notify_all()

    def promote(self, session: ClickerSession):
        """旧接口已禁用：每个 start 必须 register 新会话，旧 owner 不可复活。"""
        raise RuntimeError("promote 已禁用：连点会话不可重新激活，请 register 新会话")

    def _revoke_locked(self, session: Optional[ClickerSession], reason: str):
        """在 ``self._lock`` 内永久撤销；仅无 worker 持有时立即记完成。"""
        if session is None:
            return
        session.revoke(reason)
        if not session.worker_active and not session.done_event.is_set():
            session.done_event.set()

    def _is_owner_locked(self, session: Optional[ClickerSession]) -> bool:
        return bool(
            session is not None
            and self._current is session
            and not session.revoked
            and session.running
            and not session.stop_event.is_set()
            and not self._shutdown_event.is_set()
        )

    def owns_session(self, session: Optional[ClickerSession]) -> bool:
        """该会话当前是否仍拥有派发权（只读、不扶正任何旧会话）。"""
        with self._lock:
            return self._is_owner_locked(session)

    def current_session(self) -> Optional[ClickerSession]:
        """返回当前有效 owner；不再从历史列表里 promotion。"""
        with self._lock:
            session = self._current
            return session if self._is_owner_locked(session) else None

    def wait_idle(self, timeout: float) -> bool:
        """等待本引擎的 worker 真正退出当前 ``_run_session``（含抬起触点）。

        用于补足“新会话从未开始、旧会话仍被撤销后在途”的窗口：仅等新会话的
        done_event 可能过早成功，设备上仍有旧会话的在途 send。
        """
        timeout = max(float(timeout), 0.0)
        with self._cond:
            if self._active_session is None:
                return True
            return self._cond.wait_for(
                lambda: self._active_session is None, timeout=timeout)

    # ------------------------- 工作线程 -------------------------
    def _run(self):
        self.logger.debug(f"[{self.serial}] 连点引擎线程已启动（长驻，跨任务复用）")
        try:
            while True:
                with self._cond:
                    while not self._shutdown_event.is_set():
                        candidate = self._current
                        if self._is_owner_locked(candidate):
                            session = candidate
                            session.worker_active = True
                            self._active_session = session
                            break
                        self._cond.wait(timeout=_IDLE_POLL_INTERVAL)
                    if self._shutdown_event.is_set():
                        break
                reason = "worker_exit"
                try:
                    self._run_session(session)
                except Exception as e:
                    self.logger.error(f"连点执行异常: {e}")
                    session.note_error(
                        f"连点执行异常: {type(e).__name__}: {e}")
                    reason = "worker_exception"
                finally:
                    # 只在锁内变更所有权，回调必须在释放引擎锁后调用，避免反向锁序。
                    with self._cond:
                        session.worker_active = False
                        if self._current is session:
                            self._current = None
                        self._revoke_locked(session, reason)
                        if self._active_session is session:
                            self._active_session = None
                        if session in self._sessions:
                            self._sessions.remove(session)
                        session.done_event.set()
                        self._cond.notify_all()
                    callback = getattr(session, "on_exit", None)
                    if callable(callback):
                        try:
                            callback(session)
                        except Exception as e:
                            self.logger.warning("连点会话退出回调失败: %s", e)
        finally:
            self.logger.debug(f"[{self.serial}] 连点引擎线程已退出")

    # ------------------------- 独立进度监督 -------------------------
    def _watchdog_loop(self):
        """独立于 worker 的监督线程：worker 卡在 send 时仍可检查并告警。"""
        while not self._watchdog_stop.wait(CLICKER_WATCHDOG_INTERVAL):
            try:
                self._watchdog_check_once()
            except Exception as e:
                self.logger.warning("连点独立监督检查异常: %s", e)

    def _watchdog_check_once(self) -> bool:
        """检查一次；超阈值则撤销当前会话并输出告警（不自动重建控制）。"""
        now = time.monotonic()
        with self._lock:
            active = self._active_session
            in_flight_age = (
                now - float(getattr(active, "in_flight_since", 0.0) or 0.0)
                if active is not None and getattr(active, "in_flight", False)
                else 0.0)
            current = self._current
            no_progress_age = (
                now - float(getattr(current, "last_progress_mono", 0.0) or 0.0)
                if self._is_owner_locked(current) else 0.0)
            fault_session = None
            reason = ""
            if (active is not None and in_flight_age
                    >= CLICKER_IN_FLIGHT_TIMEOUT_SECONDS
                    and not getattr(active, "watchdog_fault", False)):
                fault_session = active
                reason = "in_flight_timeout"
            elif (self._is_owner_locked(current)
                  and no_progress_age >= CLICKER_PROGRESS_TIMEOUT_SECONDS
                  and not getattr(current, "watchdog_fault", False)):
                fault_session = current
                reason = "no_progress_timeout"
            if fault_session is None:
                return False
            fault_session.watchdog_fault = True
            fault_session.watchdog_reason = reason
            fault_session.note_error(f"独立监督超时: {reason}")
            if self._current is fault_session:
                self._current = None
            self._revoke_locked(fault_session, f"watchdog:{reason}")
            self._cond.notify_all()
        # 不在监督路径里尝试重建/关闭控制：worker 可能仍持有 _core_lock。
        # 撤销 owner 保证恢复后不会再派发；是否还能自动恢复交由上层诊断。
        data = self._telemetry_snapshot(
            fault_session, event="watchdog", probe_control=False)
        data["watchdog_reason"] = reason
        data["isolation"] = "session_revoked_no_auto_rebuild"
        self.logger.warning(
            "连点监督发现长时间无进度/发送阻塞：已撤销会话并告警，"
            "未自动重建控制（worker 可能仍阻塞） | %s",
            json.dumps(data, ensure_ascii=False, sort_keys=True))
        return True

    def _run_session(self, session: ClickerSession):
        """把某个会话的坐标持续连点到会话停止为止。"""
        if not self.owns_session(session):
            return
        control = self._resolve_control()
        if control is None:
            self.logger.error("MiniTouch 实例未就绪，无法启动多点连点")
            session.note_error("会话启动时控制实例未就绪")
            session.running = False
            return
        self._note_control(control)
        # 会话启动先探测一次；闲置很久后第一下点击前发现坏连接，立即重建。
        if not self._probe_control(control):
            if not self.owns_session(session):
                return
            self._recover_control(control, "会话启动健康探测失败")
            if not self.owns_session(session):
                return
            control = self._resolve_control()
            if control is None:
                self.logger.error("MiniTouch 重建后仍不可用，结束本次连点")
                session.note_error("会话启动重建后控制实例仍不可用")
                session.running = False
                return
            if not self._probe_control(control):
                self.logger.error("MiniTouch 重建后健康探测仍失败，结束本次连点")
                session.note_error("会话启动重建后健康探测仍失败")
                session.running = False
                return
        if not self.owns_session(session):
            return
        self.logger.debug(f"MiniTouch 多点连点开始，坐标数量: {len(session.snapshot())}")
        self._log_telemetry(session, "session_start")
        try:
            self._click_loop(session, control)
        finally:
            # 无条件尝试抬起：实例可能已被 release/替换（ready=False），旧实现会
            # 直接跳过这一步，触点就永久留在设备端（v0.17.46 修复）
            try:
                active = self._resolve_control() or control
                if hasattr(active, "up_all_contacts"):
                    if not active.up_all_contacts():
                        self.logger.warning(
                            "抬起全部触点未成功，设备端可能残留按下中的触点；"
                            "若出现「一次点击触发多个坐标」的异常，请重启模拟器后再反馈")
            except Exception as e:
                self.logger.warning(f"抬起所有触点失败: {e}")
            self._log_telemetry(session, "session_end")
            self.logger.debug("本次连点会话结束")

    def _click_loop(self, session: ClickerSession, control):
        """批量投递点击周期的主循环。

        一个批次 = ``cycles`` 个点击周期拼成的单条命令流（一次 ``send``），
        批次内由设备端顺序执行；``cycles`` 由显式 ``w`` 总等待反推不超预算，
        主机按批次起点保持间隔（至少目标预算／一个完整周期）。
        """
        interval = _resolve_tap_interval_seconds()
        interval_ms = max(0, int(round(interval * 1000)))
        # 周期数按设备端实际显式等待反推：N*hold + (N-1)*interval <= 目标预算。
        # 不再用 round(target / interval)（快速间隔会把一批放大成数秒工作量）。
        cycles = _select_batch_cycles(interval_ms)
        batch_wait_ms = _batch_explicit_wait_ms(cycles, interval_ms)
        # 主机批次间隔至少为 BATCH_TARGET，也不短于一个完整周期（慢间隔时
        # 避免单周期批次绕开用户设置）。不能用 cycles*interval：50ms 时该值
        # 只有 200ms，而设备显式等待已达 470ms。
        batch_span_seconds = max(
            _BATCH_TARGET_SECONDS, (_TAP_HOLD_MS / 1000.0) + interval)
        expected_control = control
        last_refresh = time.perf_counter()
        last_tap_start = time.perf_counter()
        self.logger.debug(
            f"连点参数：周期 {interval * 1000:.0f}ms（保持 {_TAP_HOLD_MS}ms），"
            f"每批 {cycles} 个周期，设备显式等待约 {batch_wait_ms}ms，"
            f"主机批次间隔约 {batch_span_seconds * 1000:.0f}ms")

        next_health_at = time.perf_counter() + HEALTH_CHECK_INTERVAL
        next_telemetry_at = time.perf_counter() + CLICKER_TELEMETRY_INTERVAL
        while self.owns_session(session):
            control, last_refresh, tapped = self._tap_once(
                session, expected_control, last_refresh, cycles, interval_ms)
            expected_control = control
            if not self.owns_session(session):
                break

            # 30s 健康巡检：只探测，不再按 180s 无条件重建；点击失败仍由
            # tap_command_batch 立即触发重连，不等待巡检周期。
            now = time.perf_counter()
            if now >= next_telemetry_at:
                next_telemetry_at = now + CLICKER_TELEMETRY_INTERVAL
                self._log_telemetry(session, "heartbeat")
            if now >= next_health_at and self.owns_session(session):
                next_health_at = now + HEALTH_CHECK_INTERVAL
                if not self._probe_control(control):
                    if not self.owns_session(session):
                        break
                    self.logger.warning("MiniTouch 30s 健康巡检失败，重建服务")
                    session.note_error("30s健康巡检失败，重建控制实例")
                    self._recover_control(control, "30s 健康巡检失败")
                    if not self.owns_session(session):
                        break
                    control = self._resolve_control()
                    if control is None:
                        self.logger.error(
                            "MiniTouch 健康巡检重建后仍不可用，结束本次连点")
                        session.note_error("健康巡检重建后控制实例仍不可用")
                        session.running = False
                        break
                    if not self._probe_control(control):
                        self.logger.error(
                            "MiniTouch 健康巡检重建后健康探测仍失败，结束本次连点")
                        session.note_error("健康巡检重建后健康探测仍失败")
                        session.running = False
                        break
                    expected_control = control
                    last_refresh = time.perf_counter()

            if not tapped:
                self._sleep_interruptible(0.1, session)
                continue
            # 主机按批次起点计间隔；send 自身耗时从余量中扣除。
            remaining = batch_span_seconds - (time.perf_counter() - last_tap_start)
            if remaining > 0:
                self._sleep_interruptible(remaining, session)
            last_tap_start = time.perf_counter()

    def _tap_once(self, session: ClickerSession, control, last_refresh: float,
                  cycles: int, interval_ms: int):
        """投递一个批次。返回 ``(control, last_refresh, 是否已投递)``。"""
        if not self.owns_session(session):
            return control, last_refresh, False
        active = self._resolve_control()
        if active is None:
            if not self.owns_session(session):
                return control, last_refresh, False
            self._note_failure(session, "MiniTouch 实例已失效/未就绪，结束多点连点")
            session.running = False
            return control, last_refresh, False
        if active is not control:
            # 控制实例被替换（连点刷新 / 模式切换）：按新实例继续
            self._note_control(active)
            control = active
            last_refresh = time.perf_counter()

        if not (hasattr(control, "tap_command_batch") and hasattr(control, "convert_point")):
            # 防御：控制实例可能被替换为非 MiniTouch（如历史遗留 U2），
            # 其不具备批量提交/坐标转换能力，直接调用会抛 AttributeError 刷屏
            self._note_failure(
                session,
                f"当前控制实例({type(control).__name__})不支持多点连点批量提交，结束连点",
                level=logging.ERROR)
            session.running = False
            return control, last_refresh, False

        points = self._prepare_points(control, session)
        if not points:
            if not self.owns_session(session):
                return control, last_refresh, False
            self._note_failure(session, "坐标列表为空，暂停连点等待新坐标")
            self._sleep_interruptible(0.1, session)
            return control, last_refresh, False

        command, _device_wait_ms = touch_batch.build_tap_batch(
            points, pressure=100, hold_ms=_TAP_HOLD_MS,
            cycles=cycles, interval_ms=interval_ms)
        # 真正进入 send 前在引擎锁内再次校验 owner 并登记 in-flight：
        # stop 要么在此之前撤销（本次不发送），要么之后到达（计入在途，等待其退出）。
        if not self._begin_dispatch(session):
            return control, last_refresh, False
        ok = False
        send_error = None
        try:
            ok = control.tap_command_batch(session.snapshot(), command)
        except Exception as e:
            send_error = e
        finally:
            self._finish_dispatch(session)
        if send_error is not None:
            self._note_failure(
                session,
                f"MiniTouch 多点点击失败: {type(send_error).__name__}: {send_error}",
                level=logging.ERROR)
            self._sleep_interruptible(0.1, session)
            return control, last_refresh, False
        if not ok:
            # 连接断开（tap_command_batch 内部已尝试重建），下一轮按新实例继续
            self._note_failure(
                session, "tap_command_batch 返回 False（控制未就绪或连接断开）")
            return control, last_refresh, False
        session.note_ok()
        return control, last_refresh, True

    def _begin_dispatch(self, session: ClickerSession) -> bool:
        """原子登记在途派发；返回 False 表示已失去所有权，不得再调用 send。"""
        with self._lock:
            if not self._is_owner_locked(session):
                return False
            now = time.monotonic()
            session.in_flight = True
            session.in_flight_since = now
            session.last_dispatch_started_mono = now
            return True

    def _finish_dispatch(self, session: ClickerSession) -> None:
        """send 正常返回或异常后都清除 in-flight，唤醒停止等待者。"""
        with self._cond:
            now = time.monotonic()
            if session.in_flight and session.in_flight_since:
                session.last_dispatch_duration_ms = int(
                    max(0.0, now - session.in_flight_since) * 1000)
            session.in_flight = False
            session.in_flight_since = 0.0
            self._cond.notify_all()

    def _note_failure(self, session: ClickerSession, reason: str, *,
                      level: int = logging.WARNING) -> bool:
        """累计失败并限频告警：首批/状态变化必报，持续失败每 30s 汇总一次。"""
        should_log = session.note_failure(reason)
        if should_log:
            data = self._telemetry_snapshot(session, event="batch_failure")
            data["reason"] = str(reason)
            message = "连点投递失败 | %s" % json.dumps(
                data, ensure_ascii=False, sort_keys=True)
            if int(level) >= int(logging.ERROR):
                self.logger.error(message)
            else:
                self.logger.warning(message)
        return should_log

    def _telemetry_snapshot(self, session: ClickerSession, *,
                            event: str = "heartbeat",
                            probe_control: bool = True) -> dict:
        scene = ""
        getter = getattr(session, "scene_getter", None)
        if callable(getter):
            try:
                scene = str(getter() or "")
            except Exception as e:
                scene = f"<读取失败:{type(e).__name__}:{e}>"
        now = time.monotonic()
        control = None
        if probe_control:
            try:
                control = self._resolve_control()
            except Exception:
                control = None
        started = float(getattr(session, "started_mono", 0.0) or 0.0)
        last_ok = float(getattr(session, "last_ok_mono", 0.0) or 0.0)
        last_progress = float(getattr(session, "last_progress_mono", 0.0) or 0.0)
        in_flight_since = float(getattr(session, "in_flight_since", 0.0) or 0.0)
        return {
            "event": event,
            "session_id": int(getattr(session, "session_id", 0) or 0),
            "generation": int(getattr(session, "session_id", 0) or 0),
            "task": str(getattr(session, "task_name", "") or ""),
            "scene": scene,
            "serial": str(getattr(self, "serial", "") or ""),
            "session_running": bool(session.running),
            "session_revoked": bool(getattr(session, "revoked", False)),
            "owner": bool(self.owns_session(session)),
            "engine_alive": bool(self.alive),
            "control_ready": ((bool(getattr(control, "ready", False))
                               if probe_control else None)),
            "elapsed_ms": (int((now - started) * 1000) if started else 0),
            "batches_ok": int(getattr(session, "batches_ok", 0) or 0),
            "batches_failed": int(getattr(session, "batches_failed", 0) or 0),
            "consecutive_failures": int(
                getattr(session, "consecutive_failures", 0) or 0),
            "in_flight": bool(getattr(session, "in_flight", False)),
            "in_flight_ms": (
                int(max(0.0, now - in_flight_since) * 1000)
                if in_flight_since else 0),
            "last_dispatch_duration_ms": int(
                getattr(session, "last_dispatch_duration_ms", 0) or 0),
            "last_progress_age_ms": (
                int(max(0.0, now - last_progress) * 1000)
                if last_progress else None),
            "last_ok_age_ms": (
                int(max(0.0, now - last_ok) * 1000) if last_ok else None),
            "watchdog_fault": bool(getattr(session, "watchdog_fault", False)),
            "watchdog_reason": str(getattr(session, "watchdog_reason", "") or ""),
            "last_error": str(getattr(session, "last_error", "") or ""),
            "coords": [list(p) for p in session.snapshot()],
        }

    def _log_telemetry(self, session: ClickerSession, event: str) -> None:
        """输出一条限频的连点现场摘要（启动/结束总是保留）。"""
        try:
            data = self._telemetry_snapshot(session, event=event)
            self.logger.info("连点遥测 | %s", json.dumps(
                data, ensure_ascii=False, sort_keys=True))
        except Exception as e:
            self.logger.debug("输出连点遥测失败（忽略，不影响点击）: %s", e)

    def _prepare_points(self, control, session: ClickerSession) -> List[List[int]]:
        """取当前坐标 → 正则化 → 旋转转换 → 按最大触点数裁剪。"""
        raw = session.snapshot()
        if not raw:
            return []
        device = self.device
        if device is None:
            return []
        converted: List[List[int]] = []
        for x, y in raw:
            try:
                rx, ry = device.regularize_coordinate(x, y)
                cx, cy = control.convert_point(rx, ry)
            except Exception as e:
                self.logger.debug(f"坐标转换失败({x},{y})，跳过: {e}")
                continue
            converted.append([int(cx), int(cy)])
        if not converted:
            return []
        return converted[:max(1, int(getattr(control, "max_contacts", 1) or 1))]

    def _resolve_control(self):
        """取当前可用的 MiniTouch 控制实例（未就绪返回 None）。"""
        device = self.device
        if device is None:
            return None
        manager = getattr(device, "control_manager", None)
        if manager is None:
            return None
        control = manager.get_current_control()
        if control is None or not getattr(control, "ready", False):
            return None
        return control

    def _probe_control(self, control) -> bool:
        """轻量健康探测：优先用 MiniTouch.probe_alive()，旧替身回退 ready。"""
        if control is None:
            return False
        probe = getattr(control, "probe_alive", None)
        if callable(probe):
            try:
                return bool(probe())
            except Exception as e:
                self.logger.debug("MiniTouch 健康探测异常: %s", e)
                return False
        return bool(getattr(control, "ready", False))

    def _recover_control(self, control, reason: str) -> bool:
        """健康探测失败后重建 minitouch（仅异常时调用；不再按 180s 无条件重建）。

        沿用旧的刷新顺序铁律（v0.17.49）：**先抬起并释放旧实例，再新建**，否则
        旧实例释放会把新实例刚启动的设备端进程一起杀掉，之后每点一次就重连一次。
        """
        if control is None:
            return False
        self._note_control(control)
        manager = getattr(self.device, "control_manager", None)
        if manager is None:
            return False
        self.logger.warning("%s，重建控制实例...", reason)
        lifted = True
        if hasattr(control, "up_all_contacts"):
            try:
                lifted = bool(control.up_all_contacts())
            except Exception as e:
                lifted = False
                self.logger.warning(f"重建前抬起触点失败: {e}")
        else:
            lifted = False
        # 用 detach 而不是 release：release 会 pkill 设备端 minitouch，而紧接着新建的
        # 实例自己也会 kill+start；我们那条 kill 在 adb 忙时会晚几秒落地，把新进程打死
        # （现场"重建后第一下能点、几秒后再点断线"的根因）。没有 detach 的旧实现才退回 release。
        detach = getattr(control, "detach", None)
        try:
            if callable(detach):
                detach()
            else:
                control.release()
        except Exception as e:
            self.logger.warning(f"解绑旧 MiniTouch 实例失败: {e}")

        new_control = manager.create_control_instance()
        if new_control is None:
            self.logger.warning("MiniTouch 重建失败（旧实例已释放），等待调度器重启")
            self._control_seen = None
        else:
            manager.replace_current_control(new_control)
            self._note_control(new_control)

        if not lifted:
            if not touch_residue.clean_stale_contacts(
                    self.serial, logger=self.logger,
                    reason="MiniTouch 健康巡检前抬起失败",
                    config=getattr(self.device, "config", None)):
                self.logger.warning(
                    "重建前抬起触点失败且兜底清理未成功，设备端可能残留按下中的触点")
        return True

    def _note_control(self, control):
        """记录"当前控制实例首次被本引擎见到"的时刻。

        实例被替换（刷新/模式切换/调度器重建）时重置计时，避免对刚建好的实例
        立刻再触发一次重建。
        """
        if control is self._control_seen:
            return
        self._control_seen = control
        self._control_seen_at = time.perf_counter()

    def _sleep_interruptible(self, seconds: float,
                             session: Optional[ClickerSession] = None):
        """可被停止／所有权丢失打断的休眠。"""
        remaining = max(0.0, float(seconds))
        while remaining > 0:
            if self._shutdown_event.is_set():
                return
            if session is not None:
                if not self.owns_session(session):
                    return
            else:
                current = self.current_session()
                if current is None or current.stop_event.is_set():
                    return
            step = min(_STOP_POLL_INTERVAL, remaining)
            time.sleep(step)
            remaining -= step
