# -*- coding: utf-8 -*-
"""adb 端口占用检测（Todo：「检测雷电和 MuMu 同时运行 / 同一端口被两个应用占据」）。

## 为什么需要

MuMu 与雷电的 adb 端口（默认都从 16384 起）会撞车：一旦 MuMu 的端口被雷电
（或另一个 MuMu 实例）占住，MuMu 自己会自增端口，而用户配置里还是旧端口 ——
表现为"串口连不上 / 连上了却控制不动 / 点启动一直等设备"。

本模块做两件事（都不改配置，只给**明确提示**）：

1. 查 ``127.0.0.1:<port>`` 当前是**哪个进程**在 LISTEN；
2. 与配置里的「模拟器类型」（或按截图模式推断）比对：家族不一致 → 冲突，
   提示用户"关掉占用的那个实例再启动"（照 Todo 的口径）。

## 与 T5 的关系

T5（`adb_bootstrap.resolve_serial`）处理"端口被占 → MuMu 自动 +1"的**可用性**；
T4 处理"端口被另一个**不同家族**的模拟器占着"的**可诊断性**。两者互补。
"""
from __future__ import annotations

import logging

logger = logging.getLogger("PortInspector")

#: 已知模拟器进程名 → 家族（与 `services/system_monitor.py` 的内存统计口径一致）
EMULATOR_PROCESS_FAMILY = {
    "mumuplayer.exe": "mumu",
    "mumuplayerglobal.exe": "mumu",
    "mumuvmmheadless.exe": "mumu",
    "mumunxmain.exe": "mumu",
    "mumusvc.exe": "mumu",
    "dnplayer.exe": "ld",
    "ldvboxheadless.exe": "ld",
    "ld9boxheadless.exe": "ld",
    "ldconsole.exe": "ld",
    "dnmultiplayer.exe": "ld",
}

FAMILY_LABEL = {"mumu": "MuMu", "ld": "雷电", "": "未知进程"}


def family_of_process(process_name: str) -> str:
    """进程名 → ``mumu`` / ``ld`` / ``""``（不认识就是空）。"""
    return EMULATOR_PROCESS_FAMILY.get(str(process_name or "").strip().lower(), "")


def parse_loopback_port(serial: str) -> int:
    """``127.0.0.1:16384`` / ``localhost:16385`` → 端口号；不是本机回环返回 0。"""
    text = str(serial or "").strip().replace("：", ":")
    host, sep, port_text = text.rpartition(":")
    if not sep or not port_text.isdigit():
        return 0
    if host not in ("127.0.0.1", "localhost", "::1"):
        return 0
    return int(port_text)


def find_listener(port: int, connections=None) -> dict:
    """查该端口的 LISTEN 进程：返回 ``{pid, process, family}``；查不到返回空 dict。

    ``connections`` 可注入（测试用）；缺省走 psutil。任何异常都只记 debug。
    """
    if not port:
        return {}
    try:
        if connections is None:
            import psutil
            connections = psutil.net_connections(kind="tcp")
    except Exception as e:                       # psutil 缺失/权限不足 → 降级为空
        logger.debug("读取端口占用失败（忽略）: %s", e)
        return {}
    for conn in connections or []:
        try:
            laddr = getattr(conn, "laddr", None)
            if laddr is None or int(getattr(laddr, "port", 0) or 0) != int(port):
                continue
            if str(getattr(conn, "status", "")).upper() != "LISTEN":
                continue
            pid = int(getattr(conn, "pid", 0) or 0)
            # 测试注入的连接对象可以直接带 process_name（真实 psutil 连接没有该属性）
            name = str(getattr(conn, "process_name", "") or "")
            if not name and pid:
                try:
                    import psutil
                    name = str(psutil.Process(pid).name() or "")
                except Exception as e:
                    logger.debug("读取进程 %s 名称失败: %s", pid, e)
            return {"pid": pid, "process": name, "family": family_of_process(name)}
        except Exception as e:
            logger.debug("解析端口占用记录失败（忽略）: %s", e)
    return {}


def inspect_serial(serial: str, expected_kind: str = "", connections=None) -> dict:
    """检查该串口的端口是否被"别的模拟器"占着。

    :param serial: 配置里的串口
    :param expected_kind: 期望的模拟器家族（``mumu`` / ``ld``；空表示未知，不做比对）
    :param connections: 可注入的 psutil 连接列表（测试用）
    :return: dict（port/process/family/expected/conflict/message）
    """
    port = parse_loopback_port(serial)
    result = {"port": port, "process": "", "family": "",
              "expected": expected_kind, "conflict": False, "message": ""}
    if not port:
        return result
    listener = find_listener(port, connections)
    if not listener:
        return result
    result.update(process=listener.get("process", ""),
                  family=listener.get("family", ""))
    family = result["family"]
    if family and expected_kind and family != expected_kind:
        result["conflict"] = True
        result["message"] = (
            f"串口 {serial} 的端口 {port} 当前被 {FAMILY_LABEL.get(family, family)}"
            f"（{result['process'] or '未知进程'}）占用，与所选的 "
            f"{FAMILY_LABEL.get(expected_kind, expected_kind)} 不符："
            f"请先关闭被占用的那个模拟器实例，再重启目标模拟器")
    return result


def check_port_conflict(config, serial: str = "") -> str:
    """预检用一站式检查：返回提示文案（空串表示没问题）。

    期望家族取「模拟器类型」/「截图模式」推断（复用 `core/emulator_env` 的口径）。
    ``serial`` 由启动预检传入解析后的有效串口（含端口漂移/别名/手动兜底）；
    缺省才回退原始配置（兼容旧调用/测试）。
    """
    try:
        from backend.core.emulator_env import KIND_OTHER, detect_emulator_kind

        expected = detect_emulator_kind(config)
        if expected == KIND_OTHER:
            return ""
    except Exception as e:
        logger.debug("推断模拟器类型失败（跳过端口占用检查）: %s", e)
        return ""
    if not serial:
        try:
            serial = str(config.get_config("串口", "") or "").strip().replace("：", ":")
        except Exception as e:
            logger.debug("读取配置串口失败（跳过端口占用检查）: %s", e)
            return ""
    serial = str(serial).strip().replace("：", ":")
    result = inspect_serial(serial, expected)
    return result.get("message", "") if result.get("conflict") else ""


__all__ = [
    "EMULATOR_PROCESS_FAMILY", "FAMILY_LABEL", "family_of_process",
    "find_listener", "inspect_serial", "parse_loopback_port", "check_port_conflict",
]
