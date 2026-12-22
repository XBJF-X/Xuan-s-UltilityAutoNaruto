# -*- coding: utf-8 -*-
"""adb server 预热（消除「程序刚启动后第一次点启动调度器」的假失败）。

背景
----
程序退出时会执行 ``adb kill-server``（issue #4：避免退出后残留 adb 进程），
于是下次启动第一次访问 adb 要付**server 冷启动 + 本机模拟器端口扫描**的代价。
本机实测（雷电 9 的 ``emulator-5560``）：

    冷启动 → 设备出现在 ``adb devices`` 需要 3.0~5.5s

这段时间里 ``adb devices`` 返回空列表，于是任何"就绪判定"都会误判成设备不在线：

- 预检 ``api/scheduler.py: _precheck_serial`` 只等 5s 且禁止重启 server →
  假报"串口未在 adb 设备列表中发现"，前端 ``useSchedulerControl`` 直接拦下、
  连 start 都不发；
- ``SchedulerService.start()`` 在 ``device.device_ready == False`` 时零重试 → 400。

``log/Main.log`` 里这类假失败累计 54 次（其中 44 次 adb 列表完全为空）、
``400 启动失败`` 31 次。

本模块在**程序启动时**（后端 lifespan）就把 adb server 拉起来并触发端口扫描，
等用户点"启动调度器"时 adb 已经是热的。全部异步、幂等、失败只 WARNING：

- ``warm_up_async()``：起 daemon 线程预热（启动路径只调它，绝不阻塞）；
- ``warm_up()``：同步预热（测试/诊断用），幂等；
- ``snapshot()``：供日志与回归脚本观察状态；
- ``collect_config_serials()``：从 ``config/*.json`` 收集 ``ip:port`` 串口，
  预热时顺手 ``adb connect``（幂等，失败只 debug）。

不在这里处理"退出时是否 kill-server"：那是 issue #4 的既有语义（用户明确要
避免残留 adb 进程），预热就是它的对价。
"""
from __future__ import annotations

import logging
import re
import socket
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

import xuan_process as xp

logger = logging.getLogger("ADBKeeper")

# adb server 默认监听端口（adb 客户端自动拉起 server 时用这个端口）
ADB_SERVER_HOST = "127.0.0.1"
ADB_SERVER_PORT = 5037

# 单次 adb 子进程超时：start-server 很快；devices 要等端口扫描（实测 3~5.5s）
START_SERVER_TIMEOUT = 15.0
DEVICES_TIMEOUT = 25.0
CONNECT_TIMEOUT = 5.0

# ip:port 串口（emulator-xxxx 由 server 扫描本机端口自动发现，不需要 connect）
_IP_PORT_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}:\d+$")

_lock = threading.Lock()
_warming = False
_warmed = False
_server_was_running = False
_last_error = ""
_last_elapsed = 0.0
_last_at: Optional[float] = None
_last_devices: List[str] = []


def adb_server_listening(host: str = ADB_SERVER_HOST, port: int = ADB_SERVER_PORT,
                         timeout: float = 0.3) -> bool:
    """adb server 是否已在监听（判断"server 是不是本来就有人起着"）。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _run_adb(*args: str, timeout: float) -> subprocess.CompletedProcess:
    """执行一条 adb 命令（统一使用项目自带 adb）。

    失败由调用方处理；这里只负责把路径与超时定好，避免各处重复。
    """
    from backend.runtime.adb_env import build_adb_command
    cmd = build_adb_command(*args)
    if not cmd:
        raise FileNotFoundError("adb 不可用")
    return xp.run_hidden(
        cmd,
        capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout)


class AdbCommandError(RuntimeError):
    """adb 返回非零返回码或输出无法解析。"""


def parse_device_rows(output: str) -> list[tuple[str, str]]:
    """解析 ``adb devices`` 为 ``[(serial, state), ...]``（忽略表头/空行/daemon 行）。"""
    rows: list[tuple[str, str]] = []
    for line in (output or "").splitlines():
        line = line.strip()
        if not line or line.lower().startswith("list of devices"):
            continue
        if line.startswith("*") or line.lower().startswith("adb server"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            rows.append((parts[0], parts[1]))
    return rows


def parse_devices(output: str) -> List[str]:
    """仅返回状态为 ``device`` 的在线串口（offline/unauthorized 不算在线）。"""
    return [serial for serial, state in parse_device_rows(output) if state == "device"]


def _probe_states(timeout: float = DEVICES_TIMEOUT) -> dict[str, str]:
    result = _run_adb("devices", timeout=timeout)
    rc = int(getattr(result, "returncode", 1) or 0)
    if rc != 0:
        detail = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
        raise AdbCommandError(f"adb devices 返回码 {rc}: {detail}")
    return dict(parse_device_rows(getattr(result, "stdout", "") or ""))


def _rows_probe() -> list[tuple[str, str]]:
    return [(serial, state) for serial, state in _probe_states().items()]


def collect_config_serials() -> List[str]:
    """通过 ConfigService 只读收集 ``ip:port`` 形式串口（预热 adb connect）。"""
    try:
        from backend.services.config_service import get_config_service
        svc = get_config_service()
        items = svc.list_configs()
    except Exception as e:
        logger.debug("读取配置服务失败，跳过 adb connect 预热: %s", e)
        return []

    serials: List[str] = []
    for item in items:
        config_id = str((item or {}).get("id") or "")
        if not config_id:
            continue
        try:
            cfg = svc.get_config(config_id)
            if cfg is None:
                continue
            serial = str(cfg.get_config("串口", "") or "").strip().replace("：", ":")
        except Exception as e:
            logger.debug("读取配置 %s 串口失败（跳过）: %s", config_id, e)
            continue
        if serial and _IP_PORT_RE.match(serial) and serial not in serials:
            serials.append(serial)
    return serials


def is_warming() -> bool:
    """后台预热是否仍在进行（预检可据此短暂等待，而不是并发抢着起 server）。"""
    with _lock:
        return _warming


def is_warmed() -> bool:
    with _lock:
        return _warmed


def snapshot() -> Dict[str, Any]:
    """当前状态快照（日志 / 回归脚本用）"""
    with _lock:
        return {
            "warming": _warming,
            "warmed": _warmed,
            "server_was_running": _server_was_running,
            "elapsed": _last_elapsed,
            "error": _last_error,
            "at": _last_at,
            "devices": list(_last_devices),
        }


def reset_for_tests() -> None:
    """清空模块状态（仅回归脚本使用，避免用例间互相污染）。"""
    global _warming, _warmed, _server_was_running, _last_error
    global _last_elapsed, _last_at, _last_devices
    with _lock:
        _warming = False
        _warmed = False
        _server_was_running = False
        _last_error = ""
        _last_elapsed = 0.0
        _last_at = None
        _last_devices = []


def warm_up(force: bool = False, connect_serials: bool = True,
            timeout: float = 30.0, wait_first_device: float = 6.0) -> bool:
    """同步预热 adb（幂等）。返回 True 表示 server 可用且设备列表已刷新。

    幂等性：已预热过直接返回 True；正在预热时第二次调用直接返回 False（不排队等），
    避免启动路径被另一个调用拖住。

    Args:
        force: 忽略"已预热"标记重新执行（测试/诊断用）
        connect_serials: 是否对 ``config/*.json`` 里的 ``ip:port`` 串口执行 adb connect
        timeout: 整个预热流程的软预算（秒）。超时后仍会写状态，只是记 WARNING；
            真正的子进程超时由 START_SERVER_TIMEOUT / DEVICES_TIMEOUT 控制。
        wait_first_device: 设备列表为空时，最多再等多少秒让它出现。刚起的 adb server
            端口扫描是**异步**的，``adb devices`` 可能立刻返回空列表（本机实测：
            预热 2.7s 报"设备 0 个"，几秒后 ``emulator-5560`` 才出现）。0 表示不等。
    """
    global _warming, _warmed, _server_was_running
    global _last_error, _last_elapsed, _last_at, _last_devices

    with _lock:
        if _warmed and not force:
            return True
        if _warming and not force:
            return False
        _warming = True

    started = time.monotonic()
    ok = False
    error = ""
    devices: List[str] = []
    try:
        # 先记录"server 是不是本来就有人起着"（纯诊断：退出清理语义不变）
        _server_was_running = adb_server_listening()

        try:
            result = _run_adb("start-server", timeout=START_SERVER_TIMEOUT)
            rc = int(getattr(result, "returncode", 1) or 0)
            if rc != 0:
                raise AdbCommandError(f"返回码 {rc}")
        except FileNotFoundError as e:
            error = f"未找到 adb 可执行文件: {e}"
            logger.warning("adb 预热跳过：%s", error)
            return False
        except subprocess.TimeoutExpired:
            error = f"adb start-server 超过 {START_SERVER_TIMEOUT:.0f}s 未返回"
            logger.warning("adb 预热失败：%s", error)
            return False
        except Exception as e:
            error = f"adb start-server 异常: {type(e).__name__}: {e}"
            logger.warning("adb 预热失败：%s", error)
            return False

        # 关键一步：devices 让 server 开始/完成本机模拟器端口扫描；只信 device 状态。
        try:
            states = _probe_states()
        except subprocess.TimeoutExpired:
            error = f"adb devices 超过 {DEVICES_TIMEOUT:.0f}s 未返回"
            logger.warning("adb 预热未完成：%s", error)
            return False
        except Exception as e:
            error = f"adb devices 异常: {type(e).__name__}: {e}"
            logger.warning("adb 预热失败：%s", error)
            return False

        if connect_serials:
            for serial in collect_config_serials():
                if states.get(serial) == "device":
                    continue
                try:
                    connected = _run_adb("connect", serial, timeout=CONNECT_TIMEOUT)
                    crc = int(getattr(connected, "returncode", 1) or 0)
                    if crc != 0:
                        logger.debug("adb connect %s 返回码 %s（忽略）", serial, crc)
                    else:
                        logger.debug("adb connect %s（预热）", serial)
                except Exception as e:
                    logger.debug("adb connect %s 失败（忽略）: %s", serial, e)

        devices = [serial for serial, state in states.items() if state == "device"]
        if not devices and float(wait_first_device) > 0:
            from backend.core.serial_authority import wait_adb_serials_stable
            stable = wait_adb_serials_stable(
                _rows_probe, wait_seconds=max(0.0, float(wait_first_device)),
                poll_seconds=0.5, settle_seconds=0.5)
            if stable:
                try:
                    states = _probe_states()
                except Exception as e:
                    error = f"adb devices 等待后查询失败: {e}"
                    logger.warning("adb 预热失败：%s", error)
                    return False
                devices = [serial for serial, state in states.items() if state == "device"]
        if not devices:
            error = "adb devices 中没有任何 device 状态的在线设备"
            logger.warning("adb 预热未成功：%s", error)
            return False
        ok = True
        return True
    finally:
        elapsed = time.monotonic() - started
        with _lock:
            _warming = False
            _warmed = _warmed or ok
            _last_error = error
            _last_elapsed = elapsed
            _last_at = time.time()
            _last_devices = devices
        if ok:
            if elapsed > max(timeout, 0.0):
                logger.warning(
                    "adb 预热耗时 %.1fs（超过软预算 %.0fs），设备 %d 个；"
                    "首次启动调度器可能仍要重试", elapsed, timeout, len(devices))
            else:
                logger.info(
                    "adb server 已预热（%.1fs，server 原本%s，设备 %d 个: %s）",
                    elapsed, "已在运行" if _server_was_running else "未运行",
                    len(devices), "、".join(devices) or "无")


def warm_up_async(connect_serials: bool = True) -> bool:
    """在 daemon 线程里预热 adb（启动路径专用，不阻塞、不抛异常）。

    Returns:
        True=已启动预热线程；False=已有线程在跑或已预热过（都无需重复启动）。
    """
    with _lock:
        busy = _warming or _warmed
    if busy:
        return False

    def _worker() -> None:
        try:
            warm_up(connect_serials=connect_serials)
        except Exception as e:
            # 预热的任何异常都不允许影响程序启动（外部依赖不可控的降级）
            logger.warning("adb 预热线程异常（忽略）: %s", e)

    try:
        threading.Thread(target=_worker, name="ADBWarmUp", daemon=True).start()
        return True
    except Exception as e:
        logger.warning("adb 预热线程启动失败（忽略）: %s", e)
        return False


__all__ = [
    "ADB_SERVER_HOST", "ADB_SERVER_PORT",
    "adb_server_listening", "collect_config_serials", "is_warmed", "is_warming",
    "parse_devices", "reset_for_tests", "snapshot", "warm_up", "warm_up_async",
]
