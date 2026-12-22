# -*- coding: utf-8 -*-
"""OCR 子进程客户端（F 项）：把推理搬进 ocr_worker，主进程只留"发图 + 收结果"。

## 为什么
DML 的 device / D3D12 堆绑在进程上，进程内无论怎么 destroy 都只回 5MB（实测）。
把推理放进子进程后，**杀掉 worker 就等于把 OCR 的 300MB 全还回去**（CPU/DML 都有效）。
实测 IPC 开销只有 6~10ms（1600x900 一帧），远小于 OCR 本身的 25~250ms。

## 关键行为
1. **接口同签名**：ocr(image, box, image_size, raw_json) 与 OnnxOcr.ocr 一致，
   Recognizer 里只换"取引擎"那一行；
2. **隔离策略（9A）**：auto/on 始终使用隔离子进程；仅显式 off 走进程内引擎；
   子进程不可用时返回带原因的明确错误，**不再回落父进程 DML**；
3. **S2 熔断**：连续 3 次启动失败即熔断，熔断期间快速报错（不创建进程内引擎）；
4. **调用超时**：首次业务调用有独立预算（默认 30s，覆盖已知 8~9s 首帧），
   正常后续调用守 10s；超时分类报错，不进入无限重启循环；
5. **日志回流**：worker 的日志随响应回传，用同名 logger 重放（任务日志不缺行）。

## 开关
[助手设置] OCR子进程 = auto|on|off（默认 auto）：
- auto：使用隔离子进程（推荐；与 on 相同，不再按低内存模式切换）；
- on：强制隔离子进程；
- off：显式使用进程内引擎（唯一允许在父进程建 OCR 引擎的配置）。
"""
from __future__ import annotations

import enum

import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import xuan_process as xp

logger = logging.getLogger("ocr_worker_client")

SETTING_SECTION = "助手设置"
SETTING_KEY = "OCR子进程"
SWITCH_TTL_SECONDS = 5.0
START_TIMEOUT = 30.0          # 冷启动含模型加载（实测 0.64s，留足余量）
CALL_TIMEOUT = 10.0           # 单次推理上限（< watchdog 阈值）
FIRST_CALL_TIMEOUT = 30.0     # 首次业务调用预算（覆盖 DML 首帧 8~9s + 余量）
ROTATE_GRACE_SECONDS = 15.0   # 设置轮换等待在途调用自然完成的上限
ROTATE_WAIT_TIMEOUT = 40.0    # 轮换期间新请求排队上限（可取消）
MAX_START_FAILURES = 3        # S2：连续 3 次启动失败即熔断
#: worker 空闲多久后自动停止释放内存（秒）。默认 180s：任务间短暂停顿不会重启，
#: 长时间等待/空闲时回收约 260MB；可用 XUAN_OCR_WORKER_IDLE_SECONDS 覆盖（测试用）。
try:
    IDLE_STOP_SECONDS = max(10.0, float(
        os.environ.get("XUAN_OCR_WORKER_IDLE_SECONDS", "180")))
except (TypeError, ValueError):
    IDLE_STOP_SECONDS = 180.0
#: 有调度器在跑时延长空闲阈值：任务 OCR 往往隔几分钟一次，180s 会导致
#: “空闲退出→下一次 OCR 又启动”的频繁抖动；调度器停止后仍按 180s/释放流程回收。
try:
    ACTIVE_SCHEDULER_IDLE_STOP_SECONDS = max(
        IDLE_STOP_SECONDS,
        float(os.environ.get("XUAN_OCR_WORKER_ACTIVE_IDLE_SECONDS", "900")))
except (TypeError, ValueError):
    ACTIVE_SCHEDULER_IDLE_STOP_SECONDS = max(IDLE_STOP_SECONDS, 900.0)
IDLE_CHECK_INTERVAL = 15.0


class OcrWorkerState(enum.Enum):
    """OCR 子进程生命周期（唯一状态值；对外仍以字符串 state 兼容）。"""

    OFF = "off"
    STARTING = "starting"
    ALIVE = "alive"
    RESTARTING = "restarting"
    CIRCUIT_OPEN = "circuit_open"
WORKER_STDERR_FILE = "ocr_worker.stderr.log"

_switch_cache: Tuple[float, str] = (0.0, "auto")
_switch_lock = threading.Lock()
_rotation_lock = threading.Lock()

_rename_lock = threading.Lock()
_rename_state: Dict[str, Optional[str]] = {"value": None, "checked": None}


def _read_switch() -> str:
    """读开关（5s 缓存；读失败按 auto）。"""
    global _switch_cache
    now = time.time()
    with _switch_lock:
        ts, value = _switch_cache
        if now - ts < SWITCH_TTL_SECONDS:
            return value
    try:
        from backend.core.settings_store import SettingsService
        raw = SettingsService().get(SETTING_SECTION, SETTING_KEY) or "auto"
    except Exception as e:
        logger.debug("读取 OCR子进程 开关失败（按 auto）: %s", e)
        raw = "auto"
    text = str(raw).strip().lower()
    value = text if text in ("auto", "on", "off") else "auto"
    with _switch_lock:
        _switch_cache = (now, value)
    return value


def _reset_switch_cache() -> None:
    global _switch_cache
    with _switch_lock:
        _switch_cache = (0.0, "auto")


class OcrWorkerError(RuntimeError):
    """auto/on 子进程不可用/超时/轮换中止时的明确错误（不回落进程内引擎）。"""


def _renamed_exe() -> Optional[str]:
    """复制解释器为 ocr_worker.exe（任务管理器可辨认）；不可用/自检失败时返回 None。

    复制源用 **sys._base_executable**（venv 场景下是真正的解释器，而不是 5MB 启动垫片），
    目标目录用 **sys.executable 所在目录**（venv 的 Scripts）——
    这样副本既能找到 pyvenv.cfg（获得 venv 的 site-packages），也只有一个进程；
    打包环境下两者同目录（_internal/venv），副本与 python3xx.dll 同目录，同样成立。
    """
    key = "value"
    with _rename_lock:
        if _rename_state.get("checked"):
            return _rename_state.get(key)
        _rename_state["checked"] = True
        if os.environ.get("XUAN_OCR_WORKER_NO_RENAME"):
            logger.debug("已禁用 worker 改名（测试环境变量）")
            return None
        try:
            src = Path(getattr(sys, "_base_executable", None) or sys.executable)
            target_dir = Path(sys.executable).parent
            dst = target_dir / "ocr_worker.exe"
            if not dst.exists():
                if not os.access(str(target_dir), os.W_OK):
                    logger.info("解释器目录不可写，跳过 ocr_worker.exe 复制（回落 sys.executable）")
                    return None
                shutil.copy2(str(src), str(dst))
                logger.info("已创建 worker 可执行副本: %s", dst)
            probe = xp.run_hidden([str(dst), "-c", "print('ok')"],
                                  capture_output=True, timeout=20)
            if probe.returncode != 0 or b"ok" not in (probe.stdout or b""):
                logger.warning("ocr_worker.exe 自检失败（code=%s），回落 sys.executable",
                               probe.returncode)
                return None
            _rename_state[key] = str(dst)
            return str(dst)
        except Exception as e:
            logger.warning("创建 ocr_worker.exe 失败（回落 sys.executable）: %s", e)
            return None


class _WorkerDown(RuntimeError):
    """worker 不可用（崩溃/超时/连接断）：调用方应重启并重试。"""


class OcrWorkerClient:
    """OCR 子进程客户端（进程内单例，线程安全）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # 门锁独立于 OCR 调用锁：在途调用执行期间仍可标记 rotating 并让新请求排队；
        # 若复用 self._lock，轮换连 begin_rotation 都拿不到锁，无法阻止新请求。
        self._gate_lock = threading.RLock()
        self._state_cv = threading.Condition(self._gate_lock)
        self._proc: Optional[subprocess.Popen] = None
        self._conn = None
        self._state_enum = OcrWorkerState.OFF
        self._start_failures = 0
        self._circuit = False
        self._last_error = ""
        self._pid = 0
        self._stderr_path = ""
        self._last_activity = 0.0
        self._idle_thread: Optional[threading.Thread] = None
        self._first_call_pending = True
        self._active_call_timeout = CALL_TIMEOUT
        # M-30 设置轮换协调：在途调用计数 + 轮换门（新请求排队）
        self._inflight = 0
        self._rotating = False
        self._rotation_epoch = 0
        self._rotation_error = ""
        self._rotation_error_epoch = 0
        self._rotation_aborted_epoch = 0
        self._rotation_abort_reason = ""
        self._aborted_epochs: set[int] = set()
        self._starting_proc: Optional[subprocess.Popen] = None

    # ---------------- 对外 ----------------

    def ocr(self, image, box=None, image_size=(1600, 900), raw_json: bool = False) -> Any:
        """与 OnnxOcr.ocr 同签名；auto/on 仅走隔离子进程，失败明确报错。"""
        call_epoch = self._enter_ocr_call()
        try:
            with self._lock:
                self._last_activity = time.monotonic()
                # 轮换排队结束后才读取新设置（不在轮换期间访问旧配置/旧引擎）
                switch = _read_switch()
                if switch == "off":
                    return self._in_process().ocr(
                        image, box, image_size, raw_json=raw_json)
                if self._circuit:
                    raise OcrWorkerError(
                        f"OCR 子进程不可用（已熔断，OCR子进程={switch}）："
                        f"{self._last_error or '连续启动失败'}")
                last_exc: Optional[BaseException] = None
                for attempt in range(2):        # 崩溃时重启后重试 1 次；不回落进程内
                    try:
                        if not self._ensure_started_locked(switch, reason="ocr"):
                            last_exc = OcrWorkerError(
                                f"OCR 子进程启动失败：{self._last_error or '未知原因'}")
                            break
                        if (self._rotation_aborted_epoch
                                and any(call_epoch < aborted
                                        for aborted in self._aborted_epochs)):
                            self._teardown_locked(wait=0.2, graceful=False)
                            raise OcrWorkerError(
                                "OCR 设置轮换中止在途调用："
                                f"{self._rotation_abort_reason or '超时'}")
                        self._active_call_timeout = (
                            FIRST_CALL_TIMEOUT if self._first_call_pending
                            else CALL_TIMEOUT)
                        result = self._call_locked(
                            image, box, image_size, raw_json)
                        if (self._rotation_aborted_epoch
                                and any(call_epoch < aborted
                                        for aborted in self._aborted_epochs)):
                            raise OcrWorkerError(
                                "OCR 设置轮换中止在途调用："
                                f"{self._rotation_abort_reason or '超时'}")
                        self._first_call_pending = False
                        self._start_failures = 0      # 一次成功即证明 worker 健康
                        return result
                    except _WorkerDown as e:
                        last_exc = e
                        self._last_error = str(e)
                        logger.warning("OCR 子进程不可用（第 %d 次）: %s",
                                       attempt + 1, e)
                        if (self._rotation_aborted_epoch
                                and any(call_epoch < aborted
                                        for aborted in self._aborted_epochs)):
                            self._teardown_locked(wait=0.2, graceful=False)
                            raise OcrWorkerError(
                                "OCR 设置轮换中止在途调用："
                                f"{self._rotation_abort_reason or e}") from e
                        if "推理超时" in str(e):
                            self._teardown_locked(wait=0.2, graceful=True)
                            raise OcrWorkerError(
                                f"OCR 子进程{self._last_error}") from e
                        self._teardown_locked()
                        if attempt == 0:
                            continue
                        break
                    except OcrWorkerError:
                        raise
                raise OcrWorkerError(
                    f"OCR 子进程不可用（OCR子进程={switch}）："
                    f"{self._last_error or last_exc or '未知原因'}")
        finally:
            self._leave_ocr_call()

    def ensure_started(self, warm_frame: bool = True) -> bool:
        """预热：确保 worker 已启动，并（可选）跑一帧极小图把首帧成本也吃掉。

        供"启动调度器时后台预热"使用：CPU 模式冷启动 0.6~3.4s，
        **DML 模式首帧可达 8~9s**（设备/会话初始化）——都藏到第一个任务之前。
        """
        with self._lock:
            self._last_activity = time.monotonic()
            switch = _read_switch()
            if switch == "off" or self._circuit:
                return False
            try:
                started = bool(self._ensure_started_locked(switch, reason="prewarm"))
            except Exception as e:      # 预热绝不抛给调用方
                logger.debug("预热 OCR 子进程失败（忽略）: %s", e)
                return False
            # P6.1：worker 在握手前已完成模型加载+warm；ensure_started 只需等握手，
            # 不再由客户端重复发一帧（避免慢首帧在握手后再次触发超时）。
            return started

    def shutdown(self, wait: float = 3.0) -> bool:
        """停止 worker（释放常驻内存）。返回是否真的停掉了进程。"""
        with self._lock:
            return self._teardown_locked(wait=wait, graceful=True)

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {"state": self.state, "pid": self._pid,
                    "circuit": self._circuit, "start_failures": self._start_failures,
                    "last_error": self._last_error}

    @property
    def state_enum(self) -> OcrWorkerState:
        return self._state_enum

    @property
    def state(self) -> str:
        return self._state_enum.value

    # ---------------- M-30 轮换门 / 在途计数 ----------------

    def _enter_ocr_call(self) -> int:
        """进入 OCR 调用：轮换期间排队（带超时），结束后才读新配置。"""
        with self._state_cv:
            waited = False
            epoch = self._rotation_epoch
            if self._rotating:
                waited = True
                deadline = time.monotonic() + ROTATE_WAIT_TIMEOUT
                while self._rotating:
                    remain = deadline - time.monotonic()
                    if remain <= 0:
                        raise OcrWorkerError(
                            "OCR 设置在轮换中，等待可用引擎超时，请重试")
                    self._state_cv.wait(min(remain, 0.1))
                if (waited and self._rotation_error
                        and self._rotation_error_epoch == epoch):
                    raise OcrWorkerError(
                        f"OCR 设置轮换失败：{self._rotation_error}")
            self._inflight += 1
            return self._rotation_epoch

    def _leave_ocr_call(self) -> None:
        with self._state_cv:
            if self._inflight > 0:
                self._inflight -= 1
            self._state_cv.notify_all()

    def _begin_rotation(self) -> int:
        with self._state_cv:
            self._rotation_epoch += 1
            self._rotating = True
            self._rotation_error = ""
            self._rotation_aborted_epoch = 0
            self._rotation_abort_reason = ""
            self._state_cv.notify_all()
            return self._rotation_epoch

    def _wait_inflight_rotation(self, timeout: float) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._state_cv:
            while self._inflight > 0:
                remain = deadline - time.monotonic()
                if remain <= 0:
                    return False
                self._state_cv.wait(min(remain, 0.1))
            return True

    def _mark_rotation_abort(self, epoch: int, reason: str) -> None:
        with self._state_cv:
            self._rotation_aborted_epoch = int(epoch)
            self._aborted_epochs.add(int(epoch))
            self._rotation_abort_reason = str(reason or "")

    def _finish_rotation(self, epoch: int, error: str = "") -> None:
        with self._state_cv:
            self._rotation_error = str(error or "")
            self._rotation_error_epoch = int(epoch)
            self._rotating = False
            self._state_cv.notify_all()

    def _reset_after_settings(self) -> None:
        """设置轮换后清掉客户端旧错误/熔断/首帧标记，worker 下次启动读新设置。"""
        self._last_error = ""
        self._start_failures = 0
        self._circuit = False
        self._first_call_pending = True
        self._active_call_timeout = CALL_TIMEOUT
        self._state_enum = OcrWorkerState.OFF
        try:
            from backend.runtime import runtime_stats
            runtime_stats.note_worker(self.state)
        except Exception:
            pass

    def _rotate_for_settings(self, reason: str = "settings") -> bool:
        """单客户端设置轮换：等 in-flight → 停旧 worker → reset 父引擎/缓存 → 新 worker。"""
        epoch = self._begin_rotation()
        error = ""
        try:
            finished = self._wait_inflight_rotation(ROTATE_GRACE_SECONDS)
            if not finished:
                error = (f"等待在途 OCR 调用完成超时（{ROTATE_GRACE_SECONDS:.0f}s），"
                         "已强制终止旧 worker")
                self._mark_rotation_abort(epoch, error)
            wait = 0.2 if not finished else 3.0
            try:
                self._teardown_locked(wait=wait, graceful=True)
            except Exception as e:
                if not error:
                    error = f"停止旧 OCR 子进程失败: {e}"
            # reset 父进程共享引擎（清除旧设备选择；off/on 都不允许双引擎并存）
            try:
                from backend.core.legacy.OnnxOcr import reset_shared_onnx_ocr
                reset_shared_onnx_ocr()
            except Exception as e:
                logger.warning("轮换重置进程内 OCR 引擎失败: %s", e)
                if not error:
                    error = f"重置进程内 OCR 引擎失败: {e}"
            try:
                from backend.runtime import gpu_adapters as _gpu
                _gpu.clear_cache()
            except Exception as e:
                logger.debug("轮换清理 GPU 探测缓存失败（忽略）: %s", e)
            _reset_switch_cache()
            self._reset_after_settings()
            if not error:
                switch = _read_switch()
                if switch in ("auto", "on"):
                    try:
                        started = bool(self.ensure_started(warm_frame=False))
                    except Exception as e:
                        started = False
                        self._last_error = f"{type(e).__name__}: {e}"
                    if not started:
                        error = (f"新 OCR 子进程启动失败："
                                 f"{self._last_error or '未知原因'}")
                else:
                    # off：停止 worker 并清旧引擎后，用新设置进程内重建；
                    # 建引擎失败必须让轮换返回 False（排队请求收到明确错误）。
                    try:
                        from backend.core.legacy.OnnxOcr import get_shared_onnx_ocr
                        built_inproc = get_shared_onnx_ocr()
                        if built_inproc is None:
                            error = "进程内 OCR 引擎重建返回空"
                    except Exception as e:
                        logger.error("轮换后重建进程内 OCR 引擎失败: %s", e,
                                     exc_info=True)
                        error = f"重建进程内 OCR 引擎失败: {type(e).__name__}: {e}"
            logger.info("OCR 设置轮换完成（reason=%s, ok=%s, error=%s）",
                        reason, not error, error or "-")
            return not bool(error)
        finally:
            # 即使步骤异常也要释放排队门，避免新请求无限等待
            self._finish_rotation(epoch, error or "")

    def apply_settings(self, reason: str = "settings") -> bool:
        """供设置 API/重建 endpoint 调用：串行化轮换，返回真实成功/失败。"""
        with _rotation_lock:
            return self._rotate_for_settings(reason)

    # ---------------- 启动/连接 ----------------

    def _candidate_cmds(self) -> List[str]:
        """候选解释器（副本 exe 优先）。真正的 argv 由 worker_launch 统一拼装。"""
        cmds: List[str] = []
        exe = _renamed_exe()
        if exe:
            cmds.append(exe)
        cmds.append(sys.executable)
        return cmds

    def _ensure_started_locked(self, switch: str, reason: str = "ocr") -> bool:
        if self._proc is not None and self._proc.poll() is None and self._conn is not None:
            return True
        self._teardown_locked()
        import secrets
        authkey = secrets.token_hex(16)
        from backend.runtime.app_paths import app_root
        root = str(app_root())
        stderr_target = None
        try:
            from backend.runtime.log_paths import day_dir
            log_dir = day_dir()
            self._stderr_path = str(log_dir / WORKER_STDERR_FILE)
            mode = "ab"
            try:
                if Path(self._stderr_path).stat().st_size > 2 * 1024 * 1024:
                    mode = "wb"      # 超过 2MB 直接重开，避免越滚越大
            except OSError as e:
                logger.debug("读取 worker stderr 大小失败（忽略）: %s", e)
            stderr_target = open(self._stderr_path, mode)
        except Exception as e:
            logger.debug("worker stderr 重定向失败（忽略）: %s", e)
            self._stderr_path = ""

        env = dict(os.environ)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        # 测试位：XUAN_OCR_WORKER_ENGINE=fake 让 worker 用假引擎（离线回归 IPC 协议用）
        engine_flag = str(env.get("XUAN_OCR_WORKER_ENGINE") or "").strip().lower()
        pythonpath = env.get("PYTHONPATH") or ""
        if root not in pythonpath.split(os.pathsep):
            env["PYTHONPATH"] = root + (os.pathsep + pythonpath if pythonpath else "")

        from multiprocessing.connection import Client
        from backend.runtime.worker_launch import worker_argv
        for exe in self._candidate_cmds():
            args = ["--mode=serve", "--port", "0", "--authkey", authkey,
                    "--parent-pid", str(os.getpid())]
            if engine_flag in ("fake", "auto"):
                args += ["--engine", engine_flag]
            cmd = worker_argv(exe, args, root)
            proc = None
            try:
                proc = xp.popen_hidden(
                    cmd,
                    cwd=root, env=env,
                    stdout=subprocess.PIPE, stderr=stderr_target or subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                )
                self._starting_proc = proc
                handshake = self._read_handshake(proc)
                conn = Client(("127.0.0.1", int(handshake["port"])), authkey=authkey.encode())
                self._starting_proc = None
                self._proc = proc
                self._conn = conn
                self._pid = int(handshake.get("pid") or proc.pid)
                self._state_enum = OcrWorkerState.ALIVE
                self._start_failures = 0
                self._first_call_pending = True
                from backend.runtime import runtime_stats
                runtime_stats.note_worker("alive", self._pid)
                # 事件采样：worker 就绪 = "OCR 引擎已加载（在子进程里）"，
                # 否则 System.log 里会看不到 ocr:init（引擎构建发生在 worker 内）
                runtime_stats.emit_event(
                    "ocr:init",
                    f"worker=ocr_worker pid={self._pid} exe={Path(exe).name} "
                    f"engine={handshake.get('engine', 'auto')}")
                logger.info("OCR 子进程已就绪 pid=%d port=%s exe=%s 触发=%s",
                            self._pid, handshake.get("port"), Path(exe).name,
                            "OCR识别" if reason == "ocr" else "预热")
                self._ensure_idle_guard_locked()
                return True
            except Exception as e:
                if proc is not None and self._starting_proc is proc:
                    self._starting_proc = None
                self._last_error = f"{type(e).__name__}: {e}"
                logger.warning("启动 OCR 子进程失败（exe=%s）: %s", exe, e)
                if proc is not None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        if proc.stdout is not None:
                            proc.stdout.close()
                    except Exception:
                        pass
                self._state_enum = OcrWorkerState.OFF
        # 全部候选都失败 → 计数（S2 熔断）
        self._note_start_failure()
        if stderr_target is not None:
            try:
                stderr_target.close()
            except Exception:
                pass
        return False

    def _ensure_idle_guard_locked(self) -> None:
        """启动空闲监控线程（只启动一次；worker 可被反复启停）。"""
        thread = self._idle_thread
        if thread is not None and thread.is_alive():
            return
        self._idle_thread = threading.Thread(
            target=self._idle_guard_loop, name="ocr-worker-idle", daemon=True)
        self._idle_thread.start()

    def _idle_guard_loop(self) -> None:
        while True:
            time.sleep(IDLE_CHECK_INTERVAL)
            try:
                self._maybe_stop_idle_worker()
            except Exception as e:
                logger.debug("OCR 子进程空闲回收检查失败（忽略）: %s", e)

    def _idle_stop_threshold(self) -> float:
        """调度器在跑时给更长的空闲阈值，避免任务间隔 3~5 分钟就反复启停。

        没有调度器（资源页临时 OCR 等）仍按短阈值回收；调度器停止后
        ocr_runtime 的释放流程会在宽限期后直接回收 worker。
        """
        try:
            from backend.runtime import ocr_runtime
            if ocr_runtime.has_running_scheduler():
                return ACTIVE_SCHEDULER_IDLE_STOP_SECONDS
        except Exception as e:
            logger.debug("读取 OCR 活跃调度器状态失败（按短阈值）: %s", e)
        return IDLE_STOP_SECONDS

    def _maybe_stop_idle_worker(self) -> bool:
        """worker 长时间无 OCR 调用时停止它，释放约 260MB。"""
        # 阈值判断涉及 ocr_runtime 的锁，放在 client 锁外，避免锁顺序交叉。
        threshold = self._idle_stop_threshold()
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                return False
            idle = time.monotonic() - self._last_activity
            if idle < threshold:
                return False
            logger.info(
                "OCR 子进程已空闲 %.0fs（阈值 %.0fs），自动停止释放内存；"
                "下次 OCR 调用会按需重启", idle, threshold)
            return bool(self._teardown_locked(wait=1.0, graceful=True))

    def _note_start_failure(self) -> None:
        """记一次启动失败；连续 MAX_START_FAILURES 次即熔断（S2：重启程序才重试）。"""
        self._start_failures += 1
        if self._start_failures >= MAX_START_FAILURES and not self._circuit:
            self._circuit = True
            self._state_enum = OcrWorkerState.CIRCUIT_OPEN
            try:
                from backend.runtime import runtime_stats
                runtime_stats.note_worker("circuit_open")
            except Exception as e:
                logger.debug("记录熔断状态失败（忽略）: %s", e)
            logger.warning(
                "OCR 子进程连续 %d 次启动失败，已熔断（本进程内不再尝试，"
                "一律走进程内推理；重启程序可重试）", self._start_failures)
        else:
            self._state_enum = OcrWorkerState.RESTARTING

    @staticmethod
    def _read_handshake(proc: subprocess.Popen) -> Dict[str, Any]:
        """读 worker 第一行握手 JSON（带超时：子进程卡住不能把主线程拖死）。"""
        import json
        box: "queue.Queue[bytes]" = queue.Queue()

        def _reader() -> None:
            try:
                box.put(proc.stdout.readline() if proc.stdout else b"")
            except Exception as e:      # 读取失败：塞空串让主线程走超时分支
                logger.debug("读取 worker 握手失败: %s", e)
                box.put(b"")

        threading.Thread(target=_reader, name="ocr-worker-handshake", daemon=True).start()
        try:
            line = box.get(timeout=START_TIMEOUT)
        except queue.Empty as e:
            raise _WorkerDown(f"握手超时（{START_TIMEOUT:.0f}s）") from e
        if not line:
            raise _WorkerDown("worker 未输出握手信息（进程可能已退出）")
        try:
            payload = json.loads(line.decode("utf-8", errors="replace").strip())
        except (TypeError, ValueError) as e:
            raise _WorkerDown(f"握手输出无法解析: {line[:120]!r}") from e
        if "port" not in payload:
            raise _WorkerDown(f"握手缺少 port: {payload!r}")
        return payload

    # ---------------- 调用 ----------------

    def _call_locked(self, image, box, image_size, raw_json) -> Any:
        conn = self._conn
        if conn is None:
            raise _WorkerDown("连接未建立")
        try:
            conn.send(("ocr", image, box, image_size, bool(raw_json)))
        except Exception as e:
            raise _WorkerDown(f"发送失败: {e}") from e
        call_timeout = float(getattr(
            self, "_active_call_timeout", CALL_TIMEOUT) or CALL_TIMEOUT)
        deadline = time.monotonic() + call_timeout
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise _WorkerDown(f"推理超时（{call_timeout:.0f}s）")
            try:
                if not conn.poll(min(remain, 1.0)):
                    continue
                msg = conn.recv()
            except (EOFError, OSError) as e:
                raise _WorkerDown(f"连接断开: {e}") from e
            except Exception as e:
                raise _WorkerDown(f"接收失败: {e}") from e
            kind = msg[0] if msg else ""
            if kind == "log":
                self._replay_log(msg[1], msg[2])
                continue
            if kind == "ok":
                return msg[1]
            if kind == "err":
                # 推理本身报错（模型/输入问题）：不杀 worker，交给上层处理
                raise RuntimeError(str(msg[1]))
            raise _WorkerDown(f"未知响应: {kind!r}")

    @staticmethod
    def _replay_log(levelno: int, message: str) -> None:
        try:
            logging.getLogger("ocr_worker").log(int(levelno), message)
        except Exception as e:
            logger.debug("worker 日志重放失败: %s", e)

    def _teardown_locked(self, wait: float = 3.0, graceful: bool = False) -> bool:
        proc, conn = self._proc, self._conn
        starting = self._starting_proc
        self._proc, self._conn, self._pid = None, None, 0
        self._starting_proc = None
        if proc is None and starting is not None:
            # 启动线程还卡在握手读取：杀掉正在启动的子进程让其立即收敛
            proc, graceful = starting, False
        if proc is None:
            self._state_enum = (OcrWorkerState.CIRCUIT_OPEN if self._circuit
                            else OcrWorkerState.OFF)
            return False
        if graceful and conn is not None:
            try:
                conn.send(("shutdown",))
            except Exception as e:
                logger.debug("发送 shutdown 失败（直接杀）: %s", e)
        try:
            if conn is not None:
                conn.close()
        except Exception as e:
            logger.debug("关闭 worker 连接失败: %s", e)
        killed = False
        try:
            proc.wait(timeout=max(0.1, float(wait)))
        except subprocess.TimeoutExpired:
            proc.kill()
            killed = True
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                logger.warning("OCR 子进程未在超时内退出（pid=%s）", proc.pid)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass
        self._state_enum = (OcrWorkerState.CIRCUIT_OPEN if self._circuit
                            else OcrWorkerState.OFF)
        from backend.runtime import runtime_stats
        runtime_stats.note_worker(self.state)
        if not killed:
            logger.info("OCR 子进程已退出（pid=%s）", proc.pid)
        return True

    def _in_process(self):
        """兜底：进程内 OCR 引擎（老路径）。"""
        try:
            from backend.runtime import runtime_stats
            runtime_stats.note_worker("fallback_inproc")
        except Exception as e:
            logger.debug("记录兜底状态失败（忽略）: %s", e)
        from backend.core.legacy.OnnxOcr import get_shared_onnx_ocr
        return get_shared_onnx_ocr()


_client: Optional[OcrWorkerClient] = None
_client_lock = threading.Lock()


def get_ocr_client() -> OcrWorkerClient:
    """取进程内单例客户端。"""
    global _client
    with _client_lock:
        if _client is None:
            _client = OcrWorkerClient()
        return _client


def shutdown_ocr_worker(wait: float = 3.0) -> bool:
    """停止 OCR 子进程（B+F 的回收动作之一）；未启动时返回 False。"""
    with _client_lock:
        client = _client
    if client is None:
        return False
    return client.shutdown(wait=wait)


def apply_settings(reason: str = "settings") -> bool:
    """M-30 统一 OCR 设置轮换入口（设置 API / rebuild 共用）。

    串行化执行：阻止新 OCR 请求进入旧引擎并排队 → 等在途调用 → 停旧 worker
    → 清父进程共享引擎/设备缓存 → 清开关/熔断缓存 → 按新设置启动（auto/on）
    或留在进程内（off）。返回真实成功/失败；失败时排队请求收到明确错误。
    """
    client = get_ocr_client()
    return client.apply_settings(reason)


def reset_for_tests() -> None:
    """清空单例与开关缓存（仅供离线回归）。"""
    global _client
    with _client_lock:
        client, _client = _client, None
    if client is not None:
        try:
            client.shutdown(wait=1.0)
        except Exception as e:
            logger.debug("重置客户端时停止 worker 失败（忽略）: %s", e)
    _reset_switch_cache()
    with _rename_lock:
        _rename_state["value"] = None
        _rename_state["checked"] = None


__all__ = [
    "OcrWorkerClient", "OcrWorkerError", "get_ocr_client", "shutdown_ocr_worker",
    "apply_settings", "reset_for_tests",
    "START_TIMEOUT", "CALL_TIMEOUT", "FIRST_CALL_TIMEOUT",
    "ROTATE_GRACE_SECONDS", "ROTATE_WAIT_TIMEOUT", "MAX_START_FAILURES",
]
