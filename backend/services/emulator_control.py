# -*- coding: utf-8 -*-
"""模拟器启停的统一封装（MuMu / 雷电 / adb 兜底）。

**为什么单独一层**（M3 真机验证踩到的坑）：一键启动链最初是
``_with_device(cid, lambda d: d.start_emulator())`` —— 为了发一条 ``ldconsole launch``
就构造了整个 ``Device``（ControlManager 初始化 MiniTouch、ScreenManager 加载
``ldopengl64.dll`` / MuMu DLL 并尝试连接模拟器）。**模拟器没开时这一步会阻塞很久**，
于是表现为"一键启动卡在模拟器启动、最后超时"。

本层只做三件事：读「安装路径 / 实例索引」→ 拼一条命令行 → ``subprocess.run`` 带超时。
不构造 Device、不加载 DLL，所以既快又不会挂住；也便于离线单测（纯拼命令）。

命令形态（与 ``Screen/LD.py`` / ``Screen/MuMu.py`` 里既有实现一致）：

* 雷电：``ldconsole.exe launch|quit --index <n>``
* MuMu：``MuMuManager.exe control -v <n> launch|shutdown``（6.x 新语法；旧版
  ``launch|shutdown -v <n>`` 由 ``emulator_env.run_mumu_manager_action`` 自动回退）
"""

from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from backend.core.emulator_env import (
    KIND_LD, KIND_MUMU, build_mumu_control_commands, detect_emulator_kind,
    find_ld_console, find_mumu_manager, run_mumu_manager_action,
)
from backend.runtime.adb_env import build_adb_command
from backend.core.legacy.Control.adb_bootstrap import serial_aliases

logger = logging.getLogger("EmulatorControl")

#: 启动要等模拟器进程起来，给足时间；关闭一般很快
DEFAULT_START_TIMEOUT = 60
DEFAULT_STOP_TIMEOUT = 30
DEFAULT_ADB_TIMEOUT = 8

#: 统一动作名（内部）→ 各模拟器的 CLI 动作
_ACTION = {
    KIND_LD: {"start": "launch", "stop": "quit"},
    KIND_MUMU: {"start": "launch", "stop": "shutdown"},
}

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


@dataclass(frozen=True)
class EmulatorTarget:
    kind: str                    # mumu / ld / other
    exe: Path | None             # MuMuManager.exe 或 ldconsole.exe
    index: int                   # 实例索引
    serial: str                  # 配置里的串口（用于判断"是不是这个实例在跑"）
    install_path: str            # 安装路径（报错时展示）


class EmulatorController:
    """按配置操作一台模拟器（启/停/状态），不依赖 Device。"""

    def __init__(self, target: EmulatorTarget) -> None:
        self.target = target

    # ---------------------------------------------------------------- 构造
    @classmethod
    def from_config(cls, cfg, *, serial: str = "") -> EmulatorController:
        kind = detect_emulator_kind(cfg)
        install_path = ""
        exe: Path | None = None
        index = 0
        if kind == KIND_MUMU:
            install_path = str(cfg.get_config("MuMu安装路径", "") or "")
            exe = find_mumu_manager(install_path)
            index = _as_int(cfg.get_config("MuMu实例索引", 0))
        elif kind == KIND_LD:
            install_path = str(cfg.get_config("雷电安装路径", "") or "")
            exe = find_ld_console(install_path)
            index = _as_int(cfg.get_config("雷电实例索引", 0))
        effective = str(serial or cfg.get_config("串口", "") or "").strip().replace("：", ":")
        return cls(EmulatorTarget(kind, exe, index, effective, install_path))

    # ---------------------------------------------------------------- 查询
    @property
    def kind(self) -> str:
        return self.target.kind

    @property
    def supported(self) -> bool:
        return self.target.kind in _ACTION and self.target.exe is not None

    def describe(self) -> str:
        if self.target.kind not in _ACTION:
            return "当前配置的模拟器类型不是 MuMu/雷电（只能靠 adb 重启）"
        if self.target.exe is None:
            return (f"未找到模拟器控制台程序（{self.target.kind}安装路径="
                    f"{self.target.install_path or '未配置'}）")
        return (f"{self.target.kind} 实例 {self.target.index} "
                f"（{Path(self.target.exe).name}）")

    def build_commands(self, action: str) -> list[list[str]]:
        """返回执行候选命令（MuMu 新版优先、旧版兜底；雷电只有一条）。"""
        actions = _ACTION.get(self.target.kind)
        if actions is None or self.target.exe is None:
            return []
        cli = actions[action]
        if self.target.kind == KIND_MUMU:
            return build_mumu_control_commands(
                self.target.exe, cli, self.target.index)
        return [[str(self.target.exe), cli, "--index", str(self.target.index)]]

    def build_command(self, action: str) -> list[str]:
        """拼首选命令（纯函数，便于离线断言）。action: ``start`` / ``stop``。

        MuMu 首选新版 ``control -v <n> launch|shutdown``；旧版顶层动作由
        ``build_commands`` 第二项/runtime 回退覆盖。
        """
        commands = self.build_commands(action)
        return commands[0] if commands else []

    # ---------------------------------------------------------------- 执行
    def start(self, timeout: int = DEFAULT_START_TIMEOUT) -> tuple[bool, str]:
        return self._run("start", timeout)

    def stop(self, timeout: int = DEFAULT_STOP_TIMEOUT) -> tuple[bool, str]:
        return self._run("stop", timeout)

    def _run(self, action: str, timeout: int) -> tuple[bool, str]:
        if not self.supported:
            return False, self.describe()
        actions = _ACTION.get(self.target.kind) or {}
        cli = actions.get(action, action)
        if self.target.kind == KIND_MUMU:
            ok, detail = run_mumu_manager_action(
                self.target.exe, cli, self.target.index,
                timeout=timeout, creationflags=_CREATE_NO_WINDOW)
            if ok:
                return True, f"{self.describe()} → {cli}"
            return False, f"{Path(self.target.exe).name} {cli} 失败: {detail}"
        argv = self.build_command(action)
        try:
            done = subprocess.run(argv, capture_output=True, timeout=timeout,
                                  creationflags=_CREATE_NO_WINDOW,
                                  encoding="utf-8", errors="ignore")
        except subprocess.TimeoutExpired:
            return False, f"{Path(argv[0]).name} {argv[1]} 超时（{timeout}s）"
        except Exception as e:      # 启动器缺失/权限不足等
            return False, f"{Path(argv[0]).name} {argv[1]} 执行失败: {e}"
        if done.returncode != 0:
            tail = (done.stderr or done.stdout or "").strip().splitlines()
            detail = tail[-1] if tail else f"退出码 {done.returncode}"
            return False, f"{Path(argv[0]).name} {argv[1]} 失败: {detail}"
        return True, f"{self.describe()} → {argv[1]}"

    # ---------------------------------------------------------------- 状态
    def is_running(self, timeout: int = DEFAULT_ADB_TIMEOUT) -> bool:
        """当前实例是否已在 adb 里（同设备别名等价；没配串口时看有没有任何设备）。

        仅作底层诊断；就绪判定统一由 SerialAuthority 快照提供。
        """
        serials = self.adb_serials(timeout)
        if self.target.serial:
            wanted = serial_aliases(self.target.serial)
            return any(wanted & serial_aliases(item) for item in serials)
        return bool(serials)

    @staticmethod
    def adb_serials(timeout: int = DEFAULT_ADB_TIMEOUT) -> list[str]:
        """``adb devices`` 里处于 device 状态的串口（不依赖 adbutils）。"""
        try:
            done = subprocess.run(build_adb_command("devices"), capture_output=True,
                                  timeout=timeout, creationflags=_CREATE_NO_WINDOW,
                                  encoding="utf-8", errors="ignore")
        except Exception as e:
            logger.warning("adb devices 执行失败: %s", e)
            return []
        serials: list[str] = []
        for line in (done.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                serials.append(parts[0])
        return serials


def _as_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


__all__ = ["EmulatorController", "EmulatorTarget"]
