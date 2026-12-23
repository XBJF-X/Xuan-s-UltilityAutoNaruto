import select
import socket
import subprocess
import time
import threading
import traceback
from enum import Enum
from typing import List, Tuple

# 必须在导入 adbutils / minidevice 之前固定 adb：用户本机的 adb 会与本项目
# 依赖库自带的 adb 争用同一个 adb server，导致 MiniTouch 初始化时 socket
# 读不到内容（现象：概率性初始化失败）。见 backend/runtime/adb_env.py。
from backend.runtime.adb_env import ensure_bundled_adb
import xuan_process as xp

ensure_bundled_adb()

from adbutils import adb
import minidevice.touch.minitouch as _minidevice_minitouch_module
from minidevice import MiniTouch as MiniTouchCore
from minidevice.utils.command_builder_utils import CommandBuilder

from backend.core.control_health import control_health
from backend.core.legacy.Config import Config
from backend.core.legacy.Control import Control, InvalidResolution
from backend.core.legacy.Control import touch_residue
from backend.core.legacy.Control.adb_bootstrap import ensure_adb_device

# 设备端 minitouch 可执行文件路径（minidevice 的推送目标）
_MINITOUCH_REMOTE_PATH = "/data/local/tmp/minitouch"

# ---- 诊断：捕获 minidevice 启动 minitouch 的子进程（仅在 _build_core 线程内启用）----
# minidevice 把 Popen 的 stdout/stderr 固定为 DEVNULL；这里只在当前线程设置了
# capture sink 时临时改为管道并记录句柄，失败后由 _diagnose_minitouch_failure
# 读取退出码/stdout/stderr；无 sink 时完全透传，不改变正常调用语义。
# minitouch 协议走 localabstract socket 而非 stdio，改管道不参与协议交互。
_MINITOUCH_START_CAPTURE = threading.local()


class _MinitouchPopenProxy:
    """只包装 minidevice.touch.minitouch 模块里的 subprocess.Popen。"""

    def __init__(self, real_subprocess):
        self._real = real_subprocess

    def __getattr__(self, name):
        return getattr(self._real, name)

    def Popen(self, *args, **kwargs):
        kwargs = dict(kwargs)
        kwargs["creationflags"] = xp.hidden_creationflags(
            int(kwargs.get("creationflags") or 0))
        opener = (xp.popen_hidden if self._real is subprocess
                  else getattr(self._real, "Popen"))
        sink = getattr(_MINITOUCH_START_CAPTURE, "sink", None)
        if sink is None:
            return opener(*args, **kwargs)
        captured_kwargs = dict(kwargs)
        captured_kwargs["stdout"] = self._real.PIPE
        captured_kwargs["stderr"] = self._real.PIPE
        try:
            proc = opener(*args, **captured_kwargs)
        except Exception as e:
            sink.append({"args": list(args), "proc": None,
                         "error": f"{type(e).__name__}: {e}"})
            raise
        sink.append({"args": list(args), "proc": proc})
        return proc


def _install_minitouch_start_capture() -> None:
    real = getattr(_minidevice_minitouch_module, "subprocess", None)
    if real is not None and not isinstance(real, _MinitouchPopenProxy):
        _minidevice_minitouch_module.subprocess = _MinitouchPopenProxy(real)


_install_minitouch_start_capture()


class MiniTouchState(Enum):
    """MiniTouch 状态（v0.19：ready 由 state 派生）。"""

    RELEASED = "released"
    NO_CORE = "no_core"
    READY = "ready"
# 返回 DIR / FILE / MISSING：用于识别「被其他程序误创建成目录」的情况
_MINITOUCH_PATH_STATE_CMD = (
    f"if [ -d {_MINITOUCH_REMOTE_PATH} ]; then echo DIR; "
    f"elif [ -f {_MINITOUCH_REMOTE_PATH} ]; then echo FILE; "
    "else echo MISSING; fi"
)


# 初始化重试：程序退出时会 adb kill-server，下次首次连接时 adb server 冷启动、
# 本机模拟器端口尚未被扫描到，`device 'emulator-xxxx' not found` 属瞬态错误；
# 等待设备就绪 + 有限重试即可自愈（U2 由 uiautomator2 内部等待设备，无此问题）。
_INIT_ATTEMPTS = 3
# 每次尝试前的 adb 就绪等待时长（秒），逐次缩短避免长时间阻塞调度器启动
_INIT_WAIT_TIMEOUTS = (15.0, 6.0, 6.0)
_INIT_RETRY_INTERVAL = 1.5

# 释放前「抬起全部触点 → 关闭 socket/杀进程」之间的等待时长（秒）。
# 抬起命令由设备端 minitouch 逐条执行，紧接着杀进程会让尚未处理的命令随进程一起
# 消失，evdev 的 MT slot 就会永久停在按下态（随后任何一次点击都会同时触发这些
# 坐标，只能重启模拟器）——v0.17.46 修复。
_RELEASE_LIFT_SETTLE = 0.15

# 重连退避（v0.18，用户第十二轮反馈）：连续失败时 3/6/12/24 → 上限 30s。
# 以前没有冷却：游戏加载期间 minitouch 被反复终止，每点一次就 kill 一次设备端进程，
# 现场日志是"每 4 秒一轮重连"，且每轮都发一次抬起命令（发不出去）。
_RECONNECT_COOLDOWN_BASE = 3.0
_RECONNECT_COOLDOWN_MAX = 30.0
#: 连续失败多少次打一条 ERROR（之后降频，不再刷屏）
_RECONNECT_ESCALATE_AFTER = 4
#: 连续失败多少次彻底放弃（置 released，交给监视器停任务）
_RECONNECT_GIVE_UP_AFTER = 8
#: 重建后隔多久再校验一次（抓"迟到 kill"：握手成功但几百毫秒~几秒后再断）
_REBUILD_SETTLE_CHECK = 1.2
#: 重建时内部握手尝试次数与间隔（现场：socket 首行空/断，重试一两次常成功）
_REBUILD_ATTEMPTS = 3
_REBUILD_RETRY_INTERVAL = 1.0


class ArchType(Enum):
    ARM = "arm"
    ARM64 = "arm64"
    X86 = "x86"
    X86_64 = "x86_64"
    UNKNOWN = "unknown"


class MiniTouchInitError(RuntimeError):
    """带**失败步骤**的 MiniTouch 初始化异常（便于定位具体出错位置）。"""

    def __init__(self, step: str, serial: str, cause):
        self.step = step
        self.serial = serial or "未指定"
        self.cause = cause
        super().__init__(
            f"MiniTouch 初始化失败[{step}]（设备 {self.serial}）："
            f"{type(cause).__name__}: {cause}"
        )


class InvalidSerialError(RuntimeError):
    """串口未填写/格式错误：永久性配置错误，不参与重试。"""



class MiniTouch(Control):
    """
    基于minidevice.MiniTouch封装的控制器
    """

    def __init__(self, config: Config, parent_logger=None, serial: str = "",
                 *, target=None, authority=None):
        super().__init__(config, parent_logger)
        self._released = False
        self._mt_core = None
        #: 最近一次 minitouch 启动子进程诊断摘要（退出码/stdout/stderr 尾部）
        self._last_minitouch_start = ""
        self._core_lock = threading.RLock()
        self._shutdown_requested = threading.Event()
        # 启动边界解析出的权威快照（Device→ControlManager→MiniTouch 显式透传）；
        # 首次校验只认快照里的有效串口，不再直接拿配置原始空串判“未填写”。
        self._target = target
        self._authority = authority
        # 预置 serial：冲突/格式错误提前抛出时 release() 仍需要读取它做健康桶清理。
        self.serial = ""
        # 重连退避（用户第十二轮反馈）：以前没有冷却，点一次 10053 就 kill 设备端
        # minitouch 重建一次，游戏加载期会形成"每 4 秒一轮"的风暴。
        self._reconnect_streak = 0
        self._last_reconnect_at = 0.0
        # 供 AdbSupervisor 识别“还有别的活跃配置”，避免单配置恢复重扫 adb server
        # 时把其他配置的 MiniTouch socket 一起打断。
        self._active_owner = f"MiniTouch:{id(self)}"
        # 真实实例开启断开快照；bare_new 单测对象默认关闭，避免测试碰真实 adb。
        self._capture_evidence_enabled = True
        try:
            from backend.core.legacy.Control.adb_bootstrap import (
                validate_serial_format as _validate_serial_format,
            )
            initial_serial = str(serial or "")
            # 没有显式快照/串口时，在格式校验之前用权威解析器无条件解析一次
            # （空白自动模式也能得到实际串口；冲突在这里直接暴露，不误报“未填写串口”）。
            if self._target is None and not initial_serial:
                try:
                    from backend.core.serial_authority import get_serial_authority

                    self._authority = self._authority or get_serial_authority()
                    self._target = self._authority.resolve_target(config)
                except Exception as e:
                    self.logger.debug("初始串口目标解析失败（按配置串口继续）: %s", e)
            if self._target is not None:
                conflict = str(getattr(self._target, "conflict", "") or "")
                if conflict:
                    raise MiniTouchInitError(
                        "实例目标检查",
                        initial_serial or str(getattr(
                            self._target, "configured_serial", "") or ""),
                        RuntimeError(conflict))
                resolved = str(getattr(self._target, "actual_serial", "") or "")
                family = str(getattr(self._target, "family", "") or "")
                if family in ("ld", "mumu"):
                    if not resolved:
                        note = str(getattr(self._target, "note", "") or "") or (
                            f"尚未发现{getattr(self._target, 'family_label', family)}实例 "
                            f"{getattr(self._target, 'index', '?')} 的进程 ADB 监听端口")
                        raise MiniTouchInitError(
                            "实例监听串口检查",
                            str(getattr(self._target, "configured_serial", "") or ""),
                            RuntimeError(note))
                    initial_serial = resolved
                elif not initial_serial and resolved:
                    initial_serial = resolved
                if not initial_serial:
                    initial_serial = str(getattr(
                        self._target, "configured_serial", "") or "")
            fallback = ""
            target_family = str(getattr(self._target, "family", "") or "") \
                if self._target is not None else ""
            if config is not None and target_family not in ("ld", "mumu"):
                try:
                    fallback = str(config.get_config("串口") or "")
                except Exception as e:
                    self.logger.debug("读取配置串口失败（按已解析串口继续）: %s", e)
            self.serial = str(initial_serial or fallback)
            self.serial = self.serial.strip().replace("：", ":")
            # 首轮校验使用解析后的有效串口；仍保留格式校验兜底非法值。
            _format_ok, _format_hint = _validate_serial_format(self.serial)
            if not _format_ok:
                raise InvalidSerialError(_format_hint)

            self._init_device()
            self._register_active()

        except Exception as e:
            self.logger.error(f"MiniTouch 初始化失败: {e}", exc_info=e)
            self.release()
            self._released = True
            raise

    def _register_active(self) -> None:
        try:
            from backend.core.legacy.Control.adb_supervisor import get_adb_supervisor

            get_adb_supervisor().register(self.serial, self._active_owner)
        except Exception as e:
            self.logger.debug("登记 ADB 活跃会话失败（不影响控制）: %s", e)

    def _unregister_active(self) -> None:
        try:
            from backend.core.legacy.Control.adb_supervisor import get_adb_supervisor

            get_adb_supervisor().unregister(self.serial, self._active_owner)
        except Exception as e:
            self.logger.debug("注销 ADB 活跃会话失败（忽略）: %s", e)

    def _init_device(self):
        """初始化 minitouch 核心与设备信息（adb 未就绪时等待并重试）。

        adb server 冷启动（程序退出时执行过 adb kill-server）或模拟器刚上线时，
        `device 'xxx' not found`、端口转发失败等都属于瞬态错误；这里先等待目标
        串口在 adb 设备列表中就绪，再对整体初始化做有限重试。
        """
        from backend.core.legacy.Control.adb_bootstrap import (
            describe_serial_problem,
            validate_serial_format,
        )

        # 初始目标解析已在 __init__ 完成（使用启动边界传入的快照或权威解析器）；
        # 这里只做格式兜底与连接/等待，运行时端口漂移由 _resolve_serial_if_needed 处理。
        format_ok, format_hint = validate_serial_format(self.serial)
        if not format_ok:
            raise InvalidSerialError(format_hint)

        last_error: Exception | None = None
        for attempt in range(1, _INIT_ATTEMPTS + 1):
            self._last_minitouch_start = ""
            wait_timeout = _INIT_WAIT_TIMEOUTS[
                min(attempt - 1, len(_INIT_WAIT_TIMEOUTS) - 1)]
            # MuMu 端口被占会自动 +1：配置里留着的偶数端口连不上、而 +1 在线时自动改用
            # （Todo：[预约启动]/串口 里那条"偶数端口自动+1尝试"）。
            self._resolve_serial_if_needed()
            if not ensure_adb_device(self.serial, self.logger, timeout=wait_timeout):
                raise MiniTouchInitError(
                    "等待 adb 设备就绪", self.serial,
                    RuntimeError(describe_serial_problem(self.serial)))
            # ensure 可能通过 adb connect 恢复了 127.0.0.1:N 候选串口；
            # 切到实际在线的 serial，后续 forward/minitouch 才能命中同一设备。
            self._resolve_serial_if_needed()
            step = "检查/清理设备端 minitouch 路径"
            try:
                # 关键前置检查：/data/local/tmp/minitouch 被其他程序误创建成
                # 目录时，minidevice 会把二进制推进该目录、再执行目录 → 报
                # "Is a directory"，且错误被 socket 解析成无意义的解包异常。
                self._prepare_minitouch_path()

                step = "启动 minidevice minitouch 核心（推送/转发/socket 握手）"
                self._build_core()

                step = "读取 adb 设备信息"
                self.adb = adb.device(self.serial)
                self.get_device_info()

                step = "校验屏幕分辨率比例"
                if not self.check_resolution():
                    raise InvalidResolution("模拟器分辨率比例不符合16:9的要求，请在模拟器设置内切换！")
                self.logger.info(
                    f"MiniTouch 初始化成功 | 分辨率:{self.screen_size[0]}x{self.screen_size[1]},最大连接数:{self.max_contacts},最大压力:{self.max_pressure}"
                )
                # 初始化握手成功 = 输入通道真实可用；清掉上一轮/上一次失败的串口健康状态
                control_health.report_ok("init-handshake", serial=self.serial)
                return
            except InvalidResolution:
                # 分辨率不符属配置问题，重试无意义，直接由上层报错
                raise
            except MiniTouchInitError as e:
                last_error = e
                self._diagnose_minitouch_failure(e.step)
                # 半初始化的核心可能已启动设备端 minitouch 服务/占用 socket，重试前清理
                self._discard_core()
                if attempt < _INIT_ATTEMPTS:
                    self.logger.warning(
                        f"MiniTouch 初始化第 {attempt} 次失败（{e}），"
                        f"{_INIT_RETRY_INTERVAL}s 后重试..."
                    )
                    time.sleep(_INIT_RETRY_INTERVAL)
            except Exception as e:
                last_error = MiniTouchInitError(step, self.serial, e)
                self._diagnose_minitouch_failure(step)
                # 半初始化的核心可能已启动设备端 minitouch 服务/占用 socket，重试前清理
                self._discard_core()
                if attempt < _INIT_ATTEMPTS:
                    self.logger.warning(
                        f"MiniTouch 初始化第 {attempt} 次失败（{last_error}）"
                        f"{chr(10)}{traceback.format_exc()}"
                        f"{_INIT_RETRY_INTERVAL}s 后重试..."
                    )
                    time.sleep(_INIT_RETRY_INTERVAL)
        if last_error is not None:
            raise last_error
        raise RuntimeError("MiniTouch 初始化失败：重试流程未产生异常，请检查 adb 与模拟器状态")

    def _resolve_serial_if_needed(self) -> None:
        """运行时重解析（重连/端口漂移）：委托权威类 ``resolve_runtime``。

        首次启动串口由启动边界快照确定；这里仅用于初始化重试与重连。规则沿用
        2026-12-15 现场修复：``emulator-5556`` 掉线后连接了 ``127.0.0.1:5557`` 时
        只允许切到真实在线的候选，当前在线则不动，全部离线保持原串口交由等待/
        报错路径；发现实际监听串口歧义/重复时只记录错误、不静默切换。
        """
        try:
            from backend.core.serial_authority import get_serial_authority

            authority = (getattr(self, "_authority", None)
                         or get_serial_authority())
            resolved = authority.resolve_runtime(self.config, self.serial)
        except Exception as e:
            self.logger.debug("运行时串口解析失败，保持当前串口: %s", e)
            return
        if getattr(resolved, "conflict", ""):
            self.logger.error("实例实际串口解析冲突：%s", resolved.conflict)
            return
        chosen = str(getattr(resolved, "serial", "") or "")
        note = str(getattr(resolved, "note", "") or "")
        if chosen and chosen != self.serial:
            self.logger.warning("%s", note or (
                f"配置串口 {self.serial} 不在线，已改用 {chosen}"))
            self.serial = chosen
            return
        if note:
            self.logger.warning("%s", note)

    @staticmethod
    def _shell_text(device, command: str) -> str:
        """执行设备端 shell 命令并统一转成文本（兼容返回 bytes 的实现）。"""
        output = device.shell(command)
        if isinstance(output, bytes):
            return output.decode("utf-8", errors="replace")
        return str(output or "")

    def _read_minitouch_path_state(self) -> str:
        """返回设备端 minitouch 路径状态：DIR / FILE / MISSING。"""
        device = adb.device(self.serial)
        if getattr(device, "shell", None) is None:
            # 仅测试替身会出现（真实 adbutils.AdbDevice 一定有 shell）；
            # 显式跳过而不是伪造结果，避免误删真实设备上的文件。
            self.logger.debug(
                "当前 adb 设备对象不支持 shell（测试替身），跳过 minitouch 路径预检")
            return "SKIPPED"
        try:
            output = self._shell_text(device, _MINITOUCH_PATH_STATE_CMD)
        except Exception as e:
            raise MiniTouchInitError(
                f"检查 {_MINITOUCH_REMOTE_PATH} 是否为目录", self.serial, e) from e
        return output.strip().splitlines()[-1].strip().upper() if output.strip() else ""

    def _prepare_minitouch_path(self) -> str:
        """初始化前检查设备端 minitouch 路径；若被误创建成目录则删除。

        minidevice 的 ``MiniTouch.__init__`` 会直接把二进制 push 到
        ``/data/local/tmp/minitouch`` 并执行它。目标若是目录，push 变成
        "放进目录"，执行时得到 ``Is a directory``；该错误又发生在 socket
        握手之前，最终只表现为读不到协议头（``ValueError: not enough values
        to unpack``），非常难定位。这里在创建核心前显式检查并清理。
        """
        state = self._read_minitouch_path_state()
        if state == "SKIPPED":
            return state
        if state == "DIR":
            self.logger.warning(
                f"检测到设备端 {_MINITOUCH_REMOTE_PATH} 是目录"
                "（可能被其他程序误创建），先删除再初始化 MiniTouch...")
            device = adb.device(self.serial)
            try:
                output = self._shell_text(
                    device, f"rm -rf {_MINITOUCH_REMOTE_PATH} && echo REMOVED"
                ).strip()
            except Exception as e:
                raise MiniTouchInitError(
                    f"删除被误创建为目录的 {_MINITOUCH_REMOTE_PATH}", self.serial, e) from e
            if "REMOVED" not in output:
                raise MiniTouchInitError(
                    f"删除被误创建为目录的 {_MINITOUCH_REMOTE_PATH}", self.serial,
                    f"删除命令未成功（设备返回：{output[:200] or '空'}）")
            if self._read_minitouch_path_state() == "DIR":
                raise MiniTouchInitError(
                    f"删除被误创建为目录的 {_MINITOUCH_REMOTE_PATH}", self.serial,
                    "删除后仍为目录（可能无写权限或被其他进程占用）")
            self.logger.info(
                f"已删除被误创建为目录的 {_MINITOUCH_REMOTE_PATH}，继续初始化 MiniTouch")
            state = "MISSING"
        elif state == "FILE":
            self.logger.debug(
                f"设备端 {_MINITOUCH_REMOTE_PATH} 已存在（文件），将由 minidevice 覆盖推送")
        elif state == "MISSING":
            self.logger.debug(f"设备端 {_MINITOUCH_REMOTE_PATH} 不存在，等待 minidevice 推送")
        else:
            raise MiniTouchInitError(
                f"检查 {_MINITOUCH_REMOTE_PATH} 是否为目录", self.serial,
                f"无法识别的路径状态：{state[:200] or '空'}")
        return state

    def _summarize_start_capture(self, capture: list) -> str:
        """把本次 minitouch 启动子进程状态汇总成一行诊断日志。

        能拿到退出码则同时读取 stdout/stderr 尾部；进程仍在运行（典型的
        「minitouch 已启动但 socket 握手无有效响应」）则明确记录「未退出」。
        """
        if not capture:
            return "未捕获到 minitouch 启动子进程（失败发生在前置步骤或 Popen 未被调用）"
        item = capture[-1] or {}
        proc = item.get("proc")
        if proc is None:
            return f"启动子进程异常: {item.get('error', '未知错误')}"
        raw_args = item.get("args") or []
        if len(raw_args) == 1 and isinstance(raw_args[0], (list, tuple)):
            raw_args = raw_args[0]
        cmd = " ".join(str(a) for a in raw_args)
        parts = [f"cmd={cmd[:240]}"]
        try:
            exit_code = proc.poll()
        except Exception as e:
            parts.append(f"poll 异常={type(e).__name__}: {e}")
            return "; ".join(parts)
        if exit_code is None:
            parts.append("exit_code=<未退出：进程仍在运行>")
            return "; ".join(parts)
        parts.append(f"exit_code={exit_code}")
        try:
            out, err = proc.communicate(timeout=1.0)
        except Exception as e:
            parts.append(f"读取输出失败={type(e).__name__}: {e}")
            return "; ".join(parts)
        for label, data in (("stdout_tail", out), ("stderr_tail", err)):
            if data:
                if isinstance(data, (bytes, bytearray)):
                    text = bytes(data[-500:]).decode("utf-8", errors="replace")
                else:
                    text = str(data)[-500:]
                parts.append(f"{label}={text!r}")
            else:
                parts.append(f"{label}=空")
        return "; ".join(parts)

    def _log_start_process_status(self, step: str) -> None:
        detail = (getattr(self, "_last_minitouch_start", "")
                  or "未捕获到 minitouch 启动子进程（失败发生在前置步骤或 Popen 未被调用）")
        self.logger.warning(f"MiniTouch 诊断[{step}] 启动进程: {detail}")

    def _collect_host_forward_diagnostics(self, step: str) -> list:
        """记录 ``adb forward --list`` 中本设备/minitouch 相关转发并返回匹配项。"""
        try:
            forwards = list(adb.forward_list())
        except Exception as e:
            self.logger.warning(
                f"MiniTouch 诊断[{step}] adb forward --list 失败: {e}")
            return []
        if not forwards:
            self.logger.warning(
                f"MiniTouch 诊断[{step}] adb forward --list: 空（当前无任何转发）")
            return []
        matched = []
        for item in forwards:
            serial = str(getattr(item, "serial", "") or "")
            local = str(getattr(item, "local", "") or "")
            remote = str(getattr(item, "remote", "") or "")
            if serial == self.serial or "minitouch" in remote:
                matched.append(item)
                self.logger.warning(
                    f"MiniTouch 诊断[{step}] adb forward --list: "
                    f"serial={serial or '空'} local={local or '空'} remote={remote or '空'}")
        if not matched:
            self.logger.warning(
                f"MiniTouch 诊断[{step}] adb forward --list: 未发现本设备/minitouch "
                f"转发（共 {len(forwards)} 条）")
        return matched

    def _probe_raw_handshake(self, step: str, forwards: list) -> None:
        """复用 minidevice 已建的 forward 读取两行握手原始字节（只读诊断）。"""
        target = None
        for item in forwards or []:
            if str(getattr(item, "serial", "") or "") != self.serial:
                continue
            local = str(getattr(item, "local", "") or "")
            remote = str(getattr(item, "remote", "") or "")
            if "minitouch" in remote and local.startswith("tcp:"):
                target = item
        if target is None:
            self.logger.warning(
                f"MiniTouch 诊断[{step}] 握手原始字节: 无可用 minitouch forward，跳过探测")
            return
        local = str(getattr(target, "local", ""))
        remote = str(getattr(target, "remote", ""))
        try:
            port = int(local.split(":", 1)[1])
        except Exception as e:
            self.logger.warning(
                f"MiniTouch 诊断[{step}] 握手原始字节: forward 地址无法解析（{local}）: {e}")
            return
        reader = None
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
                sock.settimeout(1.0)
                reader = sock.makefile("rb")
                raw_lines = []
                for _ in range(2):
                    line = reader.readline()
                    raw_lines.append(line)
                    if not line:
                        break
            for idx, raw in enumerate(raw_lines, 1):
                self.logger.warning(
                    f"MiniTouch 诊断[{step}] 握手原始 line{idx} len={len(raw)} "
                    f"repr={raw[:200]!r} hex={raw[:80].hex() or '空'}")
            if not raw_lines:
                self.logger.warning(
                    f"MiniTouch 诊断[{step}] 握手原始字节: 未读到任何数据")
        except Exception as e:
            self.logger.warning(
                f"MiniTouch 诊断[{step}] 握手原始字节探测失败"
                f"(local={local} remote={remote}): {e}")
        finally:
            if reader is not None:
                try:
                    reader.close()
                except Exception as e:
                    self.logger.debug("关闭握手诊断 reader 失败（忽略）: %s", e)

    def _log_filtered_shell(self, device, step: str, command: str,
                            filter_fn=None, empty_hint: str = "空") -> str:
        try:
            output = self._shell_text(device, command).strip()
        except Exception as e:
            self.logger.warning(
                f"MiniTouch 诊断[{step}] $ {command} -> <执行失败: {e}>")
            return ""
        if filter_fn is not None:
            output = "\n".join(
                line for line in output.splitlines() if filter_fn(line)).strip()
        self.logger.warning(
            f"MiniTouch 诊断[{step}] $ {command} -> {output[:500] or empty_hint}")
        return output

    def _diagnose_minitouch_failure(self, step: str) -> None:
        """初始化失败时补充关键现场（不抛异常，只记日志）。

        除既有「路径类型 / 进程 / ABI」外，新增四类用户反馈所需信息：
        1. minitouch 启动子进程退出码/是否仍在运行 + stdout/stderr 尾部；
        2. 握手原始响应字节（长度/repr/hex）；
        3. ``adb forward --list`` 中本设备相关转发；
        4. 旧抽象 socket/进程占用（``ps``、``/proc/net/unix``、PID 的 status/fd）。
        """
        try:
            self._log_start_process_status(step)
        except Exception as e:
            self.logger.warning(f"MiniTouch 诊断[{step}] 启动进程信息记录失败: {e}")
        # 与断开现场采集共用 opt-in 开关：真实实例在 __init__ 中开启；bare_new
        # 替身没有 adb 上下文，禁止为诊断去触碰真实/隔离端口的 ADB server
        # （server 冷启动时会在失败诊断路径卡住多分钟）。
        if not bool(getattr(self, "_capture_evidence_enabled", False)):
            self.logger.debug(
                f"MiniTouch 诊断[{step}] 跳过 ADB 现场采集（未启用真实实例诊断）")
            return
        try:
            forwards = self._collect_host_forward_diagnostics(step)
            self._probe_raw_handshake(step, forwards)
        except Exception as e:
            self.logger.warning(f"MiniTouch 诊断[{step}] 主机侧信息采集失败: {e}")
        try:
            device = adb.device(self.serial)
            if getattr(device, "shell", None) is None:
                self.logger.warning(
                    f"MiniTouch 诊断[{step}] 无可用设备 shell，跳过设备侧采集")
                return
            pidof_output = ""
            for command in (
                f"ls -ld {_MINITOUCH_REMOTE_PATH}",
                "pidof minitouch",
                "getprop ro.product.cpu.abi",
                "getprop ro.build.version.sdk",
            ):
                output = self._log_filtered_shell(device, step, command)
                if command == "pidof minitouch":
                    pidof_output = output
            self._log_filtered_shell(
                device, step, "ps -A",
                filter_fn=lambda line: "minitouch" in line.lower(),
                empty_hint="无 minitouch 进程行")
            self._log_filtered_shell(
                device, step, "cat /proc/net/unix",
                filter_fn=lambda line: "minitouch" in line.lower(),
                empty_hint="无 minitouch 抽象 socket 行")
            for pid in [p for p in pidof_output.split() if p.isdigit()][:4]:
                self._log_filtered_shell(
                    device, step, f"cat /proc/{pid}/status",
                    filter_fn=lambda line: line.strip().startswith(
                        ("Name:", "State:", "PPid:", "Uid:")),
                    empty_hint="无 status 输出")
                self._log_filtered_shell(
                    device, step, f"ls -l /proc/{pid}/fd",
                    filter_fn=lambda line: "socket" in line.lower(),
                    empty_hint="无 socket fd")
        except Exception as e:
            self.logger.warning(f"MiniTouch 诊断信息采集失败: {e}")

    def _discard_core(self):
        """丢弃未完成初始化的 minitouch 核心（重试前释放进程与 socket）。

        注意：``_released`` / ``_shutdown_requested`` 不动——本方法只服务于
        初始化重试，最终失败仍由 ``__init__`` 的 ``release()`` 统一善后。
        """
        core = self._mt_core
        self._mt_core = None
        if core is not None:
            try:
                core.stop()
            except Exception as e:
                self.logger.debug(f"清理未就绪的 MiniTouch 核心失败: {e}")

    def _build_core(self):
        """构造 minidevice 核心，并把失败上下文补进异常文本。

        minidevice 内部依次做：push 二进制 → chmod → kill 旧进程 → 启动
        ``/data/local/tmp/minitouch`` → 端口转发 → 读 socket 协议头。
        这一段抛出的原生异常（尤其是 socket 解包错误）不含任何上下文，这里补上
        串口与设备端路径，便于定位。
        """
        self._last_minitouch_start = ""
        capture: list = []
        _MINITOUCH_START_CAPTURE.sink = capture
        try:
            try:
                self._mt_core = MiniTouchCore(self.serial)
            except Exception as e:
                self._last_minitouch_start = self._summarize_start_capture(capture)
                raise RuntimeError(
                    f"minidevice.MiniTouch 构造失败（串口={self.serial}，"
                    f"设备端路径={_MINITOUCH_REMOTE_PATH}，adb={adb.__class__.__module__}）："
                    f"{type(e).__name__}: {e}"
                ) from e
        finally:
            _MINITOUCH_START_CAPTURE.sink = None
        self._max_contacts = int(self._mt_core.max_contacts)
        self.max_pressure = int(self._mt_core.max_pressure)
        self._released = False

    def _send_up_all_contacts(self, core: MiniTouchCore):
        for idx in range(self.max_contacts):
            core.send(f"u {idx}\n")
        core.send("c\n")

    #: Windows socket 断开相关错误码：10053 软件主动中止、10054 对端强制关闭、
    #: 10055 缓冲区错误、10060/10061 连接超时/拒绝。现场 2026-12-12 的
    #: “远程主机强迫关闭了一个现有的连接”就是 10054，旧代码只识别 10053，
    #: 于是每次点击都抛 WARNING、健康总线持续失败，但从不触发控制重建。
    _DISCONNECT_WINERRORS = (10053, 10054, 10055, 10060, 10061)
    _DISCONNECT_TEXTS = ("10053", "10054", "远程主机强迫关闭",
                         "连接已断开", "connection reset", "connection aborted")

    def _is_disconnect_error(self, exc: Exception) -> bool:
        winerror = getattr(exc, "winerror", None)
        if winerror in self._DISCONNECT_WINERRORS:
            return True
        text = str(exc).lower()
        return any(marker.lower() in text for marker in self._DISCONNECT_TEXTS)

    def _is_device_missing_error(self, exc: Exception) -> bool:
        """``core.stop()`` 期间设备暂时不在 adb 列表：属可忽略的释放瞬态。"""
        text = str(exc).lower()
        return any(marker in text for marker in (
            "device not found", "not found", "device offline", "offline",
            "no devices", "not online"))

    def _log_disconnect(self, action: str, exc: Exception) -> None:
        """断开日志边沿触发：首次 WARNING，重连失败后的连续点击降为 DEBUG。"""
        streak = int(getattr(self, "_reconnect_streak", 0) or 0)
        if streak:
            self.logger.debug("输入连接仍断开（%s，连续重连失败 %d 次）: %s",
                              action, streak, exc)
        else:
            self.logger.warning("输入连接已断开（%s），尝试重建: %s", action, exc)
            self._capture_disconnect_evidence(action, exc)

    def _capture_disconnect_evidence(self, action: str, exc: Exception) -> None:
        """每个断开 episode 首次 WARNING 时抓一次 adb/minitouch 现场。

        bare_new 单测对象没有开启该开关，避免触碰真实 adb；注入 fake 的测试
        可直接调用 ``disconnect_evidence.capture_disconnect_evidence``。
        """
        if not bool(getattr(self, "_capture_evidence_enabled", False)):
            return
        if getattr(self, "adb", None) is None:
            return
        try:
            from backend.core.legacy.Control.disconnect_evidence import (
                capture_disconnect_evidence,
            )

            capture_disconnect_evidence(
                self.serial, action, exc, self.logger)
        except Exception as e:
            try:
                self.logger.debug("采集 MiniTouch 断开快照失败（忽略）: %s", e)
            except Exception:
                pass

    def _lift_contacts_on(self, core) -> bool:
        """在指定核心上抬起全部触点。

        必须由**按下触点的那个连接**发出才有效：minitouch 只对自己记录过按下的
        slot 执行 ``u``，换实例/换连接再抬是空操作（实测）。无核心时视为成功。
        """
        if core is None:
            return True
        try:
            self._send_up_all_contacts(core)
            return True
        except Exception as e:
            if self._is_disconnect_error(e):
                # 连接已断属于停止/重连时的预期瞬态，用 INFO 留痕即可；
                # 真正的残留会由释放后的裸 evdev 清理兜底（用户 2026-12-08 反馈噪音）。
                self.logger.info(
                    f"抬起触点时连接已断开（交由上层兜底清理或挂起处理），"
                    f"设备端可能残留按下中的触点: {e}")
            else:
                self.logger.warning(f"抬起触点失败，设备端可能残留按下中的触点: {e}")
            return False

    def _cleanup_stale_contacts(self, reason: str) -> bool:
        """裸 evdev 兜底清理残留触点（不依赖 minitouch 内部状态）。"""
        return touch_residue.clean_stale_contacts(
            self.serial, logger=self.logger, reason=reason, config=self.config)

    def _current_online_serial(self) -> str:
        """当前在线串口别名（委托 ``SerialAuthority.resolve_runtime``，不做重扫/等待）。

        ``emulator-N`` 与 ``127.0.0.1:(N+1)`` 是同一设备的不同别名；释放时若
        配置串口已离线、只有别名在线，核心绑定的旧串口不能继续用于下停止命令。
        查询失败时沿用 ``self.serial``，由调用方现有的设备缺失兜底处理。
        """
        try:
            from backend.core.serial_authority import get_serial_authority
            authority = self._authority or get_serial_authority()
            resolved = authority.resolve_runtime(self.config, self.serial)
            if getattr(resolved, "conflict", ""):
                self.logger.error("实际监听串口解析冲突：%s", resolved.conflict)
                return self.serial
            active = str(getattr(resolved, "serial", "") or self.serial)
            active = active.strip().replace("：", ":")
            return active or self.serial
        except Exception as e:
            self.logger.debug(
                "解析当前在线串口失败（沿用 %s）: %s", self.serial, e)
            return self.serial

    def _stop_core(self, core, context: str = "") -> None:
        """关闭 socket 并终止设备端 minitouch 进程（失败只记日志，不阻断流程）。

        与残留清理统一使用当前在线别名：若释放时在线串口已切换到候选别名
        （例如 ``emulator-5560 → 127.0.0.1:5561``），核心绑定的仍是旧串口，
        不向旧串口发停止命令；设备端旧进程交给下次初始化既有 ``kill → start``
        清理，避免用离线别名重复报错/误杀新核心。
        """
        if core is None:
            return
        active_serial = self._current_online_serial()
        if active_serial and active_serial != self.serial:
            self.logger.info(
                "停止 MiniTouch 服务跳过：当前在线串口为 %s，核心绑定旧串口 %s；"
                "留待下次初始化 kill+start 清理%s",
                active_serial, self.serial,
                f"（{context}）" if context else "")
            return
        try:
            core.stop()
        except Exception as e:
            if self._is_device_missing_error(e):
                # 设备刚断连/未被 adb 扫到：不是"释放逻辑坏了"，只是当前无法下发终止命令；
                # 下次控制实例初始化会 kill+start，无需吓用户的 WARNING。
                self.logger.info(
                    "停止 MiniTouch 服务跳过（设备暂不在 adb 列表：%s）%s",
                    e, f"（{context}）" if context else "")
            else:
                self.logger.warning(
                    f"停止 MiniTouch 服务失败{f'（{context}）' if context else ''}: {e}")

    def _detach_core(self, core) -> None:
        """**只**关闭本地 socket，不动设备端进程（重建/刷新用）。

        为什么不 `stop()`：`stop()` 会 `pkill minitouch`，而紧接着新建的
        `MiniTouchCore.__init__` 自己也会 kill+start。我们这条 kill 在 adb 忙时
        会晚几秒落地，把刚建好的新进程一起打死 —— 现场"重建后第一下能点、
        几秒后再点断线"的根因（2026-12-07，十三轮）。
        """
        if core is None:
            return
        if self._mt_core is core:
            self._mt_core = None
        client = getattr(core, "client", None)
        if client is not None:
            try:
                client.close()
            except Exception as e:
                self.logger.debug(f"关闭旧 socket 失败（忽略）: {e}")
        # 设备端进程留给新核心的 `__init__` 处理（kill → start 是连续调用，顺序可靠）
        control_health.report_fail("控制实例已解绑（准备重建）", "detach",
                                   serial=self.serial)

    def recover_now(self) -> bool:
        """启动/门禁等待期间主动恢复：忽略冷却，内部做多次握手重试。"""
        return self._reconnect(force=True)

    def _rebuild_core_once(self) -> None:
        """建核心 + 存活校验（失败时清理半初始化核心，交给上层重试）。"""
        self._build_core()
        if self._shutdown_requested.is_set():
            self._release_new_core_after_shutdown()
            raise RuntimeError("重建期间收到退出请求")
        if not self._verify_core_alive():
            # 握手通过不等于活着：新进程可能几秒内又被打死。
            raise RuntimeError("重建后存活校验失败（新连接立即断开）")
        # 延迟二次校验：现场出现过"重建成功 → 4~8 秒后新进程被（迟到的）kill
        # 打断"的情况。这里等一小会儿再发一次 commit，把"假成功"挡在门外。
        time.sleep(_REBUILD_SETTLE_CHECK)
        self._check_single_minitouch()
        if not self._verify_core_alive():
            raise RuntimeError("重建后连接在 %.1fs 内再次断开（疑似被其它实例顶掉）"
                               % _REBUILD_SETTLE_CHECK)

    def _reconnect(self, force: bool = False):
        with self._core_lock:
            if self._released or self._shutdown_requested.is_set():
                return False
            now = time.monotonic()
            # 退避：3 / 6 / 12 / 24 → 上限 30s。游戏加载期 minitouch 会被反复终止，
            # 没有冷却就会"点一次 kill 一次设备端进程"，形成重连风暴。
            cooldown = min(_RECONNECT_COOLDOWN_MAX,
                           _RECONNECT_COOLDOWN_BASE * (2 ** max(0, self._reconnect_streak - 1)))
            if (not force and self._reconnect_streak
                    and now - self._last_reconnect_at < cooldown):
                remain = cooldown - (now - self._last_reconnect_at)
                self.logger.debug("重连冷却中（剩 %.1fs，连续失败 %d 次），跳过本次重建",
                                  remain, self._reconnect_streak)
                return False
            try:
                self.logger.info("MiniTouch 连接异常，尝试重建控制实例...")
                old_core = self._mt_core
                # 顺序铁律（v0.17.49 修正）：抬起 → 等设备端执行完 → **解绑旧核心** →
                # 再建新核心。这里只关闭本地 socket，设备端进程交给新核心的
                # `MiniTouchCore.__init__`（kill → start 连续执行，顺序可靠）。
                old_lifted = self._lift_contacts_on(old_core)
                if old_lifted and old_core is not None:
                    time.sleep(_RELEASE_LIFT_SETTLE)
                self._detach_core(old_core)

                last_error = None
                for attempt in range(1, _REBUILD_ATTEMPTS + 1):
                    try:
                        # 第一次重建前也确认 adb 设备：10054 常伴随 adb transport
                        # 一起断开，直接 build 只会拿到没有上下文的 minidevice 异常。
                        # 这里允许重启 adb server / connect 候选端口（恢复场景优先）。
                        # 没有 self.adb 时说明是未完成初始化的替身/离线对象，
                        # 不能去碰真实 adb（单元回归会因此变慢且产生副作用）。
                        if getattr(self, "adb", None) is not None:
                            self._resolve_serial_if_needed()
                            self._wait_adb_device(timeout=5.0, allow_rescan=True)
                            self._resolve_serial_if_needed()
                        if attempt > 1:
                            time.sleep(_REBUILD_RETRY_INTERVAL)
                        self._rebuild_core_once()
                        last_error = None
                        break
                    except Exception as e:
                        last_error = e
                        self._discard_core()
                        if attempt >= _REBUILD_ATTEMPTS:
                            self._diagnose_minitouch_failure(
                                f"重建尝试 {attempt}/{_REBUILD_ATTEMPTS}")
                            raise
                        self.logger.warning(
                            "MiniTouch 重建第 %d/%d 次失败，%0.1fs 后重试: %s",
                            attempt, _REBUILD_ATTEMPTS, _REBUILD_RETRY_INTERVAL, e)
                if last_error is not None:
                    raise last_error
                if not old_lifted:
                    # 旧连接已断（命令发不出去）→ 设备端可能残留按下中的触点。
                    # 裸 evdev 清理要跑 getevent/dumpsys（秒级），放在重连热路径上
                    # 会把连点拖成「点一次卡几秒」，因此只挂起标记，由任务边界清理。
                    if touch_residue.mark_pending_cleanup(
                            self.serial, logger=self.logger,
                            reason="重连时旧连接抬起失败", config=self.config):
                        self.logger.warning(
                            "重建前旧连接已断开，触点抬起失败：设备端可能残留按下中的触点，"
                            "将在连点启动/结束、调度器启停等任务边界清理（不在连点中途阻塞）")
                self._reconnect_streak = 0
                self._last_reconnect_at = 0.0
                control_health.report_rebuild(True, serial=self.serial)
                # 重建 + 存活校验 + 二次握手都通过 = 输入通道已可用；
                # 不能只记 rebuilds，否则恢复流程等不到 ok 证据。
                control_health.report_ok("rebuild-handshake", serial=self.serial)
                self.logger.info("MiniTouch 重建成功")
                return True
            except Exception as e:
                self._reconnect_streak += 1
                self._last_reconnect_at = time.monotonic()
                control_health.report_rebuild(False, str(e), serial=self.serial)
                if self._reconnect_streak == _RECONNECT_ESCALATE_AFTER:
                    # 只打一条：之后靠冷却降频，避免刷屏
                    self.logger.error(
                        "MiniTouch 已连续 %d 次重建失败（当前冷却 %.0fs）。"
                        "疑似游戏加载/安全组件反复终止 minitouch；已降频重试，"
                        "执行中的任务会被监视器判定为「输入通道失效」并停止。",
                        self._reconnect_streak,
                        min(_RECONNECT_COOLDOWN_MAX,
                            _RECONNECT_COOLDOWN_BASE * (2 ** (self._reconnect_streak - 1))))
                else:
                    self.logger.warning("MiniTouch 重建失败（第 %d 次）: %s",
                                        self._reconnect_streak, e)
                # 只有连续失败到上限才彻底放弃实例；此前保持 ready=False 让调用方快失败，
                # 冷却结束后还能再试（否则一次偶发失败就把连点器永久打死）。
                if self._reconnect_streak >= _RECONNECT_GIVE_UP_AFTER:
                    self._released = True
                    self._unregister_active()
                    self.logger.error("MiniTouch 连续 %d 次重建失败，停止重试",
                                      self._reconnect_streak)
                return False

    def _mark_ok(self, source: str) -> None:
        """一次操作成功：健康上报 + 清空重建退避（说明通道又好了）。"""
        control_health.report_ok(source, serial=self.serial)
        if self._reconnect_streak:
            self.logger.info("输入通道恢复正常（此前连续重建失败 %d 次）",
                             self._reconnect_streak)
            self._reconnect_streak = 0
            self._last_reconnect_at = 0.0

    def _report_probe_failure(self, reason: str) -> None:
        """健康探针失败：写明确原因并上报健康总线（供 watchdog/恢复感知）。"""
        self.logger.warning("MiniTouch 健康探测失败（串口 %s）: %s",
                            self.serial or "未填写", reason)
        control_health.report_fail(reason, "probe", serial=self.serial)

    @staticmethod
    def _core_peer_closed(core) -> bool:
        """检查 core 的 socket 是否已收到对端 EOF/重置（不消费待读数据）。

        ``minidevice.MiniTouch.send`` 忽略 ``recv`` 返回值：对端关闭时 ``recv`` 可能
        返回 ``b""`` 而不抛异常。这里用 select + MSG_PEEK 区分：
        - 读就绪且 peek 为空 → 对端已关闭（EOF）；
        - 读就绪且 peek 有数据 → 仍有数据/存活，保持原样不消费；
        - 读不就绪 → 正常空闲连接；
        - 无 ``client`` 属性（测试替身/异常对象）→ 无法判断，交给 send 校验。
        """
        client = getattr(core, "client", None)
        if client is None:
            return False
        try:
            readable, _, _ = select.select([client], [], [], 0)
        except (OSError, ValueError):
            return True
        if not readable:
            return False
        try:
            data = client.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            return False
        except OSError:
            return True
        return data == b""

    def _query_minitouch_pids(self):
        """查询设备端 minitouch PID 列表；返回 ``(pids, 原因)``，无法查询时 pids=None。"""
        adb_obj = getattr(self, "adb", None)
        if adb_obj is None:
            return None, "无 adb 上下文（测试替身/离线对象）"
        try:
            out = adb_obj.shell("pidof minitouch") or ""
        except Exception as e:
            return None, f"pidof 查询失败: {e}"
        text = str(out).strip()
        if not text:
            return [], ""
        pids = [p for p in text.split() if p.isdigit()]
        if not pids:
            lower = text.lower()
            if any(mark in lower for mark in (
                    "not found", "inaccessible", "permission denied", "usage:")):
                return None, f"pidof 命令不可用: {text[:120]}"
            return None, f"pidof 输出无法解析: {text[:120]}"
        return pids, ""

    def _device_minitouch_probe(self, core):
        """校验设备端 minitouch 进程存活，并与握手 PID 对齐；返回 ``(ok, 原因)``。"""
        pids, query_error = self._query_minitouch_pids()
        if pids is None:
            # adb 查询失败/命令不可用属于“未知”，不能直接判死健康连接；
            # 保留前面 socket send/EOF 的判定结果，避免 adb 瞬断误触发重建。
            self.logger.debug("MiniTouch 健康探测跳过设备端进程校验: %s", query_error)
            return True, ""
        expected = str(getattr(core, "pid", "") or "").strip()
        if not pids:
            return False, "设备端无 minitouch 进程（pidof minitouch 为空）"
        if len(pids) > 1:
            return False, f"设备端存在多个 minitouch 进程: {' '.join(pids)}"
        if expected and expected not in pids:
            return False, (f"握手 PID {expected} 与设备端进程 {pids[0]} 不一致"
                           "（minitouch 可能已被杀/替换）")
        return True, ""

    def probe_alive(self) -> bool:
        """连点器会话启动/30s 巡检探针：socket + EOF + 设备端 minitouch 进程。

        - ``core.send("c\\n")`` 发无副作用 commit（保持原行为，兼容测试替身）；
        - ``_core_peer_closed`` 检测 recv 可能吞掉的 EOF/重置；
        - ``_device_minitouch_probe`` 用 ``pidof minitouch`` 与握手 PID 校验进程存活
          （adb 查询失败/命令不可用按未知处理，不误杀健康连接）；
        - 失败写 WARNING（含串口与原因）并 ``control_health.report_fail``，使
          watchdog 的 ``CONTROL_LOST`` 与既有恢复链路可见；成功清除健康失败状态。
        """
        with self._core_lock:
            if self._released or self._shutdown_requested.is_set():
                return False
            core = self._mt_core
            if core is None:
                return False
            if self._core_peer_closed(core):
                self._report_probe_failure("连接已断开（健康探测前检测到对端 EOF/重置）")
                return False
            try:
                core.send("c\n")
            except Exception as e:
                self._report_probe_failure(f"commit 发送失败: {e}")
                return False
            if self._core_peer_closed(core):
                self._report_probe_failure("连接已断开（commit 后检测到对端 EOF/重置）")
                return False
            ok, reason = self._device_minitouch_probe(core)
            if not ok:
                self._report_probe_failure(reason)
                return False
            expected = str(getattr(core, "pid", "") or "").strip()
            self.logger.debug("MiniTouch 健康探测通过（pid=%s%s）",
                              expected or "?", f", serial={self.serial}" if self.serial else "")
        control_health.report_ok("probe", serial=self.serial)
        return True

    def _verify_core_alive(self) -> bool:
        """重建后的存活校验：发一条 commit（``c``，无副作用），能发出去才算活。"""
        core = self._mt_core
        if core is None:
            return False
        try:
            core.send("c\n")
            return True
        except Exception as e:
            self.logger.warning("重建后存活校验失败（新连接不可用）: %s", e)
            return False

    def _check_single_minitouch(self) -> int:
        """确认设备端只有**一个** minitouch 进程，返回存活个数（-1=查不到）。

        为什么重要：每多一个实例就多一条 ``adb forward``，新实例的 forward 会顶掉旧
        实例的同一个本地端口，旧客户端随即收到 WinError 10053 —— 现场"点两下断一次、
        重建后好两下又断"的另一种成因就是设备端残留了多份进程。
        """
        pids, query_error = self._query_minitouch_pids()
        if pids is None:
            self.logger.debug("查询设备端 minitouch 进程失败: %s", query_error)
            return -1
        if len(pids) > 1:
            self.logger.warning(
                "设备端同时存在 %d 个 minitouch 进程（%s）：旧实例会顶掉端口转发，"
                "只保留最后启动的那个", len(pids), " ".join(pids))
        return len(pids)

    def _release_new_core_after_shutdown(self) -> None:
        """重建过程中收到退出请求：停掉刚建好的核心并置为已释放。"""
        core = self._mt_core
        self._mt_core = None
        self._stop_core(core, context="重建期间收到退出请求")
        self._released = True
        self._unregister_active()

    # ==================== 实现Control抽象基类必须方法 ====================
    @property
    def state(self) -> MiniTouchState:
        """当前状态（单一只读快照）。"""
        if self._released:
            return MiniTouchState.RELEASED
        if self._mt_core is None:
            return MiniTouchState.NO_CORE
        return MiniTouchState.READY

    @property
    def ready(self) -> bool:
        """Control约束：就绪状态（派生自 state）。"""
        return self.state is MiniTouchState.READY

    @property
    def core(self):
        """当前 minidevice 核心（未就绪时 None）。

        供连点器的「集中批量提交」直接投递整段命令流使用：批量提交需要绕过
        ``multi_tap``（它一次只发一个周期），但仍必须复用**同一个**核心实例与
        **同一把** ``_core_lock``，否则会与在途的 ``multi_tap`` / ``release``
        争用同一个 socket。
        """
        return self._mt_core

    @property
    def max_contacts(self) -> int:
        """设备端支持的最大同时触点数（未就绪时回退 1）。"""
        return int(getattr(self, "_max_contacts", 1) or 1)

    def tap_command_batch(self, raw_points, command: str):
        """把一段已构造好的 minitouch 命令流批量投递给设备（集中批量提交）。

        与 ``multi_tap`` 共用 ``_core_lock`` 与同一个核心，因此不会与在途的
        ``multi_tap`` / ``release`` 争用 socket。

        :param raw_points: 本次批量涉及的**原始**坐标列表，仅用于连接异常时打日志
        :param command: ``touch_batch.build_tap_batch`` 产出的完整命令流
        :return: True=已投递；False=未就绪/连接已断开（调用方按需重建）
        """
        if not self.ready:
            control_health.report_fail("控制实例未就绪（连点批次被丢弃）", "batch", serial=self.serial)
            return False
        with self._core_lock:
            core = self._mt_core
            if core is None:
                control_health.report_fail("控制实例为空（连点批次被丢弃）", "batch", serial=self.serial)
                return False
            try:
                core.send(command)
                self._mark_ok("batch")
                return True
            except Exception as e:
                if self._is_disconnect_error(e):
                    self._log_disconnect("batch", e)
                    control_health.report_fail("连接已断开（10053/10054）", "batch", serial=self.serial)
                    self._reconnect()
                    return False
                control_health.report_fail(f"批量投递异常: {e}", "batch", serial=self.serial)
                raise

    def convert_point(self, x, y):
        """对外暴露的坐标转换（含旋转补偿），供连点器批量提交使用。"""
        return self.__convert(x, y)

    @property
    def rotated(self):
        return self.orientation

    @property
    def screen_size(self):
        width, height = self.window_size[0], self.window_size[1]
        if width < height:
            return height, width
        return width, height

    def get_device_info(self):
        """获取设备信息"""
        self.abi = self.adb.getprop("ro.product.cpu.abi")  # 获取设备架构
        self.sdk = self.adb.getprop("ro.build.version.sdk")  # 获取设备sdk
        self.orientation = self.adb.rotation()  # 屏幕方向获取
        self.window_size = self.adb.window_size()
        self.width = self.window_size.width
        self.height = self.window_size.height
        self.logger.debug(
            f"屏幕方向:{self.orientation},屏幕宽度:{self.width},屏幕高度:{self.height}")

    def check_resolution(self):  # type: ignore[override]
        return int(self.screen_size[0] * 9) == int(self.screen_size[1] * 16)

    def detach(self) -> None:
        """解绑当前控制实例，**不杀设备端 minitouch**（供"重建前/定期刷新"使用）。

        与 ``release()`` 的区别：``release()`` 是"这一轮结束了"，要 kill 设备端进程并
        清理残留触点；``detach()`` 只是"我马上要建一个新的"，设备端进程交给新核心的
        ``__init__``（kill → start 连续执行，顺序可靠）。多 kill 一次反而会把新进程
        打断（见 ``_detach_core`` 的说明）。
        """
        with self._core_lock:
            if self._released:
                return
            self._released = True
            core = self._mt_core
            lifted = self._lift_contacts_on(core)
            if lifted and core is not None:
                time.sleep(_RELEASE_LIFT_SETTLE)
            self._detach_core(core)
        if not lifted:
            if touch_residue.mark_pending_cleanup(
                    self.serial, logger=self.logger,
                    reason="解绑控制实例时抬起失败", config=self.config):
                self.logger.warning(
                    "解绑控制实例前触点抬起失败：设备端可能残留按下中的触点，"
                    "将在任务边界清理")
        self._unregister_active()
        self.logger.info("MiniTouch 已解绑（设备端进程交给新实例接管）")

    def _wait_adb_device(self, timeout: float = 3.0,
                         allow_rescan: bool = False) -> bool:
        """短等待 adb 重新发现本设备（仅重建/恢复路径使用）。

        2026-12-09 现场：一次重建失败后 cooldown 期间 gate 仍继续点击/重连，
        但设备偶发从 ``adb devices`` 消失；这里用既有 ``ensure_adb_device``
        做短等待。控制失效恢复（10054/重建）由全局 AdbSupervisor 协调，允许
        重启 adb server / connect 候选端口；**普通释放路径不再调用本方法**，
        避免设备已断时再次触发重扫把退出拖长或打断其它配置。
        """
        try:
            return bool(ensure_adb_device(
                self.serial, self.logger, timeout=max(0.5, float(timeout)),
                allow_rescan=allow_rescan, allow_rescan_when_empty=True))
        except Exception as e:
            self.logger.debug("等待 adb 设备失败: %s", e)
            return False

    def release(self):
        """释放控制实例：抬起全部触点 → 关闭 socket → 终止设备端 minitouch。

        整段在 ``_core_lock`` 内完成，避免与在途 ``multi_tap`` 争用同一 socket；
        抬起与 kill 之间留 ``_RELEASE_LIFT_SETTLE`` 让设备端把抬起命令执行完，
        否则 slot 会永久停在按下态。

        **释放路径不做 ADB 等待/重扫/kill-server，也不执行裸 evdev 残留清理**：
        抬起失败只复用 ``touch_residue.mark_pending_cleanup`` 挂起，交给任务边界
        （调度器停止/启动自检、连点前后等）统一处理；避免 socket 已断后再次
        触发 adb 重扫把退出拖长，也避免与 ``StopSequence`` 重复清理。
        """
        with self._core_lock:
            if self._released:
                self._unregister_active()
                return
            self._shutdown_requested.set()
            self._released = True
            core = self._mt_core
            self._mt_core = None
            lifted = self._lift_contacts_on(core)
            if core is not None and lifted:
                time.sleep(_RELEASE_LIFT_SETTLE)
                self._stop_core(core, context="释放")
            elif core is not None:
                # 抬起失败/连接已断开：不等待 adb、不重扫、不尝试用旧串口发停止命令；
                # 设备端残留进程交给下次初始化既有 kill→start，触点残留交给边界清理。
                self.logger.info(
                    "释放控制实例：抬起触点失败，跳过设备端进程终止与 ADB 等待；"
                    "已挂起残留清理，交由下次任务边界处理")
        if not lifted:
            touch_residue.mark_pending_cleanup(
                self.serial, logger=self.logger,
                reason="释放控制实例时抬起失败", config=self.config)
        self._unregister_active()
        self.logger.info("MiniTouch 已完全释放")
        # 释放后"没人在用控制通道"：把健康状态清零，否则上一轮的失效状态
        # 会被下一轮启动的监视器立刻判成 CONTROL_LOST。
        control_health.reset(self.serial)
        self._reconnect_streak = 0
        self._last_reconnect_at = 0.0

    def up_all_contacts(self) -> bool:
        """抬起全部触点；失败时用裸 evdev 兜底清理。

        注意：只有「按下触点的那个连接」发出的 ``u`` 才有效，所以这里必须在
        当前核心上发送（而不是新建实例后发送）。

        :return: True=触点已抬起（或兜底清理成功）
        """
        with self._core_lock:
            lifted = self._lift_contacts_on(self._mt_core)
        if not lifted:
            lifted = self._cleanup_stale_contacts("抬起全部触点失败")
        return lifted

    # ==================== 核心触摸方法（直接转发minidevice实现） ====================
    def click(self, x: int, y: int, duration: int = 100):
        """
        单点点击（满足Control约束 + 兼容原有接口）
        :param x: X坐标
        :param y: Y坐标
        :param duration: 点击时长(ms)，minidevice默认100
        """
        if not self.ready:
            # 以前这里直接 return：任务会一直"点"，屏幕上什么都不发生，
            # 也没有任何人知道。现在上报健康总线，监视器据此停任务。
            control_health.report_fail("控制实例未就绪（已断开或正在重建）", "click", serial=self.serial)
            return False
        with self._core_lock:
            core = self._mt_core
            if core is None:
                control_health.report_fail("控制实例为空", "click", serial=self.serial)
                return False
            try:
                core.click(x, y, duration)
                self._mark_ok("click")
                return True
            except Exception as e:
                if self._is_disconnect_error(e):
                    # 10054 常见于 ADB server / minitouch socket 被对端强制关闭。
                    # 立即触发一次重建（内部有退避），并返回失败让上层快失败；
                    # 不再把底层 socket 异常一路抛成每帧 WARNING。
                    self._log_disconnect("click", e)
                    control_health.report_fail("连接已断开（10053/10054）", "click", serial=self.serial)
                    self._reconnect()
                    return False
                control_health.report_fail(f"点击异常: {e}", "click", serial=self.serial)
                raise

    def swipe(self,
              start_coordinate: Tuple[int, int],
              end_coordinate: Tuple[int, int],
              duration: float = 1.0):
        """
        单指滑动
        :param start_coordinate: 起点 (x1,y1)
        :param end_coordinate: 终点 (x2,y2)
        :param duration: 滑动总时长（秒！！！） 传1=1秒，传2=2秒
        """
        if not self.ready:
            control_health.report_fail("控制实例未就绪（滑动被丢弃）", "swipe", serial=self.serial)
            return False
        with self._core_lock:
            core = self._mt_core
            if core is None:
                control_health.report_fail("控制实例为空（滑动被丢弃）", "swipe", serial=self.serial)
                return False
            points = []
            total_ms = 0
            try:
                x1, y1 = start_coordinate
                x2, y2 = end_coordinate

                total_ms = int(duration * 1000)
                TOTAL_STEPS = int(total_ms / 16)

                # 生成均匀滑动路径
                points = []
                for i in range(TOTAL_STEPS + 1):
                    ratio = i / TOTAL_STEPS
                    x = int(x1 + (x2 - x1) * ratio)
                    y = int(y1 + (y2 - y1) * ratio)
                    points.append((x, y))

                core.swipe(points, total_ms)
                # self.logger.debug(f"滑动: {start_coordinate} -> {end_coordinate} | 总时长:{duration}s")
                time.sleep(duration * 1.1)
                self._mark_ok("swipe")
                return True
            except Exception as e:
                if self._is_disconnect_error(e):
                    self._log_disconnect("swipe", e)
                    control_health.report_fail("连接已断开（10053/10054）", "swipe", serial=self.serial)
                    self._reconnect()
                    return False
                raise

    # ==================== 复用ADB实现Control其他抽象方法 ====================
    def app_stop(self, package_name: str):
        self.adb.app_stop(package_name)

    def app_start(self, package_name: str):
        """启动应用（统一走 runtime.app_launcher，兼容 Android 14 无 monkey）。

        旧实现 ``self.adb.app_start()`` 最终调用 ``monkey``，且 adbutils
        ``shell()`` 不检查退出码 → Android 14 上静默失败；这里改为显式返回/抛错，
        让启动门禁、恢复 L2 与任务层能感知失败。
        """
        from backend.runtime.app_launcher import launch_app

        ok, message = launch_app(self.serial, package_name)
        if not ok:
            self.logger.warning("启动应用失败: %s", message)
            raise RuntimeError(message)
        self.logger.info("启动应用成功: %s", message)

    def current_app(self):  # type: ignore[override]
        front_app = self.adb.app_current()
        return {"package": front_app.package, "activity": front_app.activity}

    def input(self, input_text: str):
        self.adb.send_keys(input_text)

    def press_key(self, key: int | str):
        self.adb.keyevent(key)

    def touch_down(self, x: int, y: int):
        """Control约束：按下（基于minitouch指令封装）"""
        if not self.ready:
            return
        x, y = self.__convert(x, y)
        with self._core_lock:
            core = self._mt_core
            if core is None:
                return
            try:
                core.send(f"d 0 {x} {y} {self.max_pressure}\nc")
            except Exception as e:
                if self._is_disconnect_error(e):
                    self._reconnect()
                    return
                raise

    def touch_up(self, x: int, y: int):
        """Control约束：抬起"""
        if not self.ready:
            return
        x, y = self.__convert(x, y)
        with self._core_lock:
            core = self._mt_core
            if core is None:
                return
            try:
                core.send("u 0\nc")
            except Exception as e:
                if self._is_disconnect_error(e):
                    self._reconnect()
                    return
                raise

    def long_press(self, x: int, y: int, duration: float):
        """Control约束：长按"""
        if not self.ready:
            return

        start_time = time.perf_counter()

        hold_ms = max(0, int(duration * 1000))
        x, y = self.__convert(x, y)
        with self._core_lock:
            core = self._mt_core
            if core is None:
                return
            builder = CommandBuilder()
            builder.down(0, int(x), int(y), self.max_pressure)
            builder.commit()
            if hold_ms > 0:
                builder.wait(hold_ms)
            builder.up(0)
            builder.commit()
            try:
                builder.publish(core)
            except Exception as e:
                if self._is_disconnect_error(e):
                    self._reconnect()
                    return
                raise
        time.sleep(duration * 1.2 - (time.perf_counter() - start_time))

    def multi_tap(self,
                  points: List[List[int]],
                  pressure: int = 100,
                  duration: float = 0.1):
        """
        多点同时点击（使用 CommandBuilder）
        :param points: 坐标列表 [[x1,y1], [x2,y2], ...]
        :param pressure: 按压力度（默认100）
        :param duration: 按下持续时间（秒）
        """
        if not self.ready:
            return

        with self._core_lock:
            core = self._mt_core
            if core is None:
                return
            # 限制触点数量并进行坐标边界保护
            points = points[:self.max_contacts]
            points = [
                list(map(int, self.__convert(point[0], point[1])))
                for point in points
            ]

            builder = CommandBuilder()
            # 1. 同时按下所有点
            for idx, (x, y) in enumerate(points):
                builder.down(idx, x, y, pressure)
            builder.commit()  # 提交，使所有按下同时生效

            # 2. 等待指定时长
            builder.wait(int(duration * 1000))

            # 3. 同时抬起所有点
            for idx in range(len(points)):
                builder.up(idx)
            builder.commit()  # 提交，使所有抬起同时生效

            # 4. 发送命令到设备（self._mt_core 有 send 方法）
            try:
                builder.publish(core)
            except Exception as e:
                if self._is_disconnect_error(e):
                    self._reconnect()
                    return
                raise

    def __convert(self, x, y):
        if self.rotated == 0:
            pass
        elif self.rotated == 1:
            x, y = self.screen_size[1] - y, x
        elif self.rotated == 2:
            x, y = self.screen_size[0] - x, self.screen_size[1] - y
        elif self.rotated == 3:
            x, y = y, self.screen_size[0] - x
        return x, y

    def __del__(self):
        if hasattr(self, '_released') and not self._released:
            self.release()


if __name__ == "__main__":
    mt = MiniTouch(None, None, "emulator-5558")
    mt.long_press(300, 100, 1)
