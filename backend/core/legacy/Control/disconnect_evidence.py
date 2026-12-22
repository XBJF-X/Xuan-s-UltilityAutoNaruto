# -*- coding: utf-8 -*-
"""MiniTouch 断开瞬间的现场证据采集。

2026-12-14/15 的频繁重建只留下“10054 / adb 设备列表为空”，无法区分是游戏加载
杀 minitouch、模拟器 ADB transport 丢失，还是外部重置了 adb server。这里在
**每个断开 episode 的第一次 WARNING** 采集一次快照，供后续定位：

- ``adb devices`` 的 ``{serial: state}``；
- 本机 adb server 进程 PID（psutil 扫描 ``adb ... fork-server/server``）；
- 目标设备上 ``pidof minitouch``；
- 当前操作（click/swipe/batch）与异常文本。

采集全部短超时、容错；任何子项失败只记到 ``errors``，绝不抛异常打断重连。
测试通过注入 fake 函数验证，不触碰真实 adb/设备。
"""
from __future__ import annotations

import logging
from typing import Any, Callable


def _default_states() -> dict:
    from backend.core.legacy.Control.adb_bootstrap import adb_device_states

    return adb_device_states()


def _default_adb_server_pids() -> list[int]:
    """返回本机 adb server 进程 PID（拿不到返回空列表）。"""
    try:
        import psutil
    except Exception:
        return []
    pids: list[int] = []
    try:
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            info = proc.info or {}
            name = str(info.get("name") or "").lower()
            if name not in ("adb", "adb.exe"):
                continue
            cmd = " ".join(str(x) for x in (info.get("cmdline") or [])).lower()
            if "fork-server" in cmd or ("server" in cmd and "-l" in cmd):
                pids.append(int(info.get("pid") or 0))
    except Exception:
        return []
    return sorted(p for p in pids if p)


def _default_minitouch_pids(serial: str) -> list[int]:
    """通过 adb shell 查设备端 minitouch PID；设备离线/超时返回空列表。"""
    if not serial:
        return []
    try:
        from backend.runtime.adb_env import build_adb_command, ensure_bundled_adb

        ensure_bundled_adb()
        import xuan_process as xp
        cmd = build_adb_command("-s", serial, "shell", "pidof", "minitouch")
        if not cmd:
            return []
        proc = xp.run_hidden(
            cmd,
            capture_output=True, text=True, timeout=2.0,
            encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            return []
        return [int(x) for x in str(proc.stdout or "").split() if x.strip().isdigit()]
    except Exception:
        return []


def capture_disconnect_evidence(
        serial: str, action: str, error: Any, logger=None, *,
        states_fn: Callable[[], dict] | None = None,
        adb_pids_fn: Callable[[], list[int]] | None = None,
        minitouch_pids_fn: Callable[[str], list[int]] | None = None,
) -> dict:
    """采集一次断开快照并打日志；永不抛出异常。"""
    log = logger or logging.getLogger("MiniTouch")
    errors: list[str] = []

    def _safe(label: str, fn: Callable[[], Any], default: Any) -> Any:
        try:
            return fn()
        except Exception as e:
            errors.append(f"{label}: {type(e).__name__}: {e}")
            return default

    states = _safe("adb_devices", states_fn or _default_states, {})
    if not isinstance(states, dict):
        states = {}
    adb_pids = _safe("adb_server_pids", adb_pids_fn or _default_adb_server_pids, [])
    mt_pids = _safe(
        "minitouch_pids",
        (lambda: (minitouch_pids_fn or _default_minitouch_pids)(str(serial or ""))),
        [])
    evidence = {
        "serial": str(serial or ""),
        "action": str(action or ""),
        "error": str(error or ""),
        "adb_devices": {str(k): str(v) for k, v in states.items()},
        "adb_server_pids": list(adb_pids or []),
        "minitouch_pids": list(mt_pids or []),
        "errors": errors,
    }
    try:
        log.info(
            "MiniTouch 断开快照 | serial=%s action=%s error=%s | "
            "adb_devices=%s adb_server_pids=%s minitouch_pids=%s errors=%s",
            evidence["serial"], evidence["action"], evidence["error"][:220],
            evidence["adb_devices"], evidence["adb_server_pids"],
            evidence["minitouch_pids"], evidence["errors"])
    except Exception:
        pass
    return evidence


__all__ = ["capture_disconnect_evidence"]
