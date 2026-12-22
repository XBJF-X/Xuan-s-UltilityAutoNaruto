# -*- coding: utf-8 -*-
"""设备端残留触点（粘滞多点触摸）检测与清理。

背景（v0.17.46）
----------------
evdev 的 MT slot 状态属于**内核/模拟器侧**状态：minitouch 进程被终止时不会自动
抬起触点。若进程恰好死在 ``multi_tap`` 批次「已按下、未抬起」的窗口内（批次里
有 ``w 80`` 的停留期），这些 slot 会**永久停留按下态**；此后任何一次触摸都会被
Android 的 ``MotionEvent`` 当成同一手势，把残留的 pointer 一起上报给游戏——
表现就是「点一下屏幕同时触发所有之前预设好的连点坐标」，且只能重启模拟器。

更糟的是 ``minitouch`` 的 ``u`` 命令只对「该进程自己记录过按下的 slot」生效，
所以事后换一个连接/实例再发 ``u`` 是**空操作**（已实测）。

本模块不依赖 minitouch，直接用 ``getevent`` 找出多点触摸设备、用 ``sendevent``
写裸 evdev 的 MT 抬起序列（``ABS_MT_SLOT`` + ``ABS_MT_TRACKING_ID=-1`` +
``SYN_REPORT``），作为「连点停止 / 控制实例释放 / 调度器启停」时的兜底清理与
自检手段。实测可在秒级清除残留，无需重启模拟器。

注意：清理会抬起设备上**所有** MT slot，因此若用户正用手指触摸模拟器窗口，
该次触摸也会被抬起（需要重新按下）。仅在允许的时间点调用（停止连点后、释放
控制实例后、调度器启动前）。

清理时机（v0.17.49）
--------------------
``clean_stale_contacts`` 要走 ``getevent -pl`` + ``sendevent``（实测 4~6 秒），
放在**连点热路径**（`MiniTouch._reconnect` 每次重连）上会把连点拖成「点一次卡
几秒」。因此热路径只 ``mark_pending_cleanup`` 挂标记，真正的清理交给**任务边界**
（连点启动前 / 控制实例释放 / 调度器启停自检）的 ``flush_pending_cleanup``，
并对同一串口做最小间隔节流；无挂起时零开销（不访问设备）。
"""
from __future__ import annotations

import logging
import re
import threading
import time

# evdev 事件编码（linux/input-event-codes.h）
EV_SYN = 0
EV_ABS = 3
SYN_REPORT = 0
ABS_MT_SLOT = 47
ABS_MT_TRACKING_ID = 57

# 设备未声明 ABS_MT_SLOT 上限时的兜底 slot 数（Android 常见 10 指；雷电实测 16）
DEFAULT_MAX_SLOT = 15

# 挂起的残留清理（v0.17.49）：键为串口，值为「已挂起」标记。
# 重连时旧连接已断、抬起失败 → 设备端可能残留按下中的触点，但裸 evdev 清理
# 耗时数秒，不能放在连点热路径上，只登记在这里由任务边界统一执行。
_pending_lock = threading.Lock()
_pending_serials: set[str] = set()
# 同一串口两次挂起清理的最小间隔（秒）：避免频繁清理把任务拖慢
_PENDING_CLEAN_MIN_INTERVAL = 30.0
_last_pending_clean_at: dict[str, float] = {}

_ADD_DEVICE_LINE = re.compile(r"add device \d+:\s*", re.I)
_MT_SLOT_MAX = re.compile(r"ABS_MT_SLOT\s*:.*?max\s+(\d+)", re.I)
_MT_TRACKING = re.compile(r"ABS_MT_TRACKING_ID", re.I)
_POINTER_IDS = re.compile(r"pointerIds=0x([0-9a-fA-F]+)")
_RAW_POINTER_COUNT = re.compile(r"Last Raw Touch:\s*pointerCount=(\d+)")
_RAW_POINT = re.compile(r"\[(\d+)\]:\s*id=(\d+),\s*x=(-?\d+),\s*y=(-?\d+)")


def _adb_shell(serial: str, command: str) -> str:
    """执行设备端 shell 命令并返回 stdout（失败抛异常）。

    经 adbutils（与项目其余 adb 调用一致，自动解析 adb 可执行文件路径）。
    """
    from backend.runtime.adb_env import ensure_bundled_adb
    ensure_bundled_adb()
    from adbutils import adb

    return adb.device(serial).shell(command)


def parse_touch_devices(getevent_output: str) -> list[tuple[str, int]]:
    """从 ``getevent -pl`` 输出解析多点触摸设备。

    :return: ``[(设备路径, ABS_MT_SLOT 最大值), ...]``；只包含声明了
        ``ABS_MT_TRACKING_ID``（即多点触摸）的设备。
    """
    devices: list[tuple[str, int]] = []
    for block in _ADD_DEVICE_LINE.split(getevent_output or "")[1:]:
        head = block.strip().splitlines()[0].strip() if block.strip() else ""
        path = head.split()[0] if head else ""
        if not path.startswith("/dev/input/"):
            continue
        if not _MT_TRACKING.search(block):
            continue
        m = _MT_SLOT_MAX.search(block)
        devices.append((path, int(m.group(1)) if m else DEFAULT_MAX_SLOT))
    return devices


def build_clean_commands(device_path: str, max_slot: int) -> str:
    """生成清除残留触点的裸 evdev 序列（整串一次下发，避免多次进程往返）。"""
    cmds = []
    for idx in range(max(int(max_slot), 0) + 1):
        cmds.append(f"sendevent {device_path} {EV_ABS} {ABS_MT_SLOT} {idx}")
        cmds.append(f"sendevent {device_path} {EV_ABS} {ABS_MT_TRACKING_ID} -1")
        cmds.append(f"sendevent {device_path} {EV_SYN} {SYN_REPORT} 0")
    return "; ".join(cmds)


def parse_touch_state(dumpsys_input_output: str) -> dict:
    """从 ``dumpsys input`` 输出解析触摸状态。

    :return: ``{available, active, pointer_ids, raw_pointer_count, points}``

        - ``active``：``InputDispatcher`` 当前是否存在未结束的手势
          （``TouchStatesByDisplay`` 出现 = 有 pointer 仍处于按下态）；
        - ``pointer_ids``：被占用的 pointer id 掩码原样（调试用）；
        - ``raw_pointer_count`` / ``points``：MT 设备最后一帧的触点数与坐标。
    """
    state = {
        "available": False,
        "active": False,
        "pointer_ids": [],
        "raw_pointer_count": 0,
        "points": [],
    }
    lines = (dumpsys_input_output or "").splitlines()
    if not lines:
        return state
    state["available"] = True

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("TouchStates:"):
            state["active"] = "no displays touched" not in stripped
        elif stripped.startswith("TouchStatesByDisplay"):
            state["active"] = True
        else:
            for match in _POINTER_IDS.finditer(stripped):
                if int(match.group(1), 16):
                    state["pointer_ids"].append(match.group(1))

    for idx, line in enumerate(lines):
        match = _RAW_POINTER_COUNT.search(line.strip())
        if not match:
            continue
        state["raw_pointer_count"] = max(state["raw_pointer_count"], int(match.group(1)))
        for follow in lines[idx + 1: idx + 1 + state["raw_pointer_count"]]:
            point = _RAW_POINT.search(follow.strip())
            if point:
                state["points"].append((int(point.group(3)), int(point.group(4))))
    return state


def _normalize_serial(serial) -> str:
    """统一串口写法（去空白 + 全角冒号转半角），保证挂起/清理的键一致。"""
    return str(serial or "").strip().replace("：", ":")


def _is_device_missing_error(exc: Exception) -> bool:
    """设备暂时不在 adb 列表/离线：清理暂缓到下次边界，不视为清理命令异常。"""
    text = str(exc).lower()
    return any(marker in text for marker in (
        "not found", "device offline", "offline", "no devices", "not online",
        "device"))


def _resolve_active_serial(serial: str, config=None) -> str:
    """设备暂时以 ADB 候选别名在线时，委托权威 ``resolve_runtime`` 选别名。

    例：原串口 ``emulator-5560`` 不在线，但重连后仅 ``127.0.0.1:5561`` 在线；
    残留清理后续 ``getevent``/``sendevent`` 必须与在线别名一致，不能继续用旧串口。
    不做等待、不重启 adb server；全部离线时保持原串口（由调用方挂起清理）。
    """
    text = _normalize_serial(serial)
    if not text:
        return text
    try:
        from backend.core.serial_authority import get_serial_authority
        resolved = get_serial_authority().resolve_runtime(config, text)
        if getattr(resolved, "conflict", ""):
            return text
        return _normalize_serial(getattr(resolved, "serial", "")) or text
    except Exception:
        return text


def _pending_key(serial, *, config=None, identity_key: str = "") -> str:
    """稳定挂起键：优先显式身份/config_id，否则串口等价别名规范键。"""
    if identity_key:
        return str(identity_key)
    cfg = config
    config_id = ""
    if cfg is not None:
        try:
            config_id = str(getattr(getattr(cfg, "config_path", None), "stem", "")
                            or getattr(cfg, "config_id", "") or "")
        except Exception:
            config_id = ""
    if config_id:
        return f"config:{config_id}"
    text = _normalize_serial(serial)
    if not text:
        return ""
    try:
        from backend.core.legacy.Control.adb_bootstrap import serial_aliases
        aliases = sorted(serial_aliases(text))
        return aliases[0] if aliases else text
    except Exception:
        return text


def detect_touch_state(serial: str, logger=None, *, config=None) -> dict:
    """读取设备当前触摸状态（用于残留自检；读不到时 ``available=False``）。"""
    log = logger or logging.getLogger(__name__)
    if not serial:
        return {"available": False, "active": False, "pointer_ids": [],
                "raw_pointer_count": 0, "points": []}
    active_serial = _normalize_serial(serial)
    try:
        return parse_touch_state(_adb_shell(active_serial, "dumpsys input"))
    except Exception as e:
        if _is_device_missing_error(e):
            candidate = _resolve_active_serial(active_serial, config=config)
            if candidate and candidate != active_serial:
                try:
                    log.debug("触摸状态自检改用在线别名: %s → %s", active_serial, candidate)
                    return parse_touch_state(_adb_shell(candidate, "dumpsys input"))
                except Exception as retry_error:
                    e = retry_error
        log.debug(f"读取触摸状态失败（忽略，继续后续流程）: {e}")
        return {"available": False, "active": False, "pointer_ids": [],
                "raw_pointer_count": 0, "points": []}


def mark_pending_cleanup(serial: str, logger=None, reason: str = "", *,
                         config=None, identity_key: str = "") -> bool:
    """挂起一次残留触点清理（**不在热路径执行**，交给任务边界）。

    用于 `MiniTouch._reconnect`：旧连接已断、抬起命令发不出去时，设备端可能残留
    按下中的触点，但裸 evdev 清理要跑 `getevent -pl` + `sendevent`（秒级），
    放在连点热路径上会把连点拖成「点一次卡几秒」。

    :return: True=本次是新挂起（调用方可据此只告警一次）
    """
    key = _pending_key(serial, config=config, identity_key=identity_key)
    if not key:
        return False
    with _pending_lock:
        if key in _pending_serials:
            return False
        _pending_serials.add(key)
    log = logger or logging.getLogger(__name__)
    log.debug(
        f"已挂起残留触点清理（{reason or '无原因标记'}），"
        f"将在连点启动/结束、调度器启停等任务边界执行")
    return True


def has_pending_cleanup(serial: str, *, config=None, identity_key: str = "") -> bool:
    """是否存在挂起的残留触点清理（供自检/测试查询）。"""
    key = _pending_key(serial, config=config, identity_key=identity_key)
    if not key:
        return False
    with _pending_lock:
        return key in _pending_serials


def flush_pending_cleanup(serial: str, logger=None, reason: str = "", *,
                          config=None) -> bool:
    """在**任务边界**执行挂起的残留清理；无挂起时零开销（不访问设备）。

    节流：同一串口 `_PENDING_CLEAN_MIN_INTERVAL` 秒内最多清理一次，超限时保留
    挂起标记等下一次边界（防止「抬起一直失败 → 每个边界都跑几秒 adb 命令」）。
    清理只消费一次标记：失败也不重挂，避免反复阻塞任务（日志会提示手动清理）。

    :return: True=本次执行了清理且成功
    """
    serial = _normalize_serial(serial)
    if not serial:
        return False
    log = logger or logging.getLogger(__name__)
    now = time.monotonic()
    key = _pending_key(serial, config=config)
    if not key:
        return False
    with _pending_lock:
        if key not in _pending_serials:
            return False
        last = _last_pending_clean_at.get(key, 0.0)
        if now - last < _PENDING_CLEAN_MIN_INTERVAL:
            log.debug(
                f"挂起的残留触点清理被节流跳过（距上次 "
                f"{now - last:.1f}s < {_PENDING_CLEAN_MIN_INTERVAL:.0f}s），"
                f"保留至下一次任务边界")
            return False
        _pending_serials.discard(key)
        _last_pending_clean_at[key] = now

    cleaned = clean_stale_contacts(
        serial, logger=log,
        reason=reason or "任务边界补清理挂起的残留触点",
        remark_pending=False, config=config)
    if not cleaned:
        log.warning(
            "挂起的残留触点清理未成功；若模拟器出现「一次点击触发多个坐标」的异常，"
            "可在「助手设置 → 串口列表」点「清理残留触点」，或重启模拟器")
    return cleaned


def clean_stale_contacts(serial: str, logger=None, reason: str = "",
                         *, remark_pending: bool = True, config=None) -> bool:
    """抬起设备端所有 MT slot，清除残留触点（幂等）。

    边界清理只做一次被动尝试：设备不在线时直接挂起等待下次边界，**不等待、
    不 connect 循环、不重启 adb server**（释放路径不再因 ADB 重扫被拉长）。
    设备仅以候选别名在线（如 ``emulator-5560 → 127.0.0.1:5561``）时，复用
    ``choose_online_serial`` 选在线别名后继续清理。

    :param serial: 原配置串口（挂起标记键仍用它）
    :param logger: 可选 logger
    :param reason: 调用原因（写入日志，便于反馈定位）
    :param remark_pending: 清理失败时是否重新挂起；``flush_pending_cleanup`` 传
        False，避免每个任务边界反复阻塞（挂起标记已由 flush 消费，失败不重挂）。
    :return: True=至少成功清理了一个多点触摸设备
    """
    log = logger or logging.getLogger(__name__)
    pending_serial = _normalize_serial(serial)
    if not pending_serial:
        log.warning(f"残留触点清理跳过（串口为空）{f'：{reason}' if reason else ''}")
        return False
    pending_key = _pending_key(pending_serial, config=config)

    active_serial = pending_serial
    try:
        output = _adb_shell(active_serial, "getevent -pl")
    except Exception as e:
        if _is_device_missing_error(e):
            candidate = _resolve_active_serial(active_serial, config=config)
            if candidate and candidate != active_serial:
                try:
                    log.debug("残留触点清理改用在线别名: %s → %s",
                              active_serial, candidate)
                    output = _adb_shell(candidate, "getevent -pl")
                    active_serial = candidate
                except Exception as retry_error:
                    log.info("残留触点清理暂缓：设备重新上线但读取输入设备仍失败（%s），"
                             "将在下次任务边界重试", retry_error)
                    if remark_pending:
                        mark_pending_cleanup(pending_serial, logger=log,
                                             reason="清理时设备暂不可用",
                                             config=config)
                    return False
            else:
                log.info("残留触点清理暂缓：adb 暂未发现设备 %s（含候选别名），"
                         "将在下次任务边界重试", pending_serial)
                if remark_pending:
                    mark_pending_cleanup(pending_serial, logger=log,
                                         reason="清理时 adb 未发现设备",
                                         config=config)
                return False
        else:
            log.warning(f"残留触点清理失败：读取输入设备列表出错（{e}）")
            return False

    devices = parse_touch_devices(output)
    if not devices:
        log.warning("残留触点清理失败：未在 getevent 输出中找到多点触摸设备")
        return False

    cleaned: list[str] = []
    for path, max_slot in devices:
        try:
            _adb_shell(active_serial, build_clean_commands(path, max_slot))
            cleaned.append(path)
        except Exception as e:
            log.warning(f"残留触点清理失败：{path} 写入抬起事件出错（{e}）")

    if not cleaned:
        return False
    # 清理成功即视为挂起诉求已满足（用户手动清理/启停自检同样覆盖）
    with _pending_lock:
        _pending_serials.discard(pending_key)
    log.info(
        f"已清理设备端残留触点（{reason or '无原因标记'}）: {', '.join(cleaned)}"
    )
    return True


def ensure_no_stale_contacts(serial: str, logger=None, reason: str = "",
                             *, config=None) -> bool:
    """自检 + 自愈：先读触摸状态，存在未结束手势（疑似残留）才清理并记日志。

    :return: True=检测到并已清理；False=无残留（或读取失败，未做清理）
    """
    log = logger or logging.getLogger(__name__)
    state = detect_touch_state(serial, logger=log, config=config)
    if not state.get("available"):
        return False
    if not state.get("active"):
        log.debug(f"残留触点自检通过（{reason or '无原因标记'}）：无未结束手势")
        return False

    count = state.get("raw_pointer_count") or 0
    points = ", ".join(f"({x},{y})" for x, y in state.get("points", [])[:10])
    log.warning(
        f"检测到设备端存在未结束的触摸手势（{reason or '无原因标记'}）："
        f"触点数={count}{f'，坐标=[{points}]' if points else ''}"
        f"{'，pointerIds=' + '/'.join(state['pointer_ids']) if state.get('pointer_ids') else ''}"
    )
    cleaned = clean_stale_contacts(serial, logger=log,
                                   reason=f"{reason}｜自检发现残留", config=config)
    if not cleaned:
        log.warning(
            "残留触点清理未成功，若模拟器出现「一次点击触发多个坐标」的异常，"
            "请重启模拟器后再反馈"
        )
    return cleaned
