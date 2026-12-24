# -*- coding: utf-8 -*-
"""模拟器实例的实际串口身份解析（仅认已确认的进程监听端口）。

## 口径（2026-12-23 重构）

- 雷电 / MuMu 配置只需“模拟器类型 + 实例索引”；
- 实际串口只来自**运行中实例的 VM / 雷电 NAT 网络进程的真实 TCP LISTEN 端口**：
  * 雷电14 在该机处于 VBoxNetNAT 转发模式时，实例0 的 ADB 端口由
    ``VBoxNetNAT.exe --network LdNatNetwork0`` 监听，而不是由
    ``dnplayer.exe`` / ``Ld9BoxHeadless.exe`` 监听；NAT 网络名末尾数字
    是该实例的索引（仍以实际 LISTEN 端口生成绑定）；
  * LD 常规通配监听（``0.0.0.0:<port>``）使用独立本机端点
    ``127.0.0.2:<port>``，避免同索引 MuMu 的 ``127.0.0.1:<port>`` 回环
    legacy 监听抢占同一地址/端口；
  * MuMu 新版（Android 15 NAT 等）实际 ADB 端点来自管理器报告的
    ``adb_host_ip:adb_port``，且必须由该实例进程真实 LISTEN 该端口确认；
    未报告时才回退标准 emulator 端口；
- MuMu 端口变化由真实监听事实决定，不按索引推算；
- 管理器报告的“运行中”、没有监听端口的进程、实例索引公式都**不能**
  伪造成串口归属，也不参与冲突判断；
- 启动模拟器前不检查其它实例的端口/串口；启动完成后由真实监听端口
  得到实际串口，再由 ADB 在线状态判断是否可操作；
- 只有真实监听事实本身存在歧义（同一实例多个不同端口、多个实际进程
  声称同一端口）才作为冲突阻断；
- “其他/手动串口”模式仍使用配置里的串口；LD/MuMu 的旧手动串口值只作
  历史数据保留，不参与解析与冲突判断。
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from backend.core.emulator_env import KIND_LD, KIND_MUMU, KIND_OTHER
from backend.core.legacy.Control.adb_bootstrap import serial_aliases

logger = logging.getLogger("EmulatorPorts")

#: 常规模拟器多开 ADB 监听端口范围（只用于识别 VM 的 ADB TCP 口）
EMULATOR_PORT_MIN = 5554
EMULATOR_PORT_MAX = 5600
#: LD 通配监听（0.0.0.0）的独立本机回环地址：与 MuMu legacy 的
#: 127.0.0.1 监听互不抢占，保证同实例索引的 LD/MuMu 可同时工作。
LD_WILDCARD_LOOPBACK = "127.0.0.2"

_MUMU_HINT_TTL = 2.0
_MUMU_HINT_CACHE: dict[str, tuple[float, dict[int, tuple[str, int]]]] = {}

_FAMILY_LABEL = {KIND_LD: "雷电", KIND_MUMU: "MuMu", KIND_OTHER: "其它"}
_INDEX_KEYS = {KIND_LD: "雷电实例索引", KIND_MUMU: "MuMu实例索引"}

#: 最终串口/运行事实来源（只保留真实存在的两种来源）
SERIAL_SOURCE_PROCESS = "process"     # 确认的进程 + 实际 LISTEN 端口
SERIAL_SOURCE_MANUAL = "manual"       # 其他/手动模式显式填写串口


@dataclass(frozen=True)
class EmulatorBinding:
    """一条已确认的运行中实例绑定：进程 + 实际监听端口。"""

    family: str
    index: int
    serial: str
    pid: int = 0
    port: int = 0
    source: str = "process"
    running: bool = True

    @property
    def family_label(self) -> str:
        return _FAMILY_LABEL.get(self.family, self.family)

    @property
    def confirmed_serial(self) -> bool:
        """只有真实进程 + 有效监听端口才是可用归属事实。"""
        return bool(self.source == "process" and self.port > 0
                    and self.serial and self.running)


@dataclass
class EmulatorTarget:
    """一个配置对应的实际模拟器目标解析结果。"""

    family: str
    index: int
    configured_serial: str
    actual_serial: str = ""
    running: bool = False
    verified: bool = False
    conflict: str = ""
    note: str = ""
    binding: Optional[EmulatorBinding] = None
    all_bindings: list[EmulatorBinding] = field(default_factory=list)
    manual: bool = False
    serial_source: str = ""
    running_source: str = ""
    observed_at: float = 0.0
    snapshot_id: str = ""
    adb_online: bool = False
    online_serial: str = ""

    @property
    def family_label(self) -> str:
        return _FAMILY_LABEL.get(self.family, self.family)

    @property
    def usable_serial(self) -> str:
        """可安全用于 adb 控制/截图的 serial；冲突/未解析时为空。"""
        return "" if self.conflict else self.actual_serial

    @property
    def binding_serial(self) -> str:
        return str(self.binding.serial or "") if self.binding is not None else ""

    @property
    def aliases(self) -> tuple[str, ...]:
        values: set[str] = set()
        for text in (self.actual_serial, self.online_serial,
                     self.configured_serial if self.manual else ""):
            if text:
                values |= set(serial_aliases(text))
        return tuple(sorted(values))


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _cfg_get(config, key: str, default=None):
    if config is None:
        return default
    try:
        return config.get_config(key, default)
    except Exception:
        return default


def config_target_identity(config) -> tuple[str, int]:
    """配置 → ``(family, instance_index)``；异常/None 按 other/0 处理。"""
    if config is None:
        return KIND_OTHER, 0
    from backend.core.emulator_env import detect_emulator_kind

    try:
        family = detect_emulator_kind(config)
    except Exception:
        family = KIND_OTHER
    if family in _INDEX_KEYS:
        index = _as_int(_cfg_get(config, _INDEX_KEYS[family], 0), 0)
    else:
        index = 0
    return family, index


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
    # MuMu 12 / Android 15 的 VM 进程：``... MuMuNxDevice.exe -v 3 --vm
    # MuMuPlayer-15.0 -3``（实例号同时出现在 -v 与 --vm 末尾）。
    match = re.search(r"--vm\s+MuMuPlayer-[\d.]+[\s-]+(\d+)", text)
    if match:
        return int(match.group(1))
    match = re.search(r"--comment\s+MuMuPlayer-[\d.]+-(\d+)", text)
    if match:
        return int(match.group(1))
    match = re.search(r"MuMuPlayer-[\d.]+-(\d+)", text)
    if match:
        return int(match.group(1))
    # 兜底：仅对已识别的 MuMu VM 进程接受显式 ``-v <index>``。
    match = re.search(r"(?:^|\s)-v\s+(\d+)(?:\s|$)", text)
    return int(match.group(1)) if match else -1


def _is_ld_instance_process(name: str) -> bool:
    """雷电 VM/播放器进程名。

    旧版/新版分别使用 ``Ld9BoxHeadless`` / ``LdVBoxHeadless`` / ``dnplayer``；
    同时接受 ``Ld<数字>BoxHeadless``，避免新引擎仅改前缀数字就失去识别。
    """
    lowered = str(name or "").strip().lower()
    return bool(
        lowered in ("dnplayer.exe", "ldvboxheadless.exe")
        or re.fullmatch(r"ld\d*boxheadless\.exe", lowered)
    )


def _ld_nat_network_index(cmdline: str) -> int:
    """``VBoxNetNAT.exe --network LdNatNetwork<index>`` → 雷电实例索引。"""
    match = re.search(
        r"(?:^|\s)--network(?:\s+|=)[\"']?LdNatNetwork(\d+)[\"']?(?=\s|$)",
        str(cmdline or ""), re.IGNORECASE)
    return int(match.group(1)) if match else -1


def _cmdline_index(name: str, cmdline: str) -> tuple[str, int]:
    """从 VM/播放器进程命令行识别 (family, index)；识别失败返回 ("", -1)。"""
    name = str(name or "").lower()
    if name in ("mumuvmmheadless.exe", "mumunxmain.exe", "mumuplayer.exe",
                "mumunxdevice.exe"):
        return KIND_MUMU, _mumu_index_from_cmdline(cmdline)
    if _is_ld_instance_process(name):
        return KIND_LD, _ld_index_from_cmdline(cmdline)
    # 雷电14 的 VBoxNetNAT 网络组件负责转发 ADB 端口（真机实测 5555
    # 由 VBoxNetNAT.exe --network LdNatNetwork0 监听）。它只提供实例索引
    # 身份；端口仍必须由该 PID 真实 LISTEN，不能仅凭网络名生成串口。
    if name == "vboxnetnat.exe":
        return KIND_LD, _ld_nat_network_index(cmdline)
    return "", -1


def _adb_serial_from_port(port: int) -> str:
    """模拟器 VM 的 ADB 监听端口 → adb serial（console port = adb port - 1）。"""
    return f"emulator-{int(port) - 1}" if int(port) > 0 else ""


def _is_emulator_listen_port(port: int) -> bool:
    return EMULATOR_PORT_MIN <= int(port) <= EMULATOR_PORT_MAX


def _is_wildcard_ip(ip: str) -> bool:
    return str(ip or "").strip() in ("", "0.0.0.0", "::")


def _serial_for_listener(family: str, port: int, listen_ip: str = "") -> str:
    """实际 LISTEN 端口 → 可唯一访问该监听者的 ADB serial/端点。

    * LD 绑定通配地址时使用 ``127.0.0.2:<port>``：LD 的 wildcard 监听可由
      任意本机回环地址访问，而 MuMu 常同时占用 ``127.0.0.1:<同端口>``；
      用 .2 可稳定区分同实例索引的两个实例。
    * LD 绑定明确回环 127.0.0.1 时沿用 emulator 串口。
    * MuMu 动态 ADB 端点由 ``_mumu_endpoint_serial`` 处理；无动态信息回退
      标准 emulator 串口。
    """
    if family == KIND_LD and _is_wildcard_ip(listen_ip):
        return f"{LD_WILDCARD_LOOPBACK}:{int(port)}"
    return _adb_serial_from_port(port)


def _endpoint_serial(host: str, port: int) -> str:
    """管理器报告的 ADB 主机/端口 → ``adb connect`` 使用的物理端点串口。"""
    text = str(host or "").strip()
    if text.lower() == "localhost":
        text = "127.0.0.1"
    if _is_wildcard_ip(text):
        text = "127.0.0.1"
    if not text or int(port) <= 0:
        return ""
    return f"{text}:{int(port)}"


def _mumu_manager_from_process(proc: dict) -> str:
    """从 MuMu VM/设备进程位置向上找到 MuMuManager.exe（不依赖用户配置）。"""
    from backend.core.emulator_env import find_mumu_manager

    raw = str(proc.get("exe") or "").strip()
    if not raw:
        argv = proc.get("cmdline") or []
        if isinstance(argv, (list, tuple)) and argv:
            raw = str(argv[0] or "").strip().strip('"')
        else:
            raw = str(argv or "").strip().strip('"').split(" ", 1)[0]
    if not raw:
        return ""
    path = Path(raw)
    parents = list(path.parents)
    for parent in parents[:5]:
        manager = find_mumu_manager(str(parent))
        if manager is not None:
            return str(manager)
    return ""


def _mumu_adb_hints(processes: list[dict]) -> dict[int, tuple[str, int]]:
    """读取运行中 MuMu 实例的真实 ADB 入口（``adb_host_ip`` / ``adb_port``）。

    管理器输出只用于指出该实例多个监听端口中哪一个是 NAT 转发的真实 ADB 口；
    仍必须由该实例进程实际 LISTEN 该端口才生成绑定，不把管理器“运行中”当归属。
    """
    from backend.core.emulator_env import probe_mumu_instances

    managers: set[str] = set()
    for proc in processes or []:
        try:
            name = str(proc.get("name") or "")
            argv = proc.get("cmdline") or []
            cmdline = (" ".join(argv) if isinstance(argv, (list, tuple))
                       else str(argv or ""))
            family, index = _cmdline_index(name, cmdline)
            if family != KIND_MUMU or index < 0:
                continue
            manager = _mumu_manager_from_process(proc)
            if manager:
                managers.add(manager)
        except Exception:
            continue
    hints: dict[int, tuple[str, int]] = {}
    if not managers:
        return hints
    now = time.monotonic()
    for manager in sorted(managers):
        cached = _MUMU_HINT_CACHE.get(manager)
        if cached is not None and now - cached[0] < _MUMU_HINT_TTL:
            infos = cached[1]
        else:
            try:
                raw_infos = probe_mumu_instances(manager, timeout=8)
            except Exception as e:
                logger.debug("读取 MuMu 实例 ADB 入口失败（%s）: %s", manager, e)
                raw_infos = {}
            infos = {}
            for index, info in (raw_infos or {}).items():
                try:
                    port = int(getattr(info, "adb_port", 0) or 0)
                    host = str(getattr(info, "adb_host_ip", "") or "").strip()
                    declared = bool(getattr(info, "adb_endpoint_declared", False))
                    if port > 0 and host:
                        infos[int(index)] = (host, port)
                    elif declared:
                        # 新版管理器已声明 adb_port 字段但尚未上报正值：
                        # 该实例存在动态端点，不能用 legacy 端口兜底。
                        infos[int(index)] = ("", 0)
                except (TypeError, ValueError):
                    continue
            # 只缓存有明确端点/声明信息的结果；启动瞬间的空输出下次轮询重试。
            if infos:
                _MUMU_HINT_CACHE[manager] = (now, infos)
        hints.update(infos)
    return hints


def _list_emulator_processes() -> list[dict]:
    try:
        import psutil
    except Exception as e:  # pragma: no cover - psutil 是运行依赖
        logger.debug("psutil 不可用，无法枚举模拟器进程: %s", e)
        return []
    rows: list[dict] = []
    for proc in psutil.process_iter(["pid", "name", "cmdline", "exe"]):
        try:
            info = proc.info
            cmdline = " ".join(info.get("cmdline") or [])
            if _cmdline_index(info.get("name", ""), cmdline)[1] >= 0:
                rows.append(info)
        except Exception:
            continue
    return rows


def _list_tcp_connections() -> list[Any]:
    try:
        import psutil
        return list(psutil.net_connections(kind="tcp"))
    except Exception as e:
        logger.debug("读取本机 TCP 监听连接失败: %s", e)
        return []


def _listener_map(connections: list[Any]) -> dict[int, list[tuple[int, str]]]:
    """TCP LISTEN → {pid: [(port, ip), ...]}（只保留真实监听连接）。"""
    pid_listens: dict[int, list[tuple[int, str]]] = {}
    for conn in connections or []:
        try:
            laddr = getattr(conn, "laddr", None)
            if laddr is None or str(getattr(conn, "status", "")).upper() != "LISTEN":
                continue
            pid = _as_int(getattr(conn, "pid", 0))
            port = _as_int(getattr(laddr, "port", 0))
            if pid and 0 < port <= 65535:
                ip = str(getattr(laddr, "ip", "") or "")
                pid_listens.setdefault(pid, []).append((port, ip))
        except Exception:
            continue
    return pid_listens


def _process_bindings(processes: list[dict],
                      connections: list[Any],
                      mumu_adb_hints: dict[int, tuple[str, int]] | None = None,
                      ) -> list[EmulatorBinding]:
    """只返回“已识别实例进程 + 实际 LISTEN 端口”的确认绑定。

    没有监听端口的进程、端口不在常规范围的连接一律不生成绑定；不再用
    实例索引推算 expected serial，也不产生任何合成所有权。
    """
    hints: dict[int, tuple[str, int]] = {}
    for key, value in (mumu_adb_hints or {}).items():
        try:
            host, port = value
            if int(port) > 0 and str(host or "").strip():
                hints[int(key)] = (str(host).strip(), int(port))
        except (TypeError, ValueError):
            continue
    # 每个进程的全部 TCP LISTEN (port, ip)：动态 ADB 端口可能不在标准范围。
    pid_listens = _listener_map(connections)
    bindings: list[EmulatorBinding] = []
    for proc in processes or []:
        name = str(proc.get("name") or "")
        raw_cmd = proc.get("cmdline") or []
        cmdline = " ".join(raw_cmd) if isinstance(raw_cmd, (list, tuple)) else str(raw_cmd)
        family, index = _cmdline_index(name, cmdline)
        if not family or index < 0:
            continue
        pid = _as_int(proc.get("pid"))
        raw_listens = pid_listens.get(pid, [])
        ports = sorted({port for port, _ip in raw_listens})
        # MuMu 新版：管理器报告的 NAT ADB 端口由该进程实际 LISTEN 时，它是
        # 该实例真正的 ADB 入口；legacy 同索引端口（如 5561）不参与绑定，
        # 否则会与同索引 LD 的 wildcard 监听误判成冲突/串线。
        hint = hints.get(index) if family == KIND_MUMU else None
        if hint is not None:
            hint_host, hint_port = hint
            if hint_port > 0 and hint_port in ports:
                serial = _endpoint_serial(hint_host, hint_port)
                if serial:
                    bindings.append(EmulatorBinding(
                        family=family, index=index, serial=serial, pid=pid,
                        port=hint_port, source="process", running=True))
            # 新版 MuMu 只认管理器声明的动态 ADB 端口（仍须进程真实 LISTEN）；
            # 声明尚未就绪/端口不匹配时宁可不绑定，也不回退 legacy 串口。
            continue
        if (family == KIND_MUMU
                and any(not _is_emulator_listen_port(port) for port in ports)):
            # 看到动态/服务端口但管理器提示尚未就绪：不把 legacy 同索引口
            # 当成真实 ADB 归属，避免与同索引 LD 串线。
            continue
        for port in ports:
            if not _is_emulator_listen_port(port):
                continue
            listen_ips = [ip for p, ip in raw_listens if p == port]
            listen_ip = next((ip for ip in listen_ips if ip), "")
            serial = _serial_for_listener(family, port, listen_ip)
            if serial:
                bindings.append(EmulatorBinding(
                    family=family, index=index, serial=serial, pid=pid,
                    port=port, source="process", running=True))
    return bindings


def discover_process_bindings(processes: list[dict] | None = None,
                              connections: list[Any] | None = None,
                              mumu_adb_hints: dict[int, tuple[str, int]] | None = None,
                              ) -> list[EmulatorBinding]:
    """采集真实进程 + 实际监听端口绑定。

    真实扫描时只向 MuMu 管理器读取 ``adb_host_ip/adb_port`` 作为“多个监听端口中
    哪个是 ADB 入口”的定位提示；该端口必须由实例进程真实 LISTEN 才生成绑定。
    管理器“运行中”状态、无监听进程的实例绝不生成绑定。
    """
    real_scan = processes is None
    if processes is None:
        processes = _list_emulator_processes()
    if connections is None:
        connections = _list_tcp_connections()
    if mumu_adb_hints is None:
        mumu_adb_hints = _mumu_adb_hints(processes) if real_scan else {}
    return _process_bindings(processes, connections, mumu_adb_hints)


def discover_ld_manager_bindings(install_path: str = "", *,
                                 connections: list[Any] | None = None,
                                 instances: dict[int, Any] | None = None,
                                 ) -> list[EmulatorBinding]:
    """LD 管理器 PID 兜底发现：管理器只提供 ``实例索引 → 进程 PID``。

    仅在常规进程命令行扫描没有识别到该实例时使用。管理器报告“运行中”本身
    绝不生成串口；必须由 ``list2`` 给出的 PID 真实 LISTEN 常规模拟器端口，
    再按与主路径相同的 ``127.0.0.2:<port>`` 规则生成绑定。
    """
    if instances is None:
        if not install_path:
            return []
        from backend.core.emulator_env import find_ld_console, probe_ld_instances

        console = find_ld_console(install_path)
        if console is None:
            return []
        instances = probe_ld_instances(console)
    if not isinstance(instances, dict):
        return []
    if connections is None:
        connections = _list_tcp_connections()
    pid_listens = _listener_map(connections)
    bindings: list[EmulatorBinding] = []
    seen: set[tuple[int, int, int]] = set()
    for raw_index, info in instances.items():
        index = _as_int(raw_index, -1)
        if index < 0:
            continue
        try:
            pids = getattr(info, "process_ids", ()) or ()
        except Exception:
            continue
        for raw_pid in pids:
            pid = _as_int(raw_pid, 0)
            if pid <= 0:
                continue
            for port, ip in pid_listens.get(pid, ()):
                if not _is_emulator_listen_port(port):
                    continue
                serial = _serial_for_listener(KIND_LD, port, ip)
                if not serial:
                    continue
                key = (index, pid, port)
                if key in seen:
                    continue
                seen.add(key)
                bindings.append(EmulatorBinding(
                    family=KIND_LD, index=index, serial=serial, pid=pid,
                    port=port, source="process", running=True))
    return bindings


def _confirmed_bindings(bindings: Iterable[EmulatorBinding] | None
                        ) -> list[EmulatorBinding]:
    out: list[EmulatorBinding] = []
    seen: set[tuple[str, int, str, int, int]] = set()
    for binding in bindings or []:
        try:
            if not isinstance(binding, EmulatorBinding):
                continue
            if not binding.confirmed_serial:
                continue
            key = (binding.family, int(binding.index), str(binding.serial),
                   int(binding.port), int(binding.pid))
            if key in seen:
                continue
            seen.add(key)
            out.append(binding)
        except Exception:
            continue
    return out


def _online_alias(serial: str, states: dict[str, str]) -> str:
    """返回 ``serial`` 或其同设备 ADB 别名中当前 ``device`` 的一个；都离线返回空。"""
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
    """公开的同设备在线串口选择（SerialAuthority/API 统一复用）。"""
    return _online_alias(serial, states)


def _ld_wildcard_adb_aliases(binding: EmulatorBinding,
                             facts: list[EmulatorBinding]) -> list[str]:
    """LD 通配监听的 ADB 展示别名（仅在不会被同索引 MuMu 串用时）。

    真机 LD14 会在 ADB 中自动登记为 ``emulator-<console>``（如
    ``0.0.0.0:5555`` → ``emulator-5554``），而 Xuan 为同索引 MuMu 共存把
    该监听稳定解析为 ``127.0.0.2:5555``。两者指向同一实际监听；若没有
    同索引 MuMu（其 legacy 监听也可能显示为同一 emulator 别名），可直接
    采用 ADB 已在线别名，无需每次先额外 ``adb connect 127.0.0.2``。
    """
    if binding.family != KIND_LD:
        return []
    match = re.fullmatch(r"127\.0\.0\.2:(\d+)", str(binding.serial or ""))
    if match is None:
        return []
    port = _as_int(match.group(1), 0)
    if not _is_emulator_listen_port(port):
        return []
    for other in facts:
        same_binding = (
            other.family == binding.family and other.index == binding.index
            and other.pid == binding.pid and other.port == binding.port
            and other.serial == binding.serial)
        if same_binding:
            continue
        # 同索引 MuMu 的 legacy 端口可能与 LD 通配端口号相同，ADB 别名归属
        # 有歧义；此时坚持等真实端点在线（由安全 connect 建立独立 transport）。
        if other.family == KIND_MUMU and other.index == binding.index:
            return []
        if other.port == port:
            return []
    candidate = _adb_serial_from_port(port)
    if not candidate:
        return []
    return [candidate, *sorted(serial_aliases(candidate))]


def _serials_same_device(first: str, second: str) -> bool:
    if not first or not second:
        return False
    return bool(serial_aliases(first) & serial_aliases(second))


def _unresolved_note(target: EmulatorTarget) -> str:
    text = (f"尚未发现{target.family_label}实例 {target.index} 的进程 ADB 监听端口"
            "（实例可能未运行或仍在启动）")
    if target.configured_serial:
        text += (f"；配置里的旧串口 {target.configured_serial} 已忽略，"
                 f"{target.family_label}以实例实际监听端口为准")
    return text


def resolve_target_from_facts(config, bindings: list[EmulatorBinding],
                              states: dict[str, str]) -> EmulatorTarget:
    """纯策略解析：只消费确认的进程监听绑定 + ADB 状态，不做 I/O。

    * LD/MuMu：忽略配置串口与索引推算；只使用真实进程监听端口反推的
      serial。未发现监听端口 → ``actual_serial=""``、``running=False``、
      ``conflict=""``，由启动/就绪流程等待或提示未运行；
    * 其他/手动模式：使用配置串口，ADB 在线状态只证明可操作；
    * 冲突只来自实际监听事实的歧义/重复，不比较“预期串口”，不看管理器
      运行标记。
    """
    facts = _confirmed_bindings(bindings)
    states = {str(k): str(v) for k, v in (states or {}).items()}
    family, index = config_target_identity(config)
    configured = str(_cfg_get(config, "串口", "") or "").strip().replace("：", ":")
    target = EmulatorTarget(
        family=family, index=index, configured_serial=configured,
        all_bindings=list(facts))

    if family == KIND_OTHER:
        other_type = _as_int(_cfg_get(config, "模拟器类型", 0))
        other_mode = _as_int(_cfg_get(config, "截图模式", 0))
        if other_type == 3 and other_mode in (3, 4):
            target.conflict = (
                "手动串口不允许选择 LD/MuMu 截图模式；"
                "请选择 DroidCastRaw 或 U2")
            return target
        target.manual = bool(configured)
        target.actual_serial = configured
        target.serial_source = SERIAL_SOURCE_MANUAL if configured else ""
        online = _online_alias(configured, states) if configured else ""
        target.online_serial = online
        target.adb_online = bool(online)
        target.running = False
        target.running_source = ""
        if not configured:
            target.note = "当前为其他/手动模式，请填写串口并确认模拟器已启动"
        return target

    # 显式类型与截图模式必须一致（配置页门禁；与串口冲突无关）。
    explicit = _as_int(_cfg_get(config, "模拟器类型", 0))
    mode = _as_int(_cfg_get(config, "截图模式", 0))
    expected_mode = {KIND_LD: 4, KIND_MUMU: 3}.get(family)
    if explicit in (1, 2) and expected_mode is not None and mode != expected_mode:
        target.conflict = (
            f"模拟器类型={target.family_label}，但截图模式={mode}；"
            f"{target.family_label} 必须使用截图模式 {expected_mode}。"
            "请重新选择模拟器类型并在配置页保存")
        return target

    # LD/MuMu：配置串口不再参与解析，manual 永远 False。
    target.manual = False
    candidates = [b for b in facts if b.family == family and b.index == index]

    if len(candidates) > 1:
        ports = "、".join(
            f"{b.serial}（pid={b.pid}, port={b.port}）" for b in candidates)
        target.conflict = (
            f"检测到{target.family_label}实例 {index} 存在多个实际监听端口：{ports}；"
            "无法唯一确定控制串口，请先关闭重复或残留的实例进程后重试")
        target.binding = candidates[0]
        target.actual_serial = candidates[0].serial
        target.serial_source = SERIAL_SOURCE_PROCESS
        target.running = False
        return target

    if not candidates:
        target.actual_serial = ""
        target.running = False
        target.verified = False
        target.serial_source = ""
        target.running_source = ""
        target.note = _unresolved_note(target)
        return target

    binding = candidates[0]
    # 只有实际 ADB 端点/串口别名重叠（真会串线到同一 endpoint）才冲突。
    # LD wildcard 用独立 127.0.0.2、MuMu 动态 NAT 用其真实端口时，同端口号
    # 但不同本机端点并不冲突。
    aliases = serial_aliases(binding.serial)
    foreign = [
        b for b in facts
        if (b.family, b.index) != (family, index)
        and (aliases & serial_aliases(b.serial))
    ]
    if foreign:
        owner = foreign[0]
        target.binding = binding
        target.actual_serial = binding.serial
        target.serial_source = SERIAL_SOURCE_PROCESS
        target.running = True
        target.running_source = SERIAL_SOURCE_PROCESS
        target.conflict = (
            f"实际 ADB 端点 {binding.serial}（监听端口 {binding.port}）同时被"
            f"{target.family_label}实例 {index} 与{owner.family_label}实例 "
            f"{owner.index}（pid={owner.pid}）监听，无法确定归属；"
            "请关闭重复实例后重试")
        return target

    online = _online_alias(binding.serial, states)
    if not online:
        for alias in _ld_wildcard_adb_aliases(binding, facts):
            if states.get(alias) == "device":
                online = alias
                break
    target.binding = binding
    target.actual_serial = binding.serial
    target.online_serial = online
    target.adb_online = bool(online)
    target.running = True
    target.verified = True
    target.running_source = SERIAL_SOURCE_PROCESS
    target.serial_source = SERIAL_SOURCE_PROCESS
    notes: list[str] = []
    if configured and not _serials_same_device(configured, binding.serial):
        notes.append(
            f"配置串口 {configured} 已忽略：{target.family_label}实例 {index} "
            f"实际监听端口 {binding.port}（{binding.serial}）")
    target.note = "；".join(notes)
    return target


def resolve_target(config, bindings: list[EmulatorBinding] | None = None,
                   states: dict[str, str] | None = None) -> EmulatorTarget:
    """解析入口。

    - 生产调用 ``resolve_target(cfg)`` → 权威类 ``get_serial_authority``
      负责进程监听事实缓存与 ADB 状态缓存；
    - 显式传入绑定/状态 → 纯策略（诊断/测试），不做 I/O。
    """
    if config is None:
        return resolve_target_from_facts(None, [], {})
    if bindings is None and states is None:
        from backend.core.serial_authority import get_serial_authority
        return get_serial_authority().resolve_target(config)
    if bindings is None:
        bindings = discover_process_bindings()
    if states is None:
        from backend.core.legacy.Control.adb_bootstrap import adb_device_states
        try:
            states = adb_device_states()
        except Exception as e:
            logger.debug("读取 ADB 状态失败（按空处理）: %s", e)
            states = {}
    return resolve_target_from_facts(config, list(bindings), dict(states))


def describe_target(target: EmulatorTarget | None) -> str:
    if target is None:
        return "未解析模拟器目标"
    if target.conflict:
        return target.conflict
    if target.family == KIND_OTHER:
        if target.configured_serial:
            state = "ADB 在线" if target.adb_online else "ADB 未在线"
            return f"其他/手动串口 {target.configured_serial}（{state}）"
        return "其他/手动模式尚未配置串口"
    if target.actual_serial:
        text = (f"{target.family_label}实例 {target.index} 实际监听串口 "
                f"{target.actual_serial}（pid={target.binding.pid if target.binding else 0}，"
                f"端口={target.binding.port if target.binding else 0}）")
        if target.online_serial and target.online_serial != target.actual_serial:
            text += f"，ADB 在线别名 {target.online_serial}"
        return text
    return target.note or _unresolved_note(target)


__all__ = [
    "EMULATOR_PORT_MIN", "EMULATOR_PORT_MAX",
    "SERIAL_SOURCE_PROCESS", "SERIAL_SOURCE_MANUAL",
    "EmulatorBinding", "EmulatorTarget", "config_target_identity",
    "discover_process_bindings", "discover_ld_manager_bindings",
    "_process_bindings", "online_alias",
    "resolve_target", "resolve_target_from_facts", "describe_target",
]
