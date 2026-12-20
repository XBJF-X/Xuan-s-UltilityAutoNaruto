# -*- coding: utf-8 -*-
"""跨 Android 版本的应用启动 helper（V18 统一入口）。

背景（2026-12-21 用户反馈）：Android 14 的部分模拟器镜像已移除 ``monkey``
（日志：``/system/bin/sh: monkey: inaccessible or not found``），旧实现三处直接
调用 ``monkey`` 启动游戏：

* ``backend/api/device.py::_launch_game``；
* ``MiniTouch.app_start`` → adbutils ``AdbDevice.app_start``；
* ``backend/core/legacy/Control/ADB.py::app_start``。

本模块收敛为唯一实现，不依赖 ``monkey`` 作为主路径：

1. ``cmd package resolve-activity --brief ...`` 解析 launcher 组件；
2. ``am start -n <component>`` 显式启动；
3. 隐式 ``am start -a MAIN -c LAUNCHER -p <package>`` 兜底；
4. ``monkey`` 仅作旧设备最后兜底（Android 14 缺失时会明确记录失败原因）。

所有调用统一使用项目自带 adb（``backend.runtime.adb_env``）并检查退出码/输出，
避免 adbutils ``shell()`` 不检查退出码造成的“启动静默失败”。
"""
from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Optional

from backend.runtime.adb_env import build_adb_command

_ACTION_MAIN = "android.intent.action.MAIN"
_CATEGORY_LAUNCHER = "android.intent.category.LAUNCHER"

#: am start 输出中表示失败的关键字（小写匹配）。
#: 注意：Android 对“应用已在前台”会打印 ``Activity not started ... brought to
#: the front``，它实际是成功的，不能把 ``not started`` 当失败。
_AM_FAIL_MARKERS = (
    "error:", "error type", "unable to resolve intent", "securityexception",
    "exception", "does not exist", "permission denial", "not found",
    "inaccessible",
)
_MONKEY_FAIL_MARKERS = (
    "error:", "inaccessible", "not found", "exception", "permission denial",
    "no activities found", "monkey aborted",
)

#: Windows 下 adb 子进程不要弹控制台窗口（见 AGENTS §4 / 0.18.5 修复）。
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass(frozen=True)
class CommandResult:
    """一次 adb 命令的结果（可注入测试桩）。"""

    returncode: int
    stdout: str = ""
    stderr: str = ""
    error: str = ""


Runner = Callable[[list[str], float], CommandResult]


def run_adb_command(cmd: list[str], timeout: float) -> CommandResult:
    """执行一条 adb 命令；超时/启动异常转换为 ``CommandResult(error=...)``。"""
    if not cmd:
        return CommandResult(-1, error="adb 命令为空（无法定位 adb）")
    try:
        done = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="ignore", creationflags=_CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return CommandResult(-1, error="adb 无响应（超时）")
    except Exception as e:  # adb 缺失/权限问题等
        return CommandResult(-1, error=f"adb 调用失败: {e}")
    return CommandResult(int(done.returncode or 0),
                         str(done.stdout or ""), str(done.stderr or ""))


def _adb_command(serial: str, *args: str) -> list[str]:
    """构造 ``adb -s <serial> <args...>``；保持 argv 为扁平字符串列表。"""
    cmd = build_adb_command(*args)
    if not cmd:
        return []
    serial = str(serial or "").strip().replace("：", ":")
    if serial:
        return [cmd[0], "-s", serial, *cmd[1:]]
    return cmd


def package_installed(serial: str, package: str, *,
                      timeout: float = 12.0,
                      runner: Optional[Runner] = None) -> bool:
    """设备上是否安装了指定包（沿用 ``pm list packages``）。"""
    serial_text = str(serial or "").strip().replace("：", ":")
    pkg = str(package or "").strip()
    if not serial_text or not pkg:
        return False
    cmd = _adb_command(serial_text, "shell", "pm", "list", "packages", pkg)
    if not cmd:
        return False
    res = (runner or run_adb_command)(cmd, float(timeout))
    return bool(res.returncode == 0 and pkg in (res.stdout or ""))


def parse_launcher_component(output: str, package: str = "") -> str:
    """从 ``cmd package resolve-activity --brief`` 输出解析 ``pkg/Activity``。

    兼容输出形式：
    * ``com.tencent.KiHan/.MainActivity``
    * ``com.tencent.KiHan/com.tencent.KiHan.MainActivity``
    * 多行 ``priority=0 ... com.tencent.KiHan/.MainActivity``（取最后一个组件行）
    """
    want_pkg = str(package or "").strip()
    found = ""
    for raw_line in str(output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # 常见形式是单行组件；也兼容 priority=/match= 前缀在同一行。
        tokens = line.split()
        for token in tokens:
            if "/" not in token:
                continue
            left, _, right = token.partition("/")
            if not left or not right:
                continue
            if not all(ch.isalnum() or ch in "._$" for ch in left + right):
                continue
            if want_pkg and left != want_pkg:
                continue
            found = f"{left}/{right}"
    return found


def resolve_activity_commands(serial: str, package: str) -> list[list[str]]:
    """解析 launcher 组件的命令（优先标准 Intent 语法，再兼容位置参数）。"""
    pkg = str(package or "").strip()
    base = ("shell", "cmd", "package", "resolve-activity", "--brief")
    first = _adb_command(
        serial, *base, "-a", _ACTION_MAIN, "-c", _CATEGORY_LAUNCHER, "-p", pkg)
    second = _adb_command(
        serial, *base, "-a", _ACTION_MAIN, "-c", _CATEGORY_LAUNCHER, pkg)
    return [cmd for cmd in (first, second) if cmd]


def am_start_component_command(serial: str, component: str) -> list[str]:
    return _adb_command(serial, "shell", "am", "start", "-n", str(component))


def am_start_implicit_command(serial: str, package: str) -> list[str]:
    return _adb_command(
        serial, "shell", "am", "start",
        "-a", _ACTION_MAIN, "-c", _CATEGORY_LAUNCHER, "-p", str(package))


def monkey_command(serial: str, package: str) -> list[str]:
    return _adb_command(
        serial, "shell", "monkey", "-p", str(package), "-c", _CATEGORY_LAUNCHER, "1")


def _combined_output(res: CommandResult) -> str:
    return f"{res.stdout or ''}\n{res.stderr or ''}".strip()


def _result_summary(res: CommandResult, *, marker: str = "") -> str:
    text = _combined_output(res)
    if marker:
        text = f"{marker}: {text}" if text else marker
    if text:
        text = " ".join(text.split())
        return text[:400] + ("…" if len(text) > 400 else "")
    if res.error:
        return res.error
    return f"退出码 {res.returncode}"


def _am_start_ok(res: CommandResult) -> bool:
    if res.returncode != 0:
        return False
    low = _combined_output(res).lower()
    return not any(marker in low for marker in _AM_FAIL_MARKERS)


def _monkey_ok(res: CommandResult) -> bool:
    if res.returncode != 0:
        return False
    low = _combined_output(res).lower()
    return not any(marker in low for marker in _MONKEY_FAIL_MARKERS)


def launch_app(serial: str, package: str, *, timeout: float = 25.0,
               runner: Optional[Runner] = None) -> tuple[bool, str]:
    """启动应用：``resolve-activity → am start -n → 隐式 am start → monkey``。

    返回 ``(ok, message)``；``message`` 在失败时汇总各步原因，成功时包含实际
    使用的方式，便于日志/接口反馈区分“Android 14 无 monkey”等情况。
    整个过程受 ``timeout`` 总预算约束，单条命令另设上限，避免串行命令拖太久。
    """
    serial_text = str(serial or "").strip().replace("：", ":")
    pkg = str(package or "").strip()
    if not serial_text:
        return False, "启动应用失败：未解析到可用的模拟器串口"
    if not pkg:
        return False, "启动应用失败：包名为空"

    run = runner or run_adb_command
    deadline = time.monotonic() + max(1.0, float(timeout))
    attempts: list[str] = []

    def _call(cmd: list[str], cap: float) -> Optional[CommandResult]:
        if not cmd:
            attempts.append("未构造出 adb 命令（adb 不可用）")
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0.2:
            attempts.append("总等待预算已用尽")
            return None
        try:
            return run(cmd, max(0.2, min(float(cap), remaining)))
        except Exception as e:  # 注入的 runner/底层执行异常 → 记录后尝试下一步
            attempts.append(f"执行异常: {type(e).__name__}: {e}")
            return None

    # 1) 解析 launcher Activity（标准 -p 语法；解析失败再试位置参数兼容写法）
    component = ""
    for cmd in resolve_activity_commands(serial_text, pkg):
        res = _call(cmd, 6.0)
        if res is None:
            continue
        component = parse_launcher_component(_combined_output(res), pkg)
        if component:
            break
        attempts.append(
            f"解析 launcher 组件失败: {_result_summary(res, marker='未解析到组件')}")

    # 2) 显式组件 am start（Android 12/14 通用；不依赖 monkey）
    if component:
        res = _call(am_start_component_command(serial_text, component), 12.0)
        if res is not None and _am_start_ok(res):
            return True, f"已启动 {pkg}（am start -n {component}）"
        if res is not None:
            attempts.append(f"am start -n 失败: {_result_summary(res)}")

    # 3) 隐式 am start 兜底
    res = _call(am_start_implicit_command(serial_text, pkg), 12.0)
    if res is not None and _am_start_ok(res):
        return True, f"已启动 {pkg}（am start 隐式 Intent）"
    if res is not None:
        attempts.append(f"am start 隐式启动失败: {_result_summary(res)}")

    # 4) 旧设备兜底：monkey（Android 14 缺失时快速失败，不掩盖前面真实错误）
    res = _call(monkey_command(serial_text, pkg), 12.0)
    if res is not None and _monkey_ok(res):
        return True, f"已启动 {pkg}（monkey 兜底）"
    if res is not None:
        attempts.append(f"monkey 兜底失败: {_result_summary(res)}")

    if not attempts:
        attempts.append("所有启动方式均未执行")
    return False, "启动应用失败：" + "；".join(attempts)


__all__ = [
    "CommandResult", "run_adb_command", "package_installed",
    "parse_launcher_component", "resolve_activity_commands",
    "am_start_component_command", "am_start_implicit_command", "monkey_command",
    "launch_app",
]
