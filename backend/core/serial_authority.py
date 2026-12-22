# -*- coding: utf-8 -*-
"""串口权威解析器：事实采集、来源优先级、缓存/限频与运行时重解析的唯一入口。

背景（2026-12-18 现场）：串口解析/采用逻辑分散在预检、租约、Device、MiniTouch、
预览、ADB/截图旧代码中，导致“预检认 emulator-5556、MiniTouch 却认空串未填写”。
本模块把模拟器串口相关能力收口为一个权威类：

- **列举**：``list_adb_serials()`` / ``adb_device_states()``（含稳定等待实现）；
- **解析**：``resolve_target(config)`` → ``EmulatorTarget`` 快照（family、实例索引、
  configured/expected/actual、serial_source、running/verified、conflict/note、aliases）；
- **模拟器状态**：``emulator_state(config)``（进程/端口 + 管理器运行 + adb 弱判断）；
- **ADB 在线事实**：``EmulatorTarget.adb_online/online_serial`` 与快照字段
  ``adb_online/online_serial/adb_ready``；所有入口统一消费，不各自解析 adb 文本；
- **运行时重解析**：``resolve_runtime()`` 供 MiniTouch 重连/端口漂移选择在线别名；
- **事实源优先级**：进程+监听端口 > 管理器运行实例 > adb 在线弱判断 > expected；
- **缓存/限频**：process/manager/adb 各自 TTL + 单飞；launch-chain 每秒调用
  ``resolve_target`` 时不会重复启动 MuMuManager；启停/ADB 重置后显式 ``invalidate``。

纯策略在 ``emulator_ports.resolve_target_from_facts``；本类只负责取事实、缓存和
运行时选择，不负责启停命令、MiniTouch I/O、截图、租约生命周期或 HTTP。
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from backend.core.emulator_env import KIND_OTHER
from backend.core.emulator_ports import (
    EmulatorBinding,
    EmulatorTarget,
    _dedup_bindings,
    config_target_identity,
    resolve_target_from_facts,
)

logger = logging.getLogger("SerialAuthority")

#: 默认事实 TTL（秒）：进程/端口较便宜，adb 需要及时反映上线，管理器探测较重。
DEFAULT_PROCESS_TTL = 1.0
DEFAULT_MANAGER_TTL = 5.0
DEFAULT_ADB_TTL = 0.75
#: launch-chain 轮询与串口列表稳定等待的默认参数（与 api/device 常量保持一致）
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
    """等待 adb 设备状态稳定并返回在线 serials（从 api/devices 迁移的纯函数）。

    ``fetch_states`` 必须返回 ``[(serial, state), ...]``。与旧实现一致：deadline 从
    第一次查询返回后开始算；所有可见设备都为 device 且数量稳定 ``settle_seconds``
    才返回；存在长期 offline 时超时返回已在线项。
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
    """进程+监听端口绑定（不启动 MuMuManager/ldconsole）。"""
    from backend.core import emulator_ports

    return emulator_ports.discover_process_bindings()


def _default_manager_probe() -> list[EmulatorBinding]:
    """管理器运行实例绑定（source=manager，serial 可能只是 expected）。"""
    from backend.core import emulator_ports

    mumu, ld = emulator_ports.manager_instances()
    return emulator_ports.manager_bindings(mumu, ld)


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
        "expected_serial": str(getattr(target, "expected_serial", "") or ""),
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
                 manager_probe: Optional[Callable[[], Any]] = None,
                 adb_probe: Optional[Callable[[], Any]] = None,
                 adb_rows_probe: Optional[Callable[[], Any]] = None,
                 process_ttl: float = DEFAULT_PROCESS_TTL,
                 manager_ttl: float = DEFAULT_MANAGER_TTL,
                 adb_ttl: float = DEFAULT_ADB_TTL,
                 clock: Optional[Callable[[], float]] = None,
                 logger_: Optional[logging.Logger] = None) -> None:
        self._process_probe = process_probe or _default_process_probe
        self._manager_probe = manager_probe or _default_manager_probe
        self._adb_probe = adb_probe or _default_adb_probe
        self._adb_rows_probe = adb_rows_probe or _default_adb_rows_probe
        self._process_ttl = max(0.0, float(process_ttl))
        self._manager_ttl = max(0.0, float(manager_ttl))
        self._adb_ttl = max(0.0, float(adb_ttl))
        self._clock = clock or time.monotonic
        self.logger = logger_ or logger
        self._cache: dict[str, tuple[float, Any]] = {}
        self._cache_lock = threading.RLock()
        self._probe_locks = {
            "process": threading.Lock(),
            "manager": threading.Lock(),
            "adb": threading.Lock(),
        }
        self._snapshot_lock = threading.Lock()
        self._snapshot_seq = 0

    # ---------------------------------------------------------------- 事实缓存
    def _cached(self, name: str, ttl: float, probe: Callable[[], Any],
                *, force: bool = False, empty: Any) -> Any:
        """按来源缓存探测结果；force 时也做单飞合并（并发请求只让一个真正探测）。"""
        requested_at = self._clock()
        if not force:
            with self._cache_lock:
                entry = self._cache.get(name)
                if entry is not None and requested_at - entry[0] < ttl:
                    return entry[1]
        with self._probe_locks[name]:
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
            if name in ("process", "manager"):
                value = list(value or [])
            elif name == "adb":
                value = dict(value or {})
            with self._cache_lock:
                self._cache[name] = (self._clock(), value)
            return value

    def invalidate(self, scope: str = "all", reason: str = "") -> None:
        """失效缓存；emulator 启停/配置保存/ADB 重置后调用。"""
        names = ("process", "manager", "adb") if scope in ("all", "") else (scope,)
        with self._cache_lock:
            for name in names:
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
            # 其它/手动串口不探测进程/管理器，但仍需 ADB 在线事实供就绪判定。
            states = self._cached(
                "adb", self._adb_ttl, self._adb_probe,
                force=force or force_adb, empty={})
            return self._finish(resolve_target_from_facts(config, [], states))

        process = self._cached(
            "process", self._process_ttl, self._process_probe,
            force=force or force_process, empty=[])
        # 管理器事实是第二优先级来源，同时用于其他实例/family 的别名归属冲突检查；
        # 通过 manager_ttl 缓存（默认 5s）避免 launch-chain 每秒重解析时反复启动
        # MuMuManager/ldconsole。来源合并优先级由纯策略按绑定 source/port 处理：
        # 进程+监听端口 > 管理器运行实例 > adb 在线弱判断 > expected。
        manager = self._cached(
            "manager", self._manager_ttl, self._manager_probe,
            force=force, empty=[])
        states = self._cached(
            "adb", self._adb_ttl, self._adb_probe,
            force=force or force_adb, empty={})
        bindings = _dedup_bindings(list(process) + list(manager))
        target = resolve_target_from_facts(config, bindings, states)
        return self._finish(target)

    #: 语义化别名：调用方可以写 authority.resolve(cfg)
    def resolve(self, config, **kwargs) -> EmulatorTarget:
        return self.resolve_target(config, **kwargs)

    def emulator_state(self, config, *, force: bool = False) -> dict:
        """统一模拟器状态快照（进程/端口 + 管理器 + adb；不含截图/控制健康）。

        M-03：``emulator`` 表示 ADB 可操作就绪（``adb_online && !conflict``），
        与强实例证据 ``instance_running``（进程/监听端口/管理器）分离；纯 ADB
        弱在线不再把实例标为 running。``emulator_online`` 同步为 adb_ready。
        """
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
        """缓存的 adb ``{serial: state}`` 快照（供列举/弱判断；不负责稳定等待）。"""
        return self._cached("adb", self._adb_ttl, self._adb_probe,
                            force=force, empty={})

    def list_adb_serials(self, *, wait_seconds: float = 0.0,
                         poll_seconds: float = ADB_WAIT_POLL_SECONDS,
                         settle_seconds: float = ADB_WAIT_SETTLE_SECONDS,
                         force: bool = False) -> list[str]:
        """列举 ADB 串口；``wait_seconds > 0`` 时走稳定等待（冷启动多开枚举）。"""
        if wait_seconds and wait_seconds > 0:
            return wait_adb_serials_stable(
                self._adb_rows, wait_seconds, poll_seconds, settle_seconds)
        states = self._cached("adb", self._adb_ttl, self._adb_probe,
                              force=force, empty={})
        return [serial for serial, state in states.items() if state == "device"]

    # ---------------------------------------------------------------- 运行时重解析
    def resolve_runtime(self, config, current_serial: str = "") -> RuntimeResolution:
        """MiniTouch/touch_residue 运行时选择唯一入口（M-04）。

        交给权威对象统一评估：当前在线 → preferred/online_serial → 严格别名 →
        ``serial_candidates`` 的 +1 自愈。任何候选属于其它实例/family、或已有
        绑定串口时与绑定不是同一设备，都不得采用；+1 只在 ADB state=device 时
        生效。冲突阻断优先于自动修正。
        """
        from backend.core.emulator_ports import config_target_identity
        from backend.core.legacy.Control.adb_bootstrap import (
            normalize_serial, serial_aliases, serial_candidates,
        )
        current = normalize_serial(str(current_serial or ""))
        target: Optional[EmulatorTarget] = None
        try:
            # 走公开兼容入口，保证测试可 patch emulator_ports.resolve_target；
            # 生产环境该入口委托本权威类的 resolve_target。
            from backend.core.emulator_ports import resolve_target

            target = resolve_target(config)
        except Exception as e:
            self.logger.debug("运行时目标解析失败（按当前串口继续）: %s", e)
        if target is not None and getattr(target, "conflict", ""):
            conflict = str(target.conflict)
            return RuntimeResolution(serial=current_serial, conflict=conflict,
                                     note=conflict, target=target)
        try:
            states = self.adb_device_states(force=True)
        except Exception as e:
            self.logger.debug("重连时查询 adb 列表失败（保持当前串口）: %s", e)
            states = {}
        preferred = normalize_serial(str(
            getattr(target, "online_serial", "") or
            getattr(target, "actual_serial", "") or "")) if target is not None else ""
        config_family, config_index = config_target_identity(config)
        family = str(getattr(target, "family", "") or config_family) \
            if target is not None else config_family
        index = int(getattr(target, "index", config_index) or 0) \
            if target is not None else config_index
        try:
            bindings = list(getattr(target, "all_bindings", None) or []) \
                if target is not None else []
        except Exception:
            bindings = []
        binding_serial = ""
        if target is not None:
            binding_serial = str(getattr(target, "binding_serial", "") or "")
            if not binding_serial:
                binding = getattr(target, "binding", None)
                binding_serial = str(getattr(binding, "serial", "") or "") if binding else ""
        binding_note = ""

        def _online(candidate: str) -> bool:
            return bool(candidate) and states.get(candidate) == "device"

        def _foreign_owner(candidate: str):
            if not candidate:
                return None
            aliases = serial_aliases(candidate)
            for binding in bindings:
                try:
                    owner_aliases = serial_aliases(str(getattr(binding, "serial", "") or ""))
                except Exception:
                    continue
                if aliases & owner_aliases and (
                        getattr(binding, "family", "") != family
                        or int(getattr(binding, "index", 0) or 0) != index):
                    return binding
            return None

        def _owner_text(candidate: str, owner) -> str:
            try:
                from backend.core.emulator_ports import _ownership_conflict
                return _ownership_conflict(target, candidate, owner)
            except Exception:
                return (
                    f"串口 {candidate} 属于 {getattr(owner, 'family_label', getattr(owner, 'family', ''))}"
                    f" 实例 {getattr(owner, 'index', '')}，但配置要求 {family} 实例 {index}；"
                    "已拒绝自动切换")

        def _fits_binding(candidate: str) -> bool:
            if not binding_serial:
                return True
            return bool(serial_aliases(candidate) & serial_aliases(binding_serial))

        if _online(current):
            owner = _foreign_owner(current)
            if owner is not None:
                text = _owner_text(current, owner)
                return RuntimeResolution(serial=current, conflict=text, note=text,
                                         target=target)
            if _fits_binding(current):
                return RuntimeResolution(serial=current, target=target)
            binding_note = (f"当前在线串口 {current} 与实例绑定串口 {binding_serial} "
                            "不是同一设备，拒绝采用")
        if preferred and preferred != current and _online(preferred):
            owner = _foreign_owner(preferred)
            if owner is not None:
                text = _owner_text(preferred, owner)
                return RuntimeResolution(serial=current, conflict=text, note=text,
                                         target=target)
            if _fits_binding(preferred):
                return RuntimeResolution(
                    serial=preferred,
                    note=(f"配置串口 {current} 与实例实际串口不一致，已改用 {preferred}"
                          "（按权威解析）"),
                    changed=bool(preferred != current), target=target)
        seen = {current, preferred}
        rejected: tuple[str, object] | None = None
        for base in (preferred, current):
            if not base:
                continue
            for candidate in sorted(serial_aliases(base)):
                if not candidate or candidate in seen:
                    continue
                seen.add(candidate)
                if not _online(candidate):
                    continue
                owner = _foreign_owner(candidate)
                if owner is not None:
                    rejected = (candidate, owner)
                    continue
                if not _fits_binding(candidate):
                    continue
                note = (f"串口 {current} 不在线，检测到同设备在线别名 {candidate}"
                        "（ADB 严格别名）→ 本次改用该串口")
                return RuntimeResolution(serial=candidate, note=note,
                                         changed=bool(candidate != current), target=target)
        for base in (preferred, current):
            if not base:
                continue
            for candidate in serial_candidates(base)[1:]:
                if not candidate or candidate in seen:
                    continue
                seen.add(candidate)
                if not _online(candidate):
                    continue
                owner = _foreign_owner(candidate)
                if owner is not None:
                    rejected = (candidate, owner)
                    continue
                if not _fits_binding(candidate):
                    continue
                hint = ("ADB 别名/端口自动修正，MuMu 偶数端口 +1 策略"
                        if family == "mumu" else "ADB 别名/端口自动修正")
                note = (f"串口 {current} 不在线，检测到 {candidate} 在线"
                        f"（{hint}）→ 本次改用 {candidate}")
                return RuntimeResolution(serial=candidate, note=note,
                                         changed=bool(candidate != current), target=target)
        chosen = current or preferred
        note = binding_note
        if not note and rejected is not None:
            candidate, owner = rejected
            note = (f"候选在线串口 {candidate} 属于其他实例 "
                    f"({getattr(owner, 'family_label', getattr(owner, 'family', ''))}"
                    f" 实例 {getattr(owner, 'index', '')})，已拒绝自动切换")
        return RuntimeResolution(serial=chosen, note=note or "",
                                 changed=False, target=target)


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
    "wait_adb_serials_stable", "DEFAULT_PROCESS_TTL", "DEFAULT_MANAGER_TTL",
    "DEFAULT_ADB_TTL", "ADB_WAIT_POLL_SECONDS", "ADB_WAIT_SETTLE_SECONDS",
]
