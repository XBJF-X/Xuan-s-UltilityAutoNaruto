# -*- coding: utf-8 -*-
"""ADB 设备就绪等待（修复 adb server 冷启动导致的 MiniTouch 初始化失败）。

背景
----
程序退出时会执行 ``adb kill-server`` 清理残留 adb 进程（issue #4），因此下次
运行时首次访问 adb 会触发 adb server 冷启动。adb server 启动后需要异步扫描
本机模拟器端口，刚启动瞬间 ``adb devices`` 可能枚举不到 ``emulator-xxxx``；
此时 MiniTouch（minidevice）立刻发命令就会抛
``device 'emulator-5560' not found``——即"第一次启动调度器失败、等几秒后
手动重启调度器又能成功"的竞态。

本模块提供 :func:`ensure_adb_device`：在创建控制实例之前，等待目标串口出现在
adb 设备列表中（state=device）：

- ``ip:port`` 串口：额外主动 ``adb connect`` 兜底（server 未扫描到该端口时）；
- 本机模拟器串口（``emulator-xxxx`` / ``127.0.0.1:xxxx``）：等待一定时间仍未
  出现则重启一次 adb server，强制重新扫描本机模拟器端口（只做一次，避免反复
  重启影响其他正在运行的配置）。

超时返回 False，由调用方给出明确报错，不抛出异常。
"""
from __future__ import annotations

import logging
import re
import time

# ip:port 串口（如 127.0.0.1:5555 / 192.168.1.2:7555）
_IP_PORT_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}:\d+$")
# 本机模拟器串口：emulator-5560（adb server 扫描本机端口自动发现）
# 或已手动 adb connect 的 127.0.0.1:5561
_LOCAL_EMULATOR_RE = re.compile(r"^emulator-\d+$|^127\.0\.0\.1:\d+$")
# 通用 adb 串口（USB 设备常用纯字母数字序列号；不含 : . - 等分隔符，
# 避免把 emulator_xxx / 127.0.0.1（缺端口）误判成合法 USB 序列号）
_USB_SERIAL_RE = re.compile(r"^[A-Za-z0-9]{3,64}$")


def validate_serial_format(serial) -> tuple[bool, str]:
    """校验串口“填写格式”（不查询 adb），返回 ``(是否合法, 提示)``。

    区分三类问题：
    * 未填写；
    * 已填写但格式不符合本项目支持的形式；
    * 格式合法（后续再查询 adb 判断设备是否存在）。
    """
    text = normalize_serial(serial)
    if not text:
        return False, ("未填写串口：请在[助手设置]中填写模拟器的 adb 串口"
                       "（如 emulator-5560 或 127.0.0.1:5555）")
    if (_LOCAL_EMULATOR_RE.match(text) or _IP_PORT_RE.match(text)
            or _USB_SERIAL_RE.match(text)):
        return True, ""
    return False, (
        f"串口格式不正确：{text}；应填写 emulator-数字、IP:端口"
        f"（如 127.0.0.1:5555）或 USB 设备序列号（不能含空格/中文）")


def describe_serial_problem(serial, states: dict | None = None) -> str:
    """给“格式合法但连不上”的串口生成可操作提示（不抛异常）。"""
    text = normalize_serial(serial)
    ok, hint = validate_serial_format(text)
    if not ok:
        return hint
    if states is None:
        try:
            states = adb_device_states()
        except Exception as e:
            return (f"无法查询 adb 设备列表（{e}）；请确认 adb 可用、"
                    f"模拟器已启动后重试")
    state = states.get(text)
    if state == "device":
        return ""
    if state:
        return (f"串口 {text} 格式正确，但当前 adb 状态为 {state}；"
                f"请确认模拟器已允许 USB 调试/已授权后重试")
    online = "、".join(f"{s}({st})" for s, st in states.items()) or "无"
    return (f"串口 {text} 格式正确，但设备不存在（当前 adb 设备：{online}）；"
            f"请确认目标实例已启动且实际监听端口正确")

DEFAULT_TIMEOUT = 15.0
DEFAULT_POLL_INTERVAL = 0.5
# 单次 adb connect 的超时（秒），避免一个 connect 卡死整个等待流程
CONNECT_TIMEOUT = 3.0
# 本机模拟器串口等待超过该秒数仍未出现 → 重启一次 adb server 强制重扫端口
RESCAN_AFTER = 3.0


def normalize_serial(serial) -> str:
    """规范化串口字符串（去空白、全角冒号转半角）。"""
    return str(serial or "").strip().replace("：", ":")


#: 本机回环 ip:port（用于解析 ADB 别名/连接目标）。
_LOOPBACK_PORT_RE = re.compile(r"^(127\.0\.0\.1|localhost|::1):(\d{2,5})$")


#: ``emulator-5560`` 这类 adb 自动发现的串口；端口丢失时可以尝试
#: ``adb connect 127.0.0.1:5561`` 恢复。注意 ADB 的 console 端口是 5554/5556，
#: 实际 TCP ADB 端口是 console+1；连 console 端口会连到模拟器控制台并触发
#: 10054/协议错乱（2026-12-14 Config_2 现场）。
_EMULATOR_SERIAL_RE = re.compile(r"^emulator-(\d{2,5})$")


def serial_candidates(serial) -> list[str]:
    """给出该串口的**同设备**在线写法（第一个永远是原值）。

    * ``emulator-N`` 追加 ``127.0.0.1:(N+1)``：
       emulator-N 的 console 端口是 N，ADB TCP 端口是 N+1；adb server
      重启/端口扫描丢失后，主动 connect 就能恢复同一设备，它的 serial
      会变成 ``127.0.0.1:(N+1)``，由 ``resolve_serial`` 自动切换。
      不能连 N：那是模拟器 console 端口，会触发 10054/协议错乱。
    不再对偶数回环端口猜测 ``port+1``：LD/MuMu 的实际端口由 SerialAuthority
    从运行进程的真实 LISTEN 端口确认，不按配置端口/实例索引推算。
    """
    serial = normalize_serial(serial)
    if not serial:
        return []
    out = [serial]
    emu = _EMULATOR_SERIAL_RE.match(serial)
    if emu:
        # emulator-N 的 ADB TCP 端口是 N+1（console=N）
        out.append(f"127.0.0.1:{int(emu.group(1)) + 1}")
    return out


def serial_aliases(serial) -> set[str]:
    """返回用于"是否同一设备"比较的规范化串口集合。

    规则（只做明确等价，不做 MuMu +1 猜测，避免把相邻实例误判成同一台）：
    - 去空白、全角冒号转半角、统一小写；
    - ``emulator-N`` ↔ ``127.0.0.1:(N+1)``（ADB TCP 端口 = console+1）；
    - ``localhost:N`` ↔ ``127.0.0.1:N``；
    - ``::1:N`` 归一为 ``127.0.0.1:N``。
    """
    text = normalize_serial(serial)
    if not text:
        return set()
    text = text.lower()
    aliases = {text}
    emu = _EMULATOR_SERIAL_RE.match(text)
    if emu:
        aliases.add(f"127.0.0.1:{int(emu.group(1)) + 1}")
        return aliases
    loop = _LOOPBACK_PORT_RE.match(text)
    if loop:
        host, port_text = loop.group(1), loop.group(2)
        port = int(port_text)
        if host in ("127.0.0.1", "localhost", "::1"):
            canonical = f"127.0.0.1:{port}"
            aliases.add(canonical)
            if port > 0:
                aliases.add(f"emulator-{port - 1}")
    return aliases


def resolve_serial(serial, states: dict | None = None,
                   logger=None) -> tuple[str, str]:
    """把手动串口解析为当前在线的同设备写法（仅精确串口/同设备别名）。

    :param serial: 配置里的串口
    :param states: 当前 adb ``{serial: state}``；None 表示自己去查（查询失败视为空）
    :param logger: 可选 logger
    :return: ``(实际串口, 说明)`` —— 说明非空时表示**发生了自动修正**，调用方应记日志

    不做 ``port+1`` 猜测；LD/MuMu 不走这个入口，实际串口由监听端口解析。
    """
    serial = normalize_serial(serial)
    if not serial:
        return serial, ""
    log = logger or logging.getLogger(__name__)
    if states is None:
        try:
            states = adb_device_states()
        except Exception as e:
            log.debug(f"查询 adb 设备列表失败（串口自增修正跳过）: {e}")
            states = {}
    if states.get(serial) == "device":
        return serial, ""
    for candidate in serial_candidates(serial)[1:]:
        if states.get(candidate) == "device":
            note = (f"串口 {serial} 不在线，检测到 {candidate} 在线"
                    f"（同设备 ADB 别名）→ 本次改用 {candidate}")
            log.warning(note)
            return candidate, note
    return serial, ""


def choose_online_serial(current: str, preferred: str = "",
                         states: dict | None = None) -> tuple[str, str]:
    """在真实在线的串口/别名中选一个，都离线时保持 ``current``。

    2026-12-15 现场：``emulator-5556`` 掉线后，恢复逻辑 connect 了
    ``127.0.0.1:5557``；实例索引仍把 ``emulator-5556`` 当成实际串口，
    无条件切回离线串口导致 5557/emulator-5556 往返 ping-pong。这里只允许
    切换到 ``adb devices`` 中状态为 ``device`` 的候选；``preferred`` 离线时
    不覆盖当前在线别名，当前/别名也都离线时保持原值交给等待/报错路径。

    :return: ``(串口, 说明)``；说明为空表示未发生变化。
    """
    current = normalize_serial(current)
    preferred = normalize_serial(preferred)
    if not current and not preferred:
        return "", ""
    if states is None:
        try:
            states = adb_device_states()
        except Exception:
            states = {}

    def _online(value: str) -> bool:
        return bool(value) and states.get(value) == "device"

    if _online(current):
        return current, ""
    if preferred and preferred != current and _online(preferred):
        return preferred, (
            f"配置串口 {current} 与实例实际串口不一致，已改用 {preferred}"
            f"（按终端管理器解析）")
    ordered: list[str] = []
    for base in (preferred, current):
        if not base:
            continue
        for candidate in [base, *serial_aliases(base), *serial_candidates(base)]:
            if candidate and candidate not in ordered:
                ordered.append(candidate)
    for candidate in ordered:
        if candidate in (current, preferred):
            continue
        if _online(candidate):
            return candidate, (
                f"串口 {current} 不在线，检测到 {candidate} 在线"
                f"（ADB 别名/端口自动修正）→ 本次改用 {candidate}")
    return current or preferred, ""


def adb_device_states() -> dict:
    """返回 ``{serial: state}``（含 offline/unauthorized）。

    首次调用会触发 adb server 启动（adbutils 内部执行 ``adb start-server``）。
    adb 不可用/查询失败时抛出异常，由调用方决定是否重试。
    """
    from backend.runtime.adb_env import ensure_bundled_adb
    ensure_bundled_adb()
    from adbutils import adb

    return {info.serial: info.state for info in adb.list()}


def _connect_adb_endpoint(adb, addr: str, log, *,
                          timeout: float = CONNECT_TIMEOUT) -> str:
    """连接明确的 ip:port；若 ADB 残留 offline "already connected" transport，
    先断开再重连一次。返回成功文本；失败/未受理返回空串。

    逆向启动顺序（MuMu 先运行、LD 后启动）实测：LD 刚监听时首轮 connect 可能
    留下 offline transport，之后 ``adb connect`` 只回 "already connected to"，
    即使 LD Android 已就绪也一直是 offline。仅在 ADB 明确回 already connected
    时做一次针对该端点的 disconnect→connect；失败只记 debug，不抛异常。
    """
    def _connect_once() -> str:
        try:
            result = adb.connect(addr, timeout=timeout)
        except Exception as e:
            log.debug("adb connect 端点 %s 失败: %s", addr, e)
            return ""
        return str(result or "").strip()

    text = _connect_once()
    if "already connected to" in text.lower():
        try:
            adb.disconnect(addr)
        except Exception as e:
            log.debug("adb disconnect 失效端点 %s 失败: %s", addr, e)
        text = _connect_once()
    low = text.lower()
    if "connected to" in low and "failed to connect" not in low:
        return text
    if text:
        log.debug("adb connect 端点 %s 未连接: %s", addr, text)
    return ""


def _try_connect(adb, serial: str, log) -> None:
    """对 ip:port 串口主动 adb connect（含 offline 残留 transport 重连）。"""
    _connect_adb_endpoint(adb, serial, log, timeout=CONNECT_TIMEOUT)


def _try_connect_candidates(adb, serial: str, log, attempted: set[str]) -> None:
    """对候选串口做一次 adb connect（只对 ip:port 候选）。

    设备从 ``adb devices`` 消失但模拟器 ADB 端口还活着时，connect 能把它重新
    加回列表；connect 本身失败只记 debug，由外层等待/重扫继续兜底。
    """
    for candidate in serial_candidates(serial)[1:]:
        if candidate in attempted or not _IP_PORT_RE.match(candidate):
            continue
        attempted.add(candidate)
        text = _connect_adb_endpoint(adb, candidate, log,
                                     timeout=CONNECT_TIMEOUT)
        if text:
            log.info("adb connect 恢复候选串口成功: %s", candidate)


def adb_local_connect_candidates(serial="", *, port: int = 0) -> list[str]:
    """生成主动 ``adb connect`` 的本地 TCP 候选（绝不把 console 端口 N 当候选）。

    - 已从实例进程/监听端口确认归属的 ``port`` 优先且只连该端口；
    - 否则由 ``serial`` 推导：``emulator-N`` 只取 ``127.0.0.1:(N+1)``（ADB TCP 别名），
      显式本机 ``ip:port`` 保留原值；不做偶数端口 +1 猜测。
    """
    try:
        bound_port = int(port or 0)
    except (TypeError, ValueError):
        bound_port = 0
    text = normalize_serial(serial)
    # 已确认的实际端点优先原样使用：LD 通配监听用 127.0.0.2:<port> 避开
    # 同端口 127.0.0.1 上的其它模拟器；MuMu 动态 NAT 端口则原样连 127.0.0.1:<port>。
    if text and _IP_PORT_RE.match(text):
        host, port_text = text.rsplit(":", 1)
        try:
            port_num = int(port_text)
        except ValueError:
            port_num = 0
        if host.startswith("127.") and 0 < port_num <= 65535:
            if bound_port and bound_port != port_num:
                return []
            return [text]
    if 0 < bound_port <= 65535:
        return [f"127.0.0.1:{bound_port}"]
    if not text:
        return []
    out: list[str] = []
    for candidate in serial_candidates(text):
        value = normalize_serial(candidate)
        if value.startswith("localhost:"):
            value = "127.0.0.1:" + value.split(":", 1)[1]
        if not _IP_PORT_RE.match(value):
            continue
        host, port_text = value.rsplit(":", 1)
        if host != "127.0.0.1":
            continue
        try:
            port_num = int(port_text)
        except ValueError:
            continue
        if not (0 < port_num <= 65535):
            continue
        if value not in out:
            out.append(value)
    return out


def connect_adb_candidates(candidates, logger=None, timeout: float = CONNECT_TIMEOUT) -> list[str]:
    """对明确的 ``ip:port`` 候选做一次有界主动 ``adb connect``。

    只做幂等连接（不重启/不重扫 ADB server、不读 adb devices），成功后由调用方
    失效串口权威缓存并重新解析；失败只记 debug 并返回空列表。
    """
    log = logger or logging.getLogger(__name__)
    values: list[str] = []
    for raw in candidates or ():
        candidate = normalize_serial(raw)
        if not _IP_PORT_RE.match(candidate) or candidate in values:
            continue
        try:
            port_num = int(candidate.rsplit(":", 1)[1])
        except (ValueError, IndexError):
            continue
        if not (0 < port_num <= 65535):
            continue
        values.append(candidate)
    if not values:
        return []
    from backend.runtime.adb_env import ensure_bundled_adb
    ensure_bundled_adb()
    from adbutils import adb

    connected: list[str] = []
    try:
        wait_timeout = max(0.1, float(timeout))
    except (TypeError, ValueError):
        wait_timeout = CONNECT_TIMEOUT
    for candidate in values:
        text = _connect_adb_endpoint(adb, candidate, log,
                                     timeout=wait_timeout)
        if text:
            log.info("adb connect 已连接候选串口: %s", candidate)
            connected.append(candidate)
    return connected


def _try_rescan_adb_server(adb, serial: str, log, states: dict | None = None) -> bool:
    """通过全局协调器重扫 ADB server（失败/被拒绝只记日志）。

    单配置恢复不再直接 ``adb.server_kill()``：有别的活跃配置或在线设备时，
    supervisor 会跳过重扫，避免把其他配置的 MiniTouch socket 一起打断。
    """
    try:
        from backend.core.legacy.Control.adb_supervisor import get_adb_supervisor

        return get_adb_supervisor().rescan(
            serial, adb=adb, logger=log, states=states)
    except Exception as e:
        log.debug("ADB 重扫协调器异常，跳过本次重扫: %s", e)
        return False


def ensure_adb_device(serial, logger=None, timeout: float = DEFAULT_TIMEOUT,
                      poll_interval: float = DEFAULT_POLL_INTERVAL,
                      allow_rescan: bool = True,
                      allow_rescan_when_empty: bool = True) -> bool:
    """等待 ``serial`` 在 adb 设备列表中处于 ``device`` 状态。

    :param serial: 目标串口（``emulator-5560`` / ``127.0.0.1:5555``）
    :param logger: 可选 logger，缺省用模块 logger
    :param timeout: 最长等待秒数（超时返回 False）
    :param poll_interval: 轮询间隔秒数
    :param allow_rescan: 本机模拟器串口长时间未出现时，是否允许重启 adb server
        强制重扫端口。**只读场景可传 False**，避免影响其他正在运行的配置。
    :param allow_rescan_when_empty: 仅当 ``allow_rescan=False`` 时有意义：
        设备列表**完全为空**（adb 冷启动/尚未扫到任何模拟器的特征）时仍然允许重启一次。
        空列表意味着当前没有任何实例连着 adb，重扫不会打断别人；而列表非空却缺少
        目标串口时多半是配置/端口问题，重扫也没用，此时应保持禁止。
    :return: True=设备已就绪；False=超时未就绪（调用方应给出明确报错）
    """
    serial = normalize_serial(serial)
    log = logger or logging.getLogger(__name__)
    if not serial:
        log.error("ADB 就绪等待失败：未填写串口（请在[助手设置]中填写模拟器 adb 串口）")
        return False
    format_ok, format_hint = validate_serial_format(serial)
    if not format_ok:
        log.error("ADB 就绪等待失败：%s", format_hint)
        return False

    from backend.runtime.adb_env import ensure_bundled_adb
    ensure_bundled_adb()
    from adbutils import adb

    start = time.monotonic()
    deadline = start + max(float(timeout), 0.0)
    interval = max(float(poll_interval), 0.1)
    attempt = 0
    rescan_done = False
    states: dict = {}
    connected_candidates: set[str] = set()

    while True:
        attempt += 1
        try:
            states = adb_device_states()
        except FileNotFoundError as e:
            # adb 可执行文件不存在：重试也不可能成功，直接失败（由调用方提示）
            log.error(f"未找到 adb 可执行文件，无法等待设备就绪: {e}")
            return False
        except Exception as e:
            # adb server 冷启动/查询失败：记录后继续等待，由超时统一兜底
            log.debug(f"ADB 设备列表查询失败（第 {attempt} 次）: {e}")
            states = {}

        for candidate in serial_candidates(serial):
            if states.get(candidate) == "device":
                if attempt > 1 or candidate != serial:
                    log.info(f"ADB 设备已就绪: {candidate}（等待 {time.monotonic() - start:.1f}s）")
                return True

        # 目标是 emulator-N 但列表里没有 → 尝试 connect 127.0.0.1:N / N+1；
        # 成功后下一轮 adb.list() 会以 127.0.0.1:N 的 serial 出现。
        _try_connect_candidates(adb, serial, log, connected_candidates)

        elapsed = time.monotonic() - start

        # ip:port 串口：主动 connect 兜底（模拟器重启/端口转发丢失时同样有效）
        if _IP_PORT_RE.match(serial):
            _try_connect(adb, serial, log)

        # 本机模拟器串口：等待一段时间仍未出现 → 重启一次 server 强制重扫端口
        rescan_allowed = allow_rescan or (allow_rescan_when_empty and not states)
        if (rescan_allowed and not rescan_done and elapsed >= RESCAN_AFTER
                and _LOCAL_EMULATOR_RE.match(serial)):
            rescan_done = True
            _try_rescan_adb_server(adb, serial, log, states=states)
            continue  # 下一轮 adb.list() 会自动重新启动 adb server

        if time.monotonic() >= deadline:
            break
        time.sleep(interval)

    elapsed = time.monotonic() - start
    detail = "、".join(f"{s}({st})" for s, st in states.items()) or "无"
    problem = describe_serial_problem(serial, states)
    log.error(
        "ADB 设备 %s 在 %.1fs 内未就绪（当前 adb 设备：%s）。%s",
        serial, elapsed, detail, problem or "请确认模拟器已启动且串口正确。")
    return False
