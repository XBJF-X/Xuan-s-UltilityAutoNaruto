# -*- coding: utf-8 -*-
"""模拟器实例身份 / adb 串口归属解析（MuMu / 雷电）。

## 为什么需要

MuMu 与雷电的 adb 串口都从 ``emulator-5554`` 起、每个实例 +2：

    实例索引 0 → 5554
    实例索引 1 → 5556
    实例索引 2 → 5558
    ...

MuMu 在目标端口被占用时会**自动 +1**（5556 → 5557），雷电不会。于是：

* MuMu 先启动占住 5556，雷电实例 1 后启动时可能拿不到自己预期的 5556；
* 或用户配置的串口仍是 5556，但它已经属于 MuMu 实例 1；
* adb 只按 serial 发送命令，无法区分"这个 5556 到底属于哪个模拟器"，
  控制信号/截图就会打到另一台模拟器上。

本模块只做**身份事实**解析，不负责启停：

1. 从 MuMuManager / ldconsole 读取实例运行状态（终端的权威状态）；
2. 从模拟器 VM 进程的 **LISTEN 端口**反推真实 adb 串口：
   ``adb_serial = emulator-(host_port - 1)``；
3. 把配置里的 family/index/serial 与"真实绑定"比较，返回：
   * 实际串口（MuMu 端口偏移时可能是 +1）；
   * 是否运行、是否已验证；
   * 串口归属冲突（配置要求 A，实际属于 B）。

调用方（launch-chain / scheduler precheck / MiniTouch）必须使用本模块的
``actual_serial``，不能只凭 ``adb devices`` 里有该 serial 就认为目标模拟器已就绪。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from backend.core.emulator_env import (
    KIND_LD, KIND_MUMU, KIND_OTHER, detect_emulator_kind,
)
from backend.core.legacy.Control.adb_bootstrap import serial_aliases

logger = logging.getLogger("EmulatorPorts")

BASE_CONSOLE_PORT = 5554
_PORT_MIN = 5554
_PORT_MAX = 5600

#: 终端管理器实例索引配置键
_INDEX_KEYS = {KIND_LD: "雷电实例索引", KIND_MUMU: "MuMu实例索引"}
_FAMILY_LABEL = {KIND_LD: "雷电", KIND_MUMU: "MuMu", KIND_OTHER: "其它"}

#: ``EmulatorTarget.serial_source`` 的取值：最终采用串口的权威来源。
SERIAL_SOURCE_MANUAL = "manual"       # 配置串口非空，手动兜底优先
SERIAL_SOURCE_PROCESS = "process"     # 进程 + 监听端口绑定（可确认真实 serial）
SERIAL_SOURCE_MANAGER = "manager"     # 终端管理器报告实例 running（serial 可能仍是 expected）
SERIAL_SOURCE_ADB = "adb"             # adb devices 在线弱判断
SERIAL_SOURCE_EXPECTED = "expected"   # 仅按实例索引推算的预期串口


@dataclass(frozen=True)
class EmulatorBinding:
    """一个正在运行（或刚由终端管理器报告运行）的模拟器实例。"""

    family: str
    index: int
    serial: str
    pid: int = 0
    port: int = 0
    source: str = "process"       # process / manager
    running: bool = True

    @property
    def family_label(self) -> str:
        return _FAMILY_LABEL.get(self.family, self.family)

    @property
    def confirmed_serial(self) -> bool:
        """是否由“进程 + 监听端口”确认真实 serial（管理器/无端口进程不算）。"""
        return self.source == "process" and self.port > 0


@dataclass
class EmulatorTarget:
    """配置对应的目标实例解析结果。"""

    family: str
    index: int
    configured_serial: str
    expected_serial: str
    actual_serial: str
    running: bool = False
    verified: bool = False
    conflict: str = ""
    note: str = ""
    binding: Optional[EmulatorBinding] = None
    all_bindings: list[EmulatorBinding] = field(default_factory=list)
    #: 配置串口非空 = 手动兜底优先（LD/MuMu/other 统一语义，2026-12-18 起）
    manual: bool = False
    #: 最终采用串口 / running 的来源，见 SERIAL_SOURCE_* 常量
    serial_source: str = ""
    running_source: str = ""
    #: 解析快照的观测时间与序号（由 SerialAuthority 填充）
    observed_at: float = 0.0
    snapshot_id: str = ""
    #: ADB 在线就绪事实：与 running（实例在运行）区分，供所有调用方共用
    adb_online: bool = False
    online_serial: str = ""

    @property
    def family_label(self) -> str:
        return _FAMILY_LABEL.get(self.family, self.family)

    @property
    def usable_serial(self) -> str:
        """可安全用于 adb 控制/截图的 serial；冲突时为空。"""
        return "" if self.conflict else (self.actual_serial or self.configured_serial)

    @property
    def binding_serial(self) -> str:
        """实例绑定证据携带的 serial（没有绑定时为空）。"""
        return str(self.binding.serial or "") if self.binding is not None else ""

    @property
    def aliases(self) -> tuple[str, ...]:
        """有效串口 + 配置串口（手动兜底时）的 ADB 别名集合。"""
        values: set[str] = set()
        for text in (self.actual_serial, self.online_serial,
                     self.configured_serial):
            if text:
                values |= set(serial_aliases(text))
        return tuple(sorted(values))


def expected_serial(family: str, index: int) -> str:
    """LD/MuMu 普通实例索引的预期 adb 串口：``emulator-(5554 + 2*index)``。

    仅对推算端口仍位于常规模拟器端口范围（``_PORT_MIN.._PORT_MAX``）的索引起作用；
    超出范围的索引没有可靠公式，返回空串（由运行时绑定解析或手动串口兜底），
    不伪造 ``emulator-7554`` 之类的错误串口。
    """
    if family not in (KIND_LD, KIND_MUMU):
        return ""
    try:
        idx = max(0, int(index))
    except (TypeError, ValueError):
        return ""
    port = BASE_CONSOLE_PORT + 2 * idx
    if port > _PORT_MAX:
        return ""
    return f"emulator-{port}"


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _serials_same_device(first: str, second: str) -> bool:
    """两个串口写法是否指向同一设备（含 emulator-N ↔ 127.0.0.1:(N+1) 别名）。"""
    if not first or not second:
        return False
    return bool(serial_aliases(first) & serial_aliases(second))


def _ld_index_from_cmdline(cmdline: str) -> int:
    text = str(cmdline or "")
    match = re.search(r"--comment\s+leidian(\d+)", text)
    if match:
        return int(match.group(1))
    match = re.search(r"\bindex=(\d+)\b", text)
    if match:
        return int(match.group(1))
    return -1


def _mumu_index_from_cmdline(cmdline: str) -> int:
    text = str(cmdline or "")
    match = re.search(r"--comment\s+MuMuPlayer-[\d.]+-(\d+)", text)
    if match:
        return int(match.group(1))
    match = re.search(r"MuMuPlayer-[\d.]+-(\d+)", text)
    return int(match.group(1)) if match else -1


def _cmdline_index(name: str, cmdline: str) -> tuple[str, int]:
    """从 VM/播放器进程命令行识别 (family, index)；识别失败返回 ("", -1)。"""
    name = str(name or "").lower()
    if name in ("mumuvmmheadless.exe", "mumunxmain.exe", "mumuplayer.exe"):
        return KIND_MUMU, _mumu_index_from_cmdline(cmdline)
    if name in ("ld9boxheadless.exe", "dnplayer.exe", "ldvboxheadless.exe"):
        return KIND_LD, _ld_index_from_cmdline(cmdline)
    return "", -1


def _adb_serial_from_port(port: int) -> str:
    """模拟器 VM 的 adb 监听端口 → adb serial（console port = adb port - 1）。"""
    return f"emulator-{int(port) - 1}" if int(port) > 0 else ""


def _is_adb_like_port(port: int) -> bool:
    return _PORT_MIN <= int(port) <= _PORT_MAX


def _process_bindings(processes: list[dict], connections: list[Any]) -> list[EmulatorBinding]:
    """模拟器 VM 进程 + 其 LISTEN 端口 → 真实 adb 绑定。"""
    pid_ports: dict[int, list[int]] = {}
    for conn in connections or []:
        try:
            laddr = getattr(conn, "laddr", None)
            if laddr is None or str(getattr(conn, "status", "")).upper() != "LISTEN":
                continue
            pid = _as_int(getattr(conn, "pid", 0))
            port = _as_int(getattr(laddr, "port", 0))
            if pid and _is_adb_like_port(port):
                pid_ports.setdefault(pid, []).append(port)
        except Exception:
            continue
    bindings: list[EmulatorBinding] = []
    for proc in processes or []:
        name = str(proc.get("name") or "")
        cmdline = " ".join(proc.get("cmdline") or []) if isinstance(
            proc.get("cmdline"), (list, tuple)) else str(proc.get("cmdline") or "")
        family, index = _cmdline_index(name, cmdline)
        if not family or index < 0:
            continue
        pid = _as_int(proc.get("pid"))
        ports = sorted(set(pid_ports.get(pid, [])))
        if not ports:
            # 有进程但没抓到监听端口：仍登记一条"进程在运行"的绑定，
            # serial 使用期望值，供 launch-chain 判断"实例已启动"。
            bindings.append(EmulatorBinding(
                family=family, index=index,
                serial=expected_serial(family, index), pid=pid,
                source="process"))
            continue
        for port in ports:
            bindings.append(EmulatorBinding(
                family=family, index=index,
                serial=_adb_serial_from_port(port), pid=pid, port=port,
                source="process"))
    return bindings


def _manager_bindings(mumu_instances: dict[int, Any] | None,
                      ld_instances: dict[int, Any] | None) -> list[EmulatorBinding]:
    """终端管理器报告的运行实例（无端口细节时的补充事实）。"""
    out: list[EmulatorBinding] = []
    for index, info in (mumu_instances or {}).items():
        if not getattr(info, "running", False):
            continue
        out.append(EmulatorBinding(KIND_MUMU, int(index),
                                   expected_serial(KIND_MUMU, int(index)),
                                   source="manager"))
    for index, info in (ld_instances or {}).items():
        if not getattr(info, "running", False):
            continue
        out.append(EmulatorBinding(KIND_LD, int(index),
                                   expected_serial(KIND_LD, int(index)),
                                   source="manager"))
    return out


def _binding_rank(binding: EmulatorBinding) -> tuple[int, int]:
    """同一实例多来源时选证据更强的：process > manager；有端口 > 无端口。"""
    return (1 if binding.source == "process" else 0,
            1 if binding.port > 0 else 0)


def _dedup_bindings(bindings: Iterable[EmulatorBinding]) -> list[EmulatorBinding]:
    """按 (family,index,serial) 去重，保留证据更强的绑定。"""
    seen: dict[tuple[str, int, str], EmulatorBinding] = {}
    for b in bindings:
        key = (b.family, b.index, b.serial)
        old = seen.get(key)
        if old is None or _binding_rank(b) > _binding_rank(old):
            seen[key] = b
    return list(seen.values())


def discover_process_bindings(processes: list[dict] | None = None,
                              connections: list[Any] | None = None,
                              ) -> list[EmulatorBinding]:
    """只采集“模拟器进程 + 监听端口”绑定（不启动MuMuManager/ldconsole）。"""
    if processes is None:
        processes = _list_emulator_processes()
    if connections is None:
        connections = _list_tcp_connections()
    return _process_bindings(processes, connections)


def manager_bindings(mumu_instances: dict[int, Any] | None,
                     ld_instances: dict[int, Any] | None,
                     ) -> list[EmulatorBinding]:
    """把终端管理器探测结果转换为绑定事实（source=manager，serial 可能为 expected）。"""
    return _manager_bindings(mumu_instances, ld_instances)


def discover_bindings(processes: list[dict] | None = None,
                      connections: list[Any] | None = None,
                      mumu_instances: dict[int, Any] | None = None,
                      ld_instances: dict[int, Any] | None = None,
                      ) -> list[EmulatorBinding]:
    """收集当前所有模拟器实例的真实 adb 绑定（进程端口优先，管理器补充）。"""
    bindings = discover_process_bindings(processes, connections)
    bindings += _manager_bindings(mumu_instances, ld_instances)
    return _dedup_bindings(bindings)


def _cfg_get(config, key: str, default=None):
    """安全读配置：兼容 None/测试替身/损坏对象，避免解析器在非配置对象上抛异常。"""
    if config is None:
        return default
    try:
        return config.get_config(key, default)
    except Exception:
        return default


def config_target_identity(config) -> tuple[str, int]:
    """配置 → ``(family, instance_index)``；异常/None 按 other/0 处理。"""
    family = detect_emulator_kind(config)
    if family in _INDEX_KEYS:
        index = _as_int(_cfg_get(config, _INDEX_KEYS[family], 0), 0)
    else:
        index = 0
    return family, index


def _list_emulator_processes() -> list[dict]:
    try:
        import psutil
    except Exception as e:  # pragma: no cover - psutil 是运行依赖
        logger.debug("psutil 不可用，无法枚举模拟器进程: %s", e)
        return []
    rows: list[dict] = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            info = proc.info
            if _cmdline_index(info.get("name", ""), " ".join(
                    info.get("cmdline") or []))[1] >= 0:
                rows.append(info)
        except Exception:
            continue
    return rows


def _list_tcp_connections() -> list[Any]:
    try:
        import psutil
        return list(psutil.net_connections(kind="tcp"))
    except Exception as e:
        logger.debug("读取 TCP 连接失败（模拟器端口归属暂不可用）: %s", e)
        return []


def manager_instances(ld_console: str = "") -> tuple[dict[int, Any], dict[int, Any]]:
    """探测两个终端管理器的实例状态；失败返回空字典。"""
    from backend.core.emulator_env import (
        find_ld_console, find_mumu_manager, probe_ld_instances,
        probe_mumu_instance, probe_mumu_instances,
    )
    mumu: dict[int, Any] = {}
    ld: dict[int, Any] = {}
    manager = find_mumu_manager(_default_mumu_path())
    if manager:
        # MuMu 6.x: info -v all 一次返回全部实例 running/resolution；旧版/异常再回退
        # “先 all 拿索引，再逐实例 info -v N”的兼容路径。
        mumu = probe_mumu_instances(manager)
        if not mumu:
            for index in _mumu_indices(manager):
                info = probe_mumu_instance(manager, index)
                if info is not None:
                    mumu[index] = info
    console = ld_console or find_ld_console(_default_ld_path())
    if console:
        ld = probe_ld_instances(console)
    return mumu, ld


def _default_mumu_path() -> str:
    try:
        from backend.core.settings_store import SettingsService
        return str(SettingsService().get("助手设置", "MuMu安装路径") or "")
    except Exception:
        return ""


def _default_ld_path() -> str:
    try:
        from backend.core.settings_store import SettingsService
        return str(SettingsService().get("助手设置", "雷电安装路径") or "")
    except Exception:
        return ""


def _mumu_indices(manager: str) -> list[int]:
    """发现 MuMu 实例索引（目录/进程事实）；不再重复同一 JSON-only ``-v all`` 命令。"""
    indices: set[int] = set()
    try:
        manager_path = Path(str(manager)).resolve()
        for base in (manager_path.parent, manager_path.parent.parent,
                     manager_path.parent.parent.parent):
            for folder in ("vms", "emulators", "instances"):
                container = base / folder
                if container.is_dir():
                    for child in container.iterdir():
                        if child.is_dir() and child.name.isdigit():
                            indices.add(int(child.name))
            if base.is_dir():
                for child in base.iterdir():
                    match = re.match(r"^(?:vm|mumu|instance|实例)[#_-]?(\d+)$",
                                     child.name, re.IGNORECASE)
                    if match and child.is_dir():
                        indices.add(int(match.group(1)))
    except Exception as e:
        logger.debug("从安装目录发现 MuMu 实例索引失败: %s", e)
    try:
        for binding in discover_process_bindings():
            if binding.family == KIND_MUMU:
                indices.add(int(binding.index))
    except Exception as e:
        logger.debug("从进程发现 MuMu 实例索引失败: %s", e)
    return sorted(indices)


def _adb_states() -> dict[str, str]:
    try:
        from backend.core.legacy.Control.adb_bootstrap import adb_device_states
        return adb_device_states()
    except Exception as e:
        logger.debug("读取 adb 设备列表失败（身份解析降级）: %s", e)
        return {}


def _binding_priority(binding: EmulatorBinding) -> tuple[int, int, int, int]:
    """同一实例存在多条绑定时选证据最强的：进程+端口 > 进程 > 管理器 > 有串口。"""
    return (
        1 if (binding.source == "process" and binding.port > 0) else 0,
        1 if binding.source == "process" else 0,
        1 if binding.port > 0 else 0,
        1 if binding.serial else 0,
    )


def _owners_for(serial: str, bindings: list[EmulatorBinding]) -> list[EmulatorBinding]:
    """按 ADB 别名集合找某串口的所有绑定归属（避免只比较原始字符串）。"""
    if not serial:
        return []
    aliases = serial_aliases(serial)
    if not aliases:
        return []
    return [b for b in bindings
            if b.serial and aliases & serial_aliases(b.serial)]


def _online_alias(serial: str, states: dict[str, str]) -> str:
    """返回 ``serial`` 或其同设备 ADB 别名中当前在线的一个；都离线返回空串。"""
    if not serial:
        return ""
    candidates = [serial, *sorted(serial_aliases(serial))]
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if states.get(candidate) == "device":
            return candidate
    return ""


def online_alias(serial: str, states: dict[str, str]) -> str:
    """公开的同设备在线串口选择（SerialAuthority/API 归还统一复用）。"""
    return _online_alias(serial, states)


def _ownership_conflict(target: EmulatorTarget, candidate: str,
                        owner: EmulatorBinding) -> str:
    return (
        f"串口 {candidate} 当前属于 {owner.family_label} 实例 {owner.index}"
        f"（绑定串口 {owner.serial}），但配置要求 {target.family_label} 实例 {target.index}；"
        f"控制信号可能发到错误的模拟器。请先关闭 {owner.family_label} 实例 {owner.index}，"
        f"或改成正确的串口 / 实例索引后再启动")


def _unresolved_note(target: EmulatorTarget) -> str:
    label = "雷电" if target.family == KIND_LD else target.family_label
    return (
        f"无法按{label}实例索引 {target.index} 推算串口；请启动模拟器由运行时解析，"
        f"或在配置页手动填写串口 / 从串口列表选择")


def resolve_target_from_facts(config, bindings: list[EmulatorBinding],
                              states: dict[str, str]) -> EmulatorTarget:
    """纯策略解析：只消费事实（绑定 + adb 状态），不做任何 I/O。

    优先级（2026-12-18 确认）：
    1. 显式类型/截图模式冲突校验；
    2. 手动串口优先（LD/MuMu/other 统一：``串口`` 非空即手动兜底），但
       - 先按别名集合检查归属：属于其他实例/其他 family → conflict；
       - 与目标实例绑定不是同一设备 → conflict；
       - 无绑定/无其他归属事实 → 手动串口可用但未验证；
    3. 自动（串口留空）：进程+监听端口绑定 > 管理器运行实例 > adb 在线弱判断 >
       expected 推算兜底。
    """
    bindings = list(bindings or [])
    states = {str(k): str(v) for k, v in (states or {}).items()}
    family, index = config_target_identity(config)
    configured = str(_cfg_get(config, "串口", "") or "").strip().replace("：", ":")
    expected = expected_serial(family, index)
    target = EmulatorTarget(
        family=family, index=index, configured_serial=configured,
        expected_serial=expected, actual_serial=configured or expected,
        all_bindings=list(bindings), manual=bool(configured))

    if family == KIND_OTHER:
        target.serial_source = (SERIAL_SOURCE_MANUAL if configured
                                else SERIAL_SOURCE_EXPECTED)
        online = _online_alias(configured, states) if configured else ""
        if online:
            target.actual_serial = online
            target.online_serial = online
            target.adb_online = True
            # M-03：纯 ADB 在线只证明设备可操作，不代表实例已被强证据确认运行。
            target.running = False
            target.running_source = ""
        return target

    # 显式类型优先于截图模式，但二者必须一致：否则会出现“按雷电索引解析串口、
    # 却用 MuMu 截图 DLL”的混合状态。旧配置 type=0 由截图模式推断，不做此检查。
    explicit = _as_int(_cfg_get(config, "模拟器类型", 0))
    mode = _as_int(_cfg_get(config, "截图模式", 0))
    expected_mode = {KIND_LD: 4, KIND_MUMU: 3}.get(family)
    if explicit in (1, 2) and expected_mode is not None and mode != expected_mode:
        target.conflict = (
            f"模拟器类型={target.family_label}，但截图模式={mode}；"
            f"{target.family_label} 必须使用截图模式 {expected_mode}。"
            "请重新选择模拟器类型并在配置页保存")
        target.actual_serial = configured or expected
        target.serial_source = (SERIAL_SOURCE_MANUAL if configured
                                else SERIAL_SOURCE_EXPECTED)
        return target

    target_candidates = [b for b in bindings
                         if b.family == family and b.index == index]
    target_binding = (max(target_candidates, key=_binding_priority)
                      if target_candidates else None)

    def _foreign_owner(candidate: str) -> Optional[EmulatorBinding]:
        for owner in _owners_for(candidate, bindings):
            if (owner.family, owner.index) != (family, index):
                return owner
        return None

    binding_serial = str(target_binding.serial or "") if target_binding else ""

    # ---------------- 手动串口优先（LD/MuMu/other 统一；other 已在上面提前返回）----------------
    if configured:
        owner = _foreign_owner(configured)
        if owner is not None:
            target.conflict = _ownership_conflict(target, configured, owner)
            target.actual_serial = configured
            target.serial_source = SERIAL_SOURCE_MANUAL
            target.running = False
            return target
        target.serial_source = SERIAL_SOURCE_MANUAL
        online_configured = _online_alias(configured, states)
        if target_binding is not None:
            if binding_serial and not _serials_same_device(configured, binding_serial):
                target.conflict = (
                    f"手动串口 {configured} 与{target.family_label}实例 {index} 的实际串口 "
                    f"{binding_serial} 不一致；请核对串口或实例索引，避免控制信号发到错误的模拟器")
                target.actual_serial = configured
                target.running = False
                return target
            # 手动优先，但实际运行串口必须是同设备当前在线别名：
            # 配置 emulator-5558、绑定串口 emulator-5558 均离线而 adb 只列
            # 127.0.0.1:5559(device) 时，不能把离线 emulator-5558 当实际串口。
            online_binding = (_online_alias(binding_serial, states)
                              if binding_serial else "")
            actual = online_configured or online_binding or configured
            target.actual_serial = actual
            target.online_serial = online_configured or online_binding
            target.adb_online = bool(target.online_serial)
            target.binding = target_binding
            target.running = bool(target_binding.running)
            target.running_source = str(target_binding.source or "")
            target.verified = bool(
                target_binding.source == "process"
                and (target_binding.port > 0 or target.adb_online
                     or states.get(binding_serial) == "device"
                     or states.get(actual) == "device"))
            if actual != configured:
                target.note = (
                    f"手动串口 {configured} 当前离线，与实例实际串口 {actual} 为同一设备别名，"
                    f"运行时使用在线串口 {actual}")
            elif target_binding.source == "manager":
                target.note = (
                    f"按手动串口使用；管理器报告{target.family_label}实例 {index} 运行中，"
                    f"串口使用 {actual}（端口未确认）")
            elif target_binding.source == "process" and target_binding.port <= 0:
                target.note = (
                    f"按手动串口使用；仅识别到{target.family_label}实例 {index} 进程，"
                    f"监听端口未确认")
            return target
        # 无绑定/归属事实：手动串口仍可用，但标记未验证归属。
        actual = online_configured or configured
        target.actual_serial = actual
        target.online_serial = online_configured
        target.adb_online = bool(online_configured)
        if online_configured:
            # 无绑定/无归属事实时 ADB 在线只是弱证据：不伪造实例 running。
            target.running = False
            target.running_source = ""
            if actual != configured:
                target.note = (
                    f"手动串口 {configured} 当前离线，检测到同设备在线别名 {actual}；"
                    f"按手动串口使用，但未能确认它属于配置的{target.family_label}实例")
            else:
                target.note = (
                    f"按手动串口使用；adb 在线，但未能确认它属于配置的"
                    f"{target.family_label}实例")
        else:
            target.note = "按手动串口使用；未能确认串口归属（模拟器可能未运行或未识别到该实例）"
        return target

    # ---------------- 自动模式（串口留空）----------------
    # 1) 进程+监听端口 / 管理器绑定
    if target_binding is not None:
        if binding_serial:
            owner = _foreign_owner(binding_serial)
            if owner is not None:
                target.conflict = _ownership_conflict(target, binding_serial, owner)
                target.actual_serial = binding_serial
                target.serial_source = str(target_binding.source or "")
                target.running = False
                return target
            actual = _online_alias(binding_serial, states) or binding_serial
            target.actual_serial = actual
            target.online_serial = _online_alias(binding_serial, states)
            target.adb_online = bool(target.online_serial)
            target.binding = target_binding
            target.serial_source = str(target_binding.source or SERIAL_SOURCE_PROCESS)
            target.running = bool(target_binding.running)
            target.running_source = target.serial_source
            target.verified = bool(
                target_binding.source == "process"
                and (target_binding.port > 0
                     or target.adb_online
                     or states.get(binding_serial) == "device"
                     or states.get(actual) == "device"))
            if actual != binding_serial:
                target.note = (
                    f"{target.family_label} 实例 {index} 实际串口为 {binding_serial}，"
                    f"当前使用在线别名 {actual}")
            elif expected and binding_serial != expected:
                target.note = (
                    f"{target.family_label} 实例 {index} 实际串口为 {binding_serial}"
                    f"（预期 {expected}，已按实例实际端口使用）")
            elif target_binding.source == "manager":
                target.note = (
                    f"管理器报告{target.family_label}实例 {index} 运行中，"
                    f"串口按 {actual} 使用（端口未确认）")
            elif target_binding.source == "process" and target_binding.port <= 0:
                target.note = (
                    f"仅识别到{target.family_label}实例 {index} 进程，"
                    f"监听端口未确认，串口按 {actual} 使用")
            return target
        # 绑定存在但没带 serial（例如超大索引的管理器运行实例）
        target.binding = target_binding
        target.serial_source = str(target_binding.source or SERIAL_SOURCE_MANAGER)
        target.running = bool(target_binding.running)
        target.running_source = target.serial_source
        target.verified = False
        actual = _online_alias(expected, states) if expected else ""
        target.actual_serial = actual or expected
        target.online_serial = actual
        target.adb_online = bool(actual)
        if not target.actual_serial:
            target.note = _unresolved_note(target)
        else:
            target.note = (
                f"管理器报告{target.family_label}实例 {index} 运行中，"
                f"串口按 {target.actual_serial} 使用（端口未确认）")
        return target

    # 2) 无目标绑定：先检查 expected 的别名归属，避免控制信号落到其他实例
    if expected:
        owner = _foreign_owner(expected)
        if owner is not None:
            target.conflict = _ownership_conflict(target, expected, owner)
            target.actual_serial = expected
            target.serial_source = SERIAL_SOURCE_EXPECTED
            target.running = False
            return target

    # 3) adb 在线弱判断（expected 或其别名）
    if expected:
        online = _online_alias(expected, states)
        if online:
            target.actual_serial = online
            target.online_serial = online
            target.adb_online = True
            # M-03：弱 ADB 在线只填 online_serial/adb_online；running 仅来自强绑定。
            target.running = False
            target.running_source = ""
            target.verified = False
            target.serial_source = SERIAL_SOURCE_ADB
            if online == expected:
                target.note = "adb 中存在该串口，但未能确认它属于配置的模拟器实例"
            else:
                target.note = (
                    f"adb 中存在在线别名 {online}，但未能确认它属于配置的模拟器实例")
            return target

    # 4) expected 兜底（不伪造串口）
    target.actual_serial = expected
    target.online_serial = ""
    target.adb_online = False
    target.serial_source = SERIAL_SOURCE_EXPECTED
    if not expected:
        target.note = _unresolved_note(target)
    return target


def resolve_target(config, bindings: list[EmulatorBinding] | None = None,
                   states: dict[str, str] | None = None) -> EmulatorTarget:
    """兼容入口：无事实参数时委托进程级 ``SerialAuthority``（含管理器事实与缓存）。

    - 生产/普通调用：``resolve_target(cfg)`` → 权威解析器，接入管理器状态、TTL 缓存；
    - 测试/诊断显式注入事实：``resolve_target(cfg, bindings=..., states=...)`` →
      纯策略 ``resolve_target_from_facts``，不做任何 I/O。
    """
    if config is None:
        return resolve_target_from_facts(None, [], {})
    if bindings is None and states is None:
        from backend.core.serial_authority import get_serial_authority
        return get_serial_authority().resolve_target(config)
    if bindings is None:
        bindings = discover_bindings()
    elif states is None:
        states = _adb_states()
    return resolve_target_from_facts(config, list(bindings), dict(states))


def describe_target(target: EmulatorTarget) -> str:
    """一行诊断文案（日志/接口提示用）。"""
    if target.conflict:
        return target.conflict
    if target.running:
        return (f"{target.family_label} 实例 {target.index} 运行中，"
                f"实际串口 {target.actual_serial}")
    if target.family == KIND_LD and target.configured_serial:
        return (f"{target.family_label} 实例 {target.index} 未运行，"
                f"手动串口 {target.configured_serial}")
    serial = target.expected_serial or target.configured_serial
    tail = f"预期串口 {serial}" if serial else "串口待运行时解析"
    return f"{target.family_label} 实例 {target.index} 未运行，{tail}"


__all__ = [
    "BASE_CONSOLE_PORT", "EmulatorBinding", "EmulatorTarget",
    "SERIAL_SOURCE_MANUAL", "SERIAL_SOURCE_PROCESS", "SERIAL_SOURCE_MANAGER",
    "SERIAL_SOURCE_ADB", "SERIAL_SOURCE_EXPECTED",
    "expected_serial", "config_target_identity", "online_alias",
    "discover_process_bindings",
    "discover_bindings", "manager_bindings", "resolve_target",
    "resolve_target_from_facts", "describe_target", "manager_instances",
]
