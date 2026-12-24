# -*- coding: utf-8 -*-
"""串口事实与解析的唯一权威入口（2026-12-23：仅实际监听端口 + ADB 状态）。

分层：

- 事实：``discover_process_bindings()`` 只收集“已识别 VM 进程 + 实际 LISTEN
  TCP 端口”；管理器运行标记、无端口进程、实例索引推算均不作为串口所有权；
- 解析：``resolve_target(config)`` → ``EmulatorTarget`` 快照（family/index、
  实际监听串口、ADB 在线别名、真实监听冲突/未就绪说明）；
- 缓存：进程监听事实（短 TTL）与 ADB 状态分开缓存；模拟器启停/ADB 重置后
  ``invalidate``；
- 运行时重解析：``resolve_runtime`` 每次以最新实际监听串口为准，不再凭
  预期串口或 +1 候选猜测；
- “其他/手动串口”仍使用配置串口 + ADB 在线状态。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from backend.core.emulator_env import KIND_LD, KIND_OTHER
from backend.core.emulator_ports import (
    EmulatorBinding,
    EmulatorTarget,
    config_target_identity,
    resolve_target_from_facts,
)

logger = logging.getLogger("SerialAuthority")

#: 默认事实 TTL（秒）：进程监听事实短缓存；ADB 需要及时反映上线。
DEFAULT_PROCESS_TTL = 1.0
DEFAULT_ADB_TTL = 0.75
#: launch-chain 轮询与串口列表稳定等待的默认参数
ADB_WAIT_POLL_SECONDS = 0.25
ADB_WAIT_SETTLE_SECONDS = 1.0


@dataclass(frozen=True)
class RuntimeResolution:
    """MiniTouch 重连/端口漂移时的运行时串口解析结果。"""

    serial: str = ""
    conflict: str = ""
    note: str = ""
    changed: bool = False
    target: Optional[EmulatorTarget] = None


def wait_adb_serials_stable(fetch_states: Callable[[], list[tuple[str, str]]],
                            wait_seconds: float, poll_seconds: float,
                            settle_seconds: float = ADB_WAIT_SETTLE_SECONDS,
                            ) -> list[str]:
    """等待 adb 设备状态稳定并返回在线 serials。

    ``fetch_states`` 返回 ``[(serial, state), ...]``。deadline 从第一次查询
    返回后开始；所有可见设备均为 device 且数量稳定 ``settle_seconds`` 才
    返回；存在长期 offline 时超时返回已在线项。
    """
    deadline: float | None = None
    last_online: list[str] = []
    all_ready_since: float | None = None
    last_count = -1
    while True:
        try:
            rows = list(fetch_states())
        except Exception:
            rows = []
        now = time.monotonic()
        if deadline is None:
            deadline = now + max(0.0, float(wait_seconds))
        online = [str(serial) for serial, state in rows if state == "device"]
        if online:
            last_online = online
        all_ready = bool(rows) and all(
            state == "device" for _serial, state in rows)
        if all_ready:
            if len(online) != last_count:
                last_count = len(online)
                all_ready_since = now
            elif (all_ready_since is not None
                  and now - all_ready_since >= max(0.0, float(settle_seconds))):
                return online
        else:
            all_ready_since = None
            last_count = -1
        if now >= deadline:
            return last_online
        time.sleep(max(0.05, float(poll_seconds)))


def _default_process_probe() -> list[EmulatorBinding]:
    """进程 + 实际监听端口绑定（不启动任何管理器命令）。"""
    from backend.core import emulator_ports

    return emulator_ports.discover_process_bindings()


def _default_ld_process_probe(install_path: str) -> list[EmulatorBinding]:
    """LD 常规进程扫描缺失时的 PID 兜底；仍只认 PID 的真实 LISTEN。"""
    from backend.core import emulator_ports

    return emulator_ports.discover_ld_manager_bindings(str(install_path or ""))


def _default_adb_probe() -> dict[str, str]:
    from backend.core.legacy.Control.adb_bootstrap import adb_device_states

    return adb_device_states()


def _default_adb_rows_probe() -> list[tuple[str, str]]:
    from adbutils import adb

    return [(str(item.serial), str(item.state)) for item in adb.list()]


def target_snapshot_dict(target: EmulatorTarget) -> dict:
    """TargetSnapshot 的稳定 JSON 结构（API/UI/诊断共用）。"""
    return {
        "ok": not bool(getattr(target, "conflict", "")),
        "family": str(getattr(target, "family", "") or ""),
        "family_label": str(getattr(target, "family_label", "")
                            or getattr(target, "family", "") or ""),
        "instance_index": int(getattr(target, "index", 0) or 0),
        "configured_serial": str(getattr(target, "configured_serial", "") or ""),
        "actual_serial": str(getattr(target, "actual_serial", "") or ""),
        "serial": str(getattr(target, "actual_serial", "") or ""),
        "manual": bool(getattr(target, "manual", False)),
        "serial_source": str(getattr(target, "serial_source", "") or ""),
        "running": bool(getattr(target, "running", False)),
        "running_source": str(getattr(target, "running_source", "") or ""),
        "adb_online": bool(getattr(target, "adb_online", False)),
        "online_serial": str(getattr(target, "online_serial", "") or ""),
        "adb_ready": bool(getattr(target, "adb_online", False)
                          and not getattr(target, "conflict", "")),
        "verified": bool(getattr(target, "verified", False)),
        "conflict": str(getattr(target, "conflict", "") or ""),
        "note": str(getattr(target, "note", "") or ""),
        "aliases": list(getattr(target, "aliases", ()) or ()),
        "observed_at": float(getattr(target, "observed_at", 0.0) or 0.0),
        "snapshot_id": str(getattr(target, "snapshot_id", "") or ""),
    }


class SerialAuthority:
    """串口事实/解析/缓存的权威入口（一个实例在进程内共享；测试可独立创建）。"""

    def __init__(self, *,
                 process_probe: Optional[Callable[[], Any]] = None,
                 ld_process_probe: Optional[Callable[[str], Any]] = None,
                 adb_probe: Optional[Callable[[], Any]] = None,
                 adb_rows_probe: Optional[Callable[[], Any]] = None,
                 process_ttl: float = DEFAULT_PROCESS_TTL,
                 adb_ttl: float = DEFAULT_ADB_TTL,
                 clock: Optional[Callable[[], float]] = None,
                 logger_: Optional[logging.Logger] = None) -> None:
        self._process_probe = process_probe or _default_process_probe
        if ld_process_probe is not None:
            self._ld_process_probe = ld_process_probe
        elif process_probe is None:
            self._ld_process_probe = _default_ld_process_probe
        else:
            # 测试/调用方注入纯进程探针时保持无额外 I/O。
            self._ld_process_probe = None
        self._adb_probe = adb_probe or _default_adb_probe
        self._adb_rows_probe = adb_rows_probe or _default_adb_rows_probe
        self._process_ttl = max(0.0, float(process_ttl))
        self._adb_ttl = max(0.0, float(adb_ttl))
        self._clock = clock or time.monotonic
        self.logger = logger_ or logger
        self._cache: dict[str, tuple[float, Any]] = {}
        self._cache_lock = threading.RLock()
        self._probe_locks = {
            "process": threading.Lock(),
            "adb": threading.Lock(),
        }
        self._snapshot_lock = threading.Lock()
        self._snapshot_seq = 0

    # ---------------------------------------------------------------- 事实缓存
    def _cached(self, name: str, ttl: float, probe: Callable[[], Any],
                *, force: bool = False, empty: Any) -> Any:
        """按来源缓存探测结果；force 时也做单飞合并（并发请求只探一次）。"""
        requested_at = self._clock()
        if not force:
            with self._cache_lock:
                entry = self._cache.get(name)
                if entry is not None and requested_at - entry[0] < ttl:
                    return entry[1]
        with self._cache_lock:
            lock = self._probe_locks.setdefault(name, threading.Lock())
        with lock:
            with self._cache_lock:
                entry = self._cache.get(name)
                now = self._clock()
                if not force and entry is not None and (now - entry[0]) < ttl:
                    return entry[1]
            try:
                value = probe()
            except Exception as e:
                self.logger.debug("串口事实探针 %s 失败（降级为空）: %s", name, e)
                value = empty
            if name == "process" or name.startswith("ld_process:"):
                value = list(value or [])
            elif name == "adb":
                value = dict(value or {})
            with self._cache_lock:
                self._cache[name] = (self._clock(), value)
            return value

    def invalidate(self, scope: str = "all", reason: str = "") -> None:
        """失效缓存；emulator 启停/配置保存/ADB 重置后调用。"""
        names = ("process", "adb") if scope in ("all", "") else (scope,)
        with self._cache_lock:
            for name in list(self._cache):
                if name in names or ("process" in names
                                     and name.startswith("ld_process:")):
                    self._cache.pop(name, None)
        if reason:
            self.logger.debug("串口权威缓存已失效: scope=%s reason=%s", scope, reason)

    def _finish(self, target: EmulatorTarget, observed_at: float | None = None
                ) -> EmulatorTarget:
        now = self._clock() if observed_at is None else observed_at
        with self._snapshot_lock:
            self._snapshot_seq += 1
            seq = self._snapshot_seq
        target.observed_at = float(now)
        target.snapshot_id = f"{seq}-{int(float(now) * 1000)}"
        return target

    # ---------------------------------------------------------------- 解析
    def resolve_target(self, config, *, force: bool = False,
                       force_process: bool = False,
                       force_adb: bool = False) -> EmulatorTarget:
        """解析一个配置的完整目标快照（唯一生产解析入口）。"""
        if config is None:
            return self._finish(resolve_target_from_facts(None, [], {}))
        family = config_target_identity(config)[0]
        if family == KIND_OTHER:
            states = self._cached(
                "adb", self._adb_ttl, self._adb_probe,
                force=force or force_adb, empty={})
            return self._finish(resolve_target_from_facts(config, [], states))

        process = self._cached(
            "process", self._process_ttl, self._process_probe,
            force=force or force_process, empty=[])
        states = self._cached(
            "adb", self._adb_ttl, self._adb_probe,
            force=force or force_adb, empty={})
        target = resolve_target_from_facts(config, list(process), states)
        if (family == KIND_LD and self._ld_process_probe is not None
                and not target.running and not target.conflict):
            try:
                install_path = str(
                    config.get_config("雷电安装路径", "") or "").strip()
            except Exception as e:
                install_path = ""
                self.logger.debug("读取雷电安装路径失败（跳过 PID 兜底）: %s", e)
            if install_path:
                key = "ld_process:" + os.path.normcase(install_path)
                extra = self._cached(
                    key, self._process_ttl,
                    lambda path=install_path: self._ld_process_probe(path),
                    force=force or force_process, empty=[])
                if extra:
                    target = resolve_target_from_facts(
                        config, [*process, *extra], states)
        return self._finish(target)

    def resolve(self, config, **kwargs) -> EmulatorTarget:
        return self.resolve_target(config, **kwargs)

    def emulator_state(self, config, *, force: bool = False) -> dict:
        """统一模拟器状态快照（实际监听串口 + ADB 在线；不含截图/控制健康）。"""
        target = self.resolve_target(config, force=force)
        data = target_snapshot_dict(target)
        data["instance_running"] = bool(target.running)
        data["emulator"] = bool(data.get("adb_ready"))
        data["emulator_online"] = bool(data.get("adb_ready"))
        return data

    # ---------------------------------------------------------------- adb 列举
    def _adb_rows(self) -> list[tuple[str, str]]:
        try:
            rows = self._adb_rows_probe()
        except Exception as e:
            self.logger.warning("枚举 adb 设备失败: %s", e)
            return []
        result: list[tuple[str, str]] = []
        for row in rows or []:
            try:
                serial, state = row
                result.append((str(serial), str(state)))
            except Exception:
                continue
        return result

    def adb_device_states(self, *, force: bool = False) -> dict[str, str]:
        """缓存的 adb ``{serial: state}`` 快照（只用于在线/别名判定）。"""
        return self._cached("adb", self._adb_ttl, self._adb_probe,
                            force=force, empty={})

    def list_adb_serials(self, *, wait_seconds: float = 0.0,
                         poll_seconds: float = ADB_WAIT_POLL_SECONDS,
                         settle_seconds: float = ADB_WAIT_SETTLE_SECONDS,
                         force: bool = False) -> list[str]:
        """列举 ADB 串口；``wait_seconds > 0`` 时走稳定等待。"""
        if wait_seconds and wait_seconds > 0:
            return wait_adb_serials_stable(
                self._adb_rows, wait_seconds, poll_seconds, settle_seconds)
        states = self._cached("adb", self._adb_ttl, self._adb_probe,
                              force=force, empty={})
        return [serial for serial, state in states.items() if state == "device"]

    # ---------------------------------------------------------------- 运行时重解析
    def resolve_runtime(self, config, current_serial: str = "") -> RuntimeResolution:
        """MiniTouch/touch_residue 运行时选择唯一入口。

        只以最新实际监听端口得到的串口为准（LD/MuMu），优先其当前 ADB
        在线别名；不再尝试 expected/+1 候选或其他实例绑定过滤。
        """
        from backend.core.legacy.Control.adb_bootstrap import normalize_serial

        current = normalize_serial(str(current_serial or ""))
        target: Optional[EmulatorTarget] = None
        try:
            target = self.resolve_target(config, force_process=True)
        except Exception as e:
            self.logger.debug("运行时目标解析失败（保持当前串口）: %s", e)
        if target is None:
            return RuntimeResolution(serial=current)
        conflict = str(getattr(target, "conflict", "") or "")
        if conflict:
            return RuntimeResolution(serial=current, conflict=conflict,
                                     note=conflict, target=target)
        if target.family == KIND_OTHER:
            chosen = target.online_serial or target.actual_serial or current
            note = ""
            if chosen and current and chosen != current:
                note = (f"手动串口 {current} 不在线，改用同设备在线串口 {chosen}")
            elif chosen and not current:
                note = f"按其他/手动串口 {chosen} 连接"
            return RuntimeResolution(
                serial=chosen, note=note, changed=bool(chosen != current),
                target=target)
        actual = str(getattr(target, "actual_serial", "") or "")
        if not actual:
            return RuntimeResolution(
                serial=current, note=str(getattr(target, "note", "") or ""),
                target=target)
        chosen = str(getattr(target, "online_serial", "") or "") or actual
        note = ""
        if chosen != current:
            note = (f"{target.family_label}实例 {target.index} 实际监听端口 "
                    f"{target.binding.port if target.binding else 0} → 串口 "
                    f"{actual}；本次采用 {chosen}")
        return RuntimeResolution(serial=chosen, note=note,
                                 changed=bool(chosen != current), target=target)


_AUTHORITY: Optional[SerialAuthority] = None
_AUTHORITY_LOCK = threading.Lock()


def get_serial_authority() -> SerialAuthority:
    """进程级单例（测试可 ``reset_serial_authority(fake)`` 注入）。"""
    global _AUTHORITY
    if _AUTHORITY is None:
        with _AUTHORITY_LOCK:
            if _AUTHORITY is None:
                _AUTHORITY = SerialAuthority()
    return _AUTHORITY


def reset_serial_authority(authority: Optional[SerialAuthority] = None) -> None:
    """测试/特殊场景替换或清空进程级权威实例。"""
    global _AUTHORITY
    with _AUTHORITY_LOCK:
        _AUTHORITY = authority


__all__ = [
    "SerialAuthority", "RuntimeResolution", "target_snapshot_dict",
    "get_serial_authority", "reset_serial_authority",
    "wait_adb_serials_stable", "DEFAULT_PROCESS_TTL", "DEFAULT_ADB_TTL",
    "ADB_WAIT_POLL_SECONDS", "ADB_WAIT_SETTLE_SECONDS",
]
