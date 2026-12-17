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

import json
import logging
import re
from dataclasses import dataclass, field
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

    @property
    def family_label(self) -> str:
        return _FAMILY_LABEL.get(self.family, self.family)

    @property
    def usable_serial(self) -> str:
        """可安全用于 adb 控制/截图的 serial；冲突时为空。"""
        return "" if self.conflict else (self.actual_serial or self.configured_serial)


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


def discover_bindings(processes: list[dict] | None = None,
                      connections: list[Any] | None = None,
                      mumu_instances: dict[int, Any] | None = None,
                      ld_instances: dict[int, Any] | None = None,
                      ) -> list[EmulatorBinding]:
    """收集当前所有模拟器实例的真实 adb 绑定（进程端口优先，管理器补充）。"""
    if processes is None:
        processes = _list_emulator_processes()
    if connections is None:
        connections = _list_tcp_connections()
    bindings = _process_bindings(processes, connections)
    bindings += _manager_bindings(mumu_instances, ld_instances)
    return _dedup_bindings(bindings)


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
        probe_mumu_instance,
    )
    mumu: dict[int, Any] = {}
    ld: dict[int, Any] = {}
    manager = find_mumu_manager(_default_mumu_path())
    if manager:
        # 先拿到实例列表；新版 MuMu 的 info 是 JSON（旧解析器可能仅支持文本）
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
    """从 ``MuMuManager info -v all`` 读取实例索引。"""
    import subprocess
    try:
        done = subprocess.run([str(manager), "info", "-v", "all"],
                              capture_output=True, text=True, timeout=15,
                              encoding="utf-8", errors="ignore")
        data = json.loads(done.stdout or "{}")
        if isinstance(data, dict):
            return sorted(int(k) for k in data if str(k).isdigit())
    except Exception as e:
        logger.debug("读取 MuMu 实例列表失败: %s", e)
    return []


def _adb_states() -> dict[str, str]:
    try:
        from backend.core.legacy.Control.adb_bootstrap import adb_device_states
        return adb_device_states()
    except Exception as e:
        logger.debug("读取 adb 设备列表失败（身份解析降级）: %s", e)
        return {}


def resolve_target(config, bindings: list[EmulatorBinding] | None = None,
                   states: dict[str, str] | None = None) -> EmulatorTarget:
    """解析配置对应的模拟器实例、实际串口与归属冲突。"""
    family = detect_emulator_kind(config)
    index = _as_int(config.get_config(_INDEX_KEYS.get(family, ""), 0)) if family in _INDEX_KEYS else 0
    configured = str(config.get_config("串口", "") or "").strip().replace("：", ":")
    expected = expected_serial(family, index)
    target = EmulatorTarget(
        family=family, index=index, configured_serial=configured,
        expected_serial=expected, actual_serial=configured or expected,
        all_bindings=list(bindings or []))
    if family == KIND_OTHER:
        return target

    # 显式类型优先于截图模式，但二者必须一致：否则会出现“按雷电索引解析串口、
    # 却用 MuMu 截图 DLL”的混合状态。旧配置 type=0 由截图模式推断，不做此检查。
    explicit = _as_int(config.get_config("模拟器类型", 0))
    mode = _as_int(config.get_config("截图模式", 0))
    expected_mode = {KIND_LD: 4, KIND_MUMU: 3}.get(family)
    if explicit in (1, 2) and expected_mode is not None and mode != expected_mode:
        target.conflict = (
            f"模拟器类型={target.family_label}，但截图模式={mode}；"
            f"{target.family_label} 必须使用截图模式 {expected_mode}。"
            "请重新选择模拟器类型并在配置页保存")
        target.actual_serial = configured or expected
        return target

    if bindings is None:
        bindings = discover_bindings()
        target.all_bindings = list(bindings)
    states = _adb_states() if states is None else states

    target_binding = next(
        (b for b in bindings if b.family == family and b.index == index), None)
    # 先看配置串口的归属；只有配置串口没有归属时才看期望串口。
    serial_owner = next((b for b in bindings if b.serial == configured), None) \
        or next((b for b in bindings if b.serial == expected), None)
    manual_ld = family == KIND_LD and bool(configured)

    if manual_ld and target_binding is not None:
        if _serials_same_device(configured, target_binding.serial):
            # 手动串口优先；若手动填的是离线别名而实例绑定串口在线，则用在线那个。
            actual = configured
            if (states.get(target_binding.serial) == "device"
                    and states.get(configured) != "device"):
                actual = target_binding.serial
            target.actual_serial = actual
            target.binding = target_binding
            target.verified = target_binding.source == "process" or bool(
                states.get(target_binding.serial) == "device")
            target.running = bool(target_binding.running)
            if actual != configured:
                target.note = (
                    f"手动串口 {configured} 与实例实际串口 {actual} 为同一设备的 ADB 别名，"
                    f"运行时使用在线串口 {actual}")
            return target
        target.conflict = (
            f"手动串口 {configured} 与{target.family_label}实例 {index} 的实际串口 "
            f"{target_binding.serial} 不一致；请核对串口或实例索引，避免控制信号发到错误的模拟器")
        target.actual_serial = configured
        target.running = False
        return target

    if not manual_ld and target_binding is not None:
        target.actual_serial = target_binding.serial
        target.binding = target_binding
        target.verified = target_binding.source == "process" or bool(
            states.get(target_binding.serial) == "device")
        target.running = bool(target_binding.running)
        if configured and configured != target_binding.serial:
            target.note = (
                f"{target.family_label} 实例 {index} 实际串口为 "
                f"{target_binding.serial}（配置为 {configured}；"
                f"MuMu 端口被占会自动 +1）")
        return target

    if serial_owner is not None:
        if serial_owner.family == family and serial_owner.index == index:
            target.actual_serial = serial_owner.serial
            target.binding = serial_owner
            target.running = bool(serial_owner.running)
            target.verified = True
            if manual_ld and configured != serial_owner.serial:
                target.note = (
                    f"手动串口 {configured} 与实例实际串口 {serial_owner.serial} "
                    f"为同一设备的 ADB 别名")
            return target
        target.conflict = (
            f"串口 {serial_owner.serial} 当前属于 {serial_owner.family_label}"
            f" 实例 {serial_owner.index}，但配置要求 {target.family_label}"
            f" 实例 {index}；控制信号可能发到错误的模拟器。"
            f"请先关闭 {serial_owner.family_label} 实例 {serial_owner.index}，"
            f"或把配置改为实际所属实例后再启动")
        target.actual_serial = serial_owner.serial
        target.running = False
        return target

    if manual_ld:
        # 无绑定/归属事实（模拟器未运行或运行时未识别）：手动串口仍可用，但标记未验证。
        target.actual_serial = configured
        if states.get(configured) == "device":
            target.running = True
            target.note = "按手动串口使用；adb 在线，但未能确认它属于配置的雷电实例"
        else:
            target.note = "按手动串口使用；未能确认串口归属（模拟器可能未运行或未识别到该实例）"
        return target

    # 没有进程/端口事实：只能用 adb 在线状态做弱判断（保留旧行为，避免误伤真机）
    if configured and states.get(configured) == "device":
        target.running = True
        target.actual_serial = configured
        target.note = "adb 中存在该串口，但未能确认它属于配置的模拟器实例"
        return target
    target.actual_serial = expected or configured
    if family == KIND_LD and not configured and not expected:
        target.note = (
            f"无法按雷电实例索引 {index} 推算串口；请启动模拟器由运行时解析，"
            f"或在配置页手动填写串口 / 从串口列表选择")
    return target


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
    "expected_serial", "discover_bindings", "resolve_target",
    "describe_target", "manager_instances",
]
