# -*- coding: utf-8 -*-
"""共享的隐藏子进程与进程身份辅助（仅依赖标准库）。

windowed launcher（PyInstaller console=False）与后端/OCR/GPU worker 都通过
这里启动控制台程序，Windows 下默认合并 ``CREATE_NO_WINDOW``，避免每个调用点
自行拼 flags 时遗漏导致黑框闪现。打包时本模块同时进入 launcher 与 app runtime。
"""
from __future__ import annotations

import os
import subprocess
import sys

IS_WINDOWS = os.name == "nt" or sys.platform == "win32"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if IS_WINDOWS else 0
DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


def hidden_creationflags(extra: int = 0, *, hide: bool = True) -> int:
    """返回合并后的 creationflags；Windows 默认追加 CREATE_NO_WINDOW。"""
    flags = int(extra or 0)
    if hide and IS_WINDOWS:
        flags |= int(CREATE_NO_WINDOW or 0)
    return flags


def run_hidden(args, *, creationflags: int = 0, hide: bool = True, **kwargs):
    """subprocess.run 的隐藏窗口包装；保留所有原生 run 关键字参数。"""
    return subprocess.run(
        args, creationflags=hidden_creationflags(creationflags, hide=hide), **kwargs)


def popen_hidden(args, *, creationflags: int = 0, hide: bool = True, **kwargs):
    """subprocess.Popen 的隐藏窗口包装；detach/group 等 flags 用参数传入。"""
    return subprocess.Popen(
        args, creationflags=hidden_creationflags(creationflags, hide=hide), **kwargs)


def process_command_line(pid: int, *, timeout: float = 8.0) -> str:
    """查询 Windows 进程完整命令行；失败/非 Windows 返回空串（调用方 fail-safe）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return ""
    if not IS_WINDOWS or pid <= 0:
        return ""
    script = (
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
        f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' "
        "| Select-Object -ExpandProperty CommandLine)"
    )
    try:
        done = run_hidden(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="ignore",
            timeout=timeout,
        )
        if getattr(done, "returncode", 1) != 0:
            return ""
        return str(getattr(done, "stdout", "") or "").strip()
    except Exception:
        return ""


__all__ = [
    "IS_WINDOWS", "CREATE_NO_WINDOW", "DETACHED_PROCESS",
    "CREATE_NEW_PROCESS_GROUP", "hidden_creationflags", "run_hidden",
    "popen_hidden", "process_command_line",
]
