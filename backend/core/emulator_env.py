"""模拟器环境知识（MuMu / 雷电）：候选路径、关键文件检查、实例探测与解析 —— **唯一实现**

阶段 3 单点化（2026-10-04）：改前同一份知识散落在 6 处，且候选清单出现**顺序不同**的
副本（改一处必漏一处）：
- ``api/validate.py``（候选常量 + 存在性校验）
- ``api/device.py::check_environment``（内联候选 + `MuMuManager info -v` / `ldconsole list2` 解析）
- ``api/scheduler.py::_precheck_screenshot_path``（复用 validate 常量 + 内联雷电检查）
- ``services/scheduler_service.py::_pre_start_environment_check``（内联候选 + 解析 + 16:9 判定）
- ``core/legacy/Screen/MuMu.py``（自有 DLL 候选，顺序与新层不同）
- ``core/legacy/Screen/LD.py``（内联 ldconsole / ldopengl64 文件名）

本模块只依赖标准库，供 api / services / core 共同使用（不反向依赖它们）。
**用户可见文案不在这里**：各调用点的提示文案保持原样（它们本就为不同界面定制），
这里只统一"事实性知识"（候选路径、探测命令、解析规则、16:9 判定）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Sequence

import xuan_process as xp

logger = logging.getLogger("EmulatorEnv")

# ===== MuMu =====
# MuMuManager.exe 可能在安装根目录 / shell / nx_main 子目录（任一存在即可）
MUMU_MANAGER_CANDIDATES: tuple[str, ...] = (
    "MuMuManager.exe",
    "shell/MuMuManager.exe",
    "nx_main/MuMuManager.exe",
)
# external_renderer_ipc.dll 的候选相对路径（MuMu 各版本目录布局不同）
MUMU_DLL_CANDIDATES: tuple[str, ...] = (
    "shell/sdk/external_renderer_ipc.dll",
    "nx_device/12.0/shell/sdk/external_renderer_ipc.dll",
    "nx_device/15.0/shell/sdk/external_renderer_ipc.dll",
    "nx_main/sdk/external_renderer_ipc.dll",
)

# 判定"实例运行中"的 `MuMuManager info -v` 输出特征（中英文界面）
MUMU_RUNNING_MARKERS: tuple[str, ...] = ("state=Running", "状态=运行")

# ===== 雷电（LD） =====
LD_CONSOLE_NAME = "ldconsole.exe"
LD_DLL_NAME = "ldopengl64.dll"
LD_REQUIRED_FILES: tuple[str, ...] = (LD_CONSOLE_NAME, LD_DLL_NAME)

# 16:9 判定容差（像素级误差容忍）
_ASPECT_TOLERANCE = 10
_PROBE_TIMEOUT = 15


def is_16_9(width: int, height: int) -> bool:
    """分辨率是否满足 16:9（与各调用点原先的判定式逐字一致）"""
    return abs(max(width, height) * 9 - min(width, height) * 16) < _ASPECT_TOLERANCE


def find_first(base: str | os.PathLike, candidates: Sequence[str]) -> Optional[Path]:
    """返回 base 下第一个存在的候选项；都不存在返回 None。

    顺序即优先级（见模块 docstring：统一采用多数调用点的顺序）。
    """
    if not base:
        return None
    for rel in candidates:
        candidate = Path(base) / rel
        if candidate.exists():
            return candidate
    return None


def find_mumu_manager(base: str | os.PathLike) -> Optional[Path]:
    return find_first(base, MUMU_MANAGER_CANDIDATES)


def find_mumu_dll(base: str | os.PathLike) -> Optional[Path]:
    return find_first(base, MUMU_DLL_CANDIDATES)


def find_ld_console(base: str | os.PathLike) -> Optional[Path]:
    return find_first(base, (LD_CONSOLE_NAME,))


def missing_files(base: str | os.PathLike, required: Iterable[str]) -> list[str]:
    """返回 base 下缺失的相对路径清单（base 为空时返回全部 required）"""
    if not base:
        return list(required)
    return [rel for rel in required
            if not (Path(base) / rel).exists()]


def check_mumu_files(base: str | os.PathLike) -> tuple[bool, bool]:
    """MuMu 关键文件检查 → ``(dll_ok, manager_ok)``（任一候选存在即算满足）"""
    dll_ok = find_mumu_dll(base) is not None
    manager_ok = find_mumu_manager(base) is not None
    return dll_ok, manager_ok


def check_ld_files(base: str | os.PathLike) -> tuple[bool, bool]:
    """雷电关键文件检查 → ``(dll_ok, console_ok)``"""
    if not base:
        return False, False
    return ((Path(base) / LD_DLL_NAME).exists(),
            (Path(base) / LD_CONSOLE_NAME).exists())


# ===== 实例探测 =====

@dataclass
class MumuInstanceInfo:
    """`MuMuManager info -v <index>` 的解析结果"""

    running: bool = False
    resolution: Optional[tuple[int, int]] = None
    #: 新版 MuMu（如 Android 15 引擎）由 NAT 单独映射的真实 ADB 入口；
    #: 仅作为定位监听端口的提示，仍需进程实际 LISTEN 该端口才成为绑定。
    adb_host_ip: str = ""
    adb_port: int = 0
    #: 管理器输出是否声明了 adb_port 字段（含运行前 adb_port 缺失/为 0 的情况）。
    adb_endpoint_declared: bool = False

    @property
    def is_16_9(self) -> Optional[bool]:
        if self.resolution is None:
            return None
        return is_16_9(*self.resolution)


@dataclass
class LdInstanceInfo:
    """`ldconsole list2` 单行（第 5 列 sysboot 表示运行/后台保活）。

    ``list2`` 同时给出播放器/虚拟机进程 PID；仅用于在常规进程命令行扫描不到
    实例身份时，把管理器 PID 映射回**真实 TCP LISTEN 事实**（不凭管理器
    running 标记生成串口）。
    """

    index: int
    sysboot: str = ""
    resolution: Optional[tuple[int, int]] = None
    player_pid: int = 0
    vbox_pid: int = 0

    @property
    def process_ids(self) -> tuple[int, ...]:
        out: list[int] = []
        for value in (self.player_pid, self.vbox_pid):
            if value > 0 and value not in out:
                out.append(value)
        return tuple(out)

    @property
    def running(self) -> bool:
        return self.sysboot == "1"

    @property
    def is_16_9(self) -> Optional[bool]:
        if self.resolution is None:
            return None
        return is_16_9(*self.resolution)


def parse_mumu_info(output: str) -> MumuInstanceInfo:
    """解析 `MuMuManager info -v` 输出（兼容 JSON 与旧文本格式）。

    新版 MuMu（6.x）输出 JSON，运行状态字段是
    ``is_android_started`` / ``is_process_started``，而不是旧文本的
    ``state=Running``；旧解析只看文本标记会把运行中的实例误判为未运行。
    """
    info = MumuInstanceInfo()
    text = str(output or "")
    # 1) 新版 JSON 输出
    try:
        import json
        data = json.loads(text)
        if isinstance(data, dict):
            info.running = bool(data.get("is_android_started")
                                or data.get("is_process_started"))
            width = data.get("ScreenWidth") or data.get("screen_width")
            height = data.get("ScreenHeight") or data.get("screen_height")
            if width and height:
                info.resolution = (int(width), int(height))
            info.adb_endpoint_declared = "adb_port" in data
            info.adb_host_ip = str(data.get("adb_host_ip") or "").strip()
            try:
                info.adb_port = int(data.get("adb_port") or 0)
            except (TypeError, ValueError):
                info.adb_port = 0
            return info
    except Exception:
        pass
    # 2) 旧文本输出
    info.running = any(marker in text for marker in MUMU_RUNNING_MARKERS)
    width = re.search(r"ScreenWidth=(\d+)", text)
    height = re.search(r"ScreenHeight=(\d+)", text)
    if width and height:
        info.resolution = (int(width.group(1)), int(height.group(1)))
    return info


def parse_ld_list2(output: str) -> dict[int, LdInstanceInfo]:
    """解析 `ldconsole list2` 输出 → {实例索引: LdInstanceInfo}

    行格式（逗号分隔，至少 9 列）：``索引,名称,顶层窗口句柄,绑定窗口句柄,是否运行,
    ... ,宽度,高度``。列数不足或首列非数字的行直接跳过（原实现同）。
    """
    instances: dict[int, LdInstanceInfo] = {}
    for line in (output or "").strip().splitlines():
        parts = line.split(",")
        if len(parts) < 9:
            continue
        head = parts[0].strip()
        if not head.isdigit():
            continue
        try:
            resolution = (int(parts[7]), int(parts[8]))
        except (TypeError, ValueError):
            resolution = None

        def _pid(column: int) -> int:
            if len(parts) <= column:
                return 0
            try:
                value = int(parts[column].strip())
            except (TypeError, ValueError):
                return 0
            return value if value > 0 else 0

        instances[int(head)] = LdInstanceInfo(
            index=int(head), sysboot=parts[4].strip(), resolution=resolution,
            player_pid=_pid(5), vbox_pid=_pid(6))
    return instances


def _run(cmd: Sequence[str], timeout: int = _PROBE_TIMEOUT) -> str:
    """执行探测命令并返回 stdout（失败返回空串，由调用方按"未探测到"处理）"""
    try:
        done = xp.run_hidden(
            list(cmd), capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="ignore",
        )
        if int(getattr(done, "returncode", 0) or 0) != 0:
            return ""
        return done.stdout or ""
    except Exception as e:
        logger.debug("模拟器探测命令失败 %s: %s", cmd[:1], e)
        return ""


def probe_mumu_instance(manager: str | os.PathLike, index: int,
                        timeout: int = _PROBE_TIMEOUT) -> Optional[MumuInstanceInfo]:
    """探测 MuMu 实例（不可用/异常返回 None）"""
    if not manager:
        return None
    if not Path(manager).exists():
        return None
    output = _run([str(manager), "info", "-v", str(index)], timeout=timeout)
    if not output:
        return None
    return parse_mumu_info(output)


def probe_ld_instances(console: str | os.PathLike,
                       timeout: int = _PROBE_TIMEOUT) -> dict[int, LdInstanceInfo]:
    """探测雷电全部实例（不可用/异常返回空字典）"""
    if not console:
        return {}
    if not Path(console).exists():
        return {}
    return parse_ld_list2(_run([str(console), "list2"], timeout=timeout))


def probe_mumu_instances(manager: str | os.PathLike,
                         timeout: int = _PROBE_TIMEOUT,
                         ) -> dict[int, MumuInstanceInfo]:
    """一次 ``MuMuManager info -v all`` 解析全部实例。

    MuMu 6.x 的 ``info -v all`` 返回 ``{"索引": {is_android_started, ...}}``，包含每个
    实例的 running/resolution 字段；集中一次调用可避免“先 all 拿索引、再逐实例
    ``info -v N``”的 1+N 次子进程开销（launch-chain 每秒重解析时尤其重要）。
    旧版/异常输出无法解析时返回空字典，由调用方回退逐实例探测。
    """
    if not manager:
        return {}
    if not Path(manager).exists():
        return {}
    output = _run([str(manager), "info", "-v", "all"], timeout=timeout)
    return parse_mumu_instances_output(output)


def parse_mumu_instances_output(output: str) -> dict[int, MumuInstanceInfo]:
    """解析 ``info -v all``：新版 JSON 字典与旧版按索引文本段统一走 parse_mumu_info。"""
    text = str(output or "").strip().lstrip("\ufeff")
    if not text:
        return {}
    out: dict[int, MumuInstanceInfo] = {}
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        data = None
    if isinstance(data, dict):
        for key, value in data.items():
            if not str(key).strip().isdigit():
                continue
            if isinstance(value, dict):
                info = parse_mumu_info(json.dumps(value, ensure_ascii=False))
            else:
                info = parse_mumu_info(str(value or ""))
            out[int(str(key).strip())] = info
        if out:
            return out
    blocks: dict[int, list[str]] = {}
    current: int | None = None
    index_re = re.compile(
        r"^\s*(?:\[\s*(\d+)\s*\]|(?:instance|index|实例|索引)\s*[:=#]?\s*(\d+)"
        r"|(\d+)\s*[:：,])",
        re.IGNORECASE)
    for line in text.splitlines():
        match = index_re.match(line)
        if match:
            token = next((g for g in match.groups() if g is not None), None)
            if token is not None:
                current = int(token)
                blocks.setdefault(current, [])
        if current is not None:
            blocks[current].append(line)
    for idx, lines in blocks.items():
        block = "\n".join(lines)
        info = parse_mumu_info(block)
        if info.running or info.resolution is not None or "state" in block.lower():
            out[idx] = info
    return out


# ===== MuMuManager 启停命令（2026-12-17：适配 MuMuManager 6.x control 语法） =====
# 新版（6.8.8 实测）把 launch/shutdown 收进 `control` 子命令，且 -v 在子命令前：
#   MuMuManager.exe control -v <index> launch|shutdown
# 旧版是顶层动作：
#   MuMuManager.exe launch|shutdown -v <index>
# 旧写法在新版上会打印整页帮助并返回非 0（反馈现场返回码 -1，错误被截成帮助
# 最后一行 "main Control main application."）。这里统一按“新版优先、旧版回退”，
# 并把新版 JSON `{errcode, errmsg}` 解析成可读失败原因。
MUMU_CONTROL_ACTIONS = ("launch", "shutdown")


def build_mumu_control_commands(manager: str | os.PathLike,
                                action: str, index: int) -> list[list[str]]:
    """返回 MuMu 启动/关闭命令候选（新版 control 优先，旧版顶层动作兜底）。"""
    exe = str(manager)
    idx = str(index)
    return [
        [exe, "control", "-v", idx, action],
        [exe, action, "-v", idx],
    ]


def _parse_mumu_control_json(output: str) -> Optional[tuple[int, str]]:
    """解析新版 MuMuManager 动作输出 JSON（``errcode`` / ``errmsg``）。

    返回 ``(errcode, errmsg)``；非 JSON 或无 errcode 字段返回 None。
    """
    text = str(output or "").strip().lstrip("\ufeff")
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or "errcode" not in data:
        return None
    try:
        code = int(data.get("errcode") or 0)
    except (TypeError, ValueError):
        code = -1
    return code, str(data.get("errmsg") or "")


def _is_mumu_help_output(stdout: str, stderr: str) -> bool:
    """输出是否为 MuMuManager 的帮助/用法页（子命令不被识别）。"""
    joined = f"{stdout or ''}\n{stderr or ''}"
    return "OVERVIEW:" in joined or "USAGE:" in joined


def _mumu_control_error_detail(stdout: str, stderr: str,
                               returncode: int) -> str:
    """从非 JSON 输出提取一行错误；整页帮助/用法输出给出可读提示。"""
    if _is_mumu_help_output(stdout, stderr):
        return "MuMuManager 不支持当前命令（版本不兼容或命令写法变化）"
    text = str(stderr or "").strip() or str(stdout or "").strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines:
        return lines[-1]
    return f"退出码 {returncode}"


def run_mumu_manager_action(manager: str | os.PathLike, action: str, index: int,
                            *, timeout: int = 30) -> tuple[bool, str]:
    """执行 MuMu 实例启动/关闭，兼容新旧 MuMuManager 并返回可读错误。

    返回 ``(ok, detail)``：
    - 成功时 ``detail=""``；
    - 失败时 ``detail`` 为错误原因（不含 ``MuMuManager.exe <action> 失败:`` 前缀，
      由调用方按各自界面拼装日志/接口文案）。

    新旧回退规则：
    - 新版命令返回 JSON ``errcode`` → 结果确定（0 成功，非 0 直接失败，不回退）；
    - 新版命令返回非 0 且无 JSON（旧版不认识 ``control`` 时打印帮助/用法）→ 尝试
      旧版顶层动作；
    - 若两轮都失败，优先返回非“帮助/不支持”的具体错误，避免再次把帮助最后一行
      当失败原因展示给用户。
    """
    if not manager:
        return False, "未找到 MuMuManager.exe"
    commands = build_mumu_control_commands(manager, action, index)
    failures: list[str] = []
    for argv in commands:
        try:
            done = xp.run_hidden(
                argv, capture_output=True, timeout=timeout,
                encoding="utf-8", errors="ignore")
        except subprocess.TimeoutExpired:
            return False, f"超时（{timeout}s）"
        except Exception as e:
            return False, f"执行失败: {e}"
        stdout = getattr(done, "stdout", "") or ""
        stderr = getattr(done, "stderr", "") or ""
        returncode = int(getattr(done, "returncode", 0) or 0)
        parsed = _parse_mumu_control_json(stdout)
        if parsed is not None:
            errcode, errmsg = parsed
            if errcode == 0:
                return True, ""
            reason = errmsg or "MuMuManager 返回错误"
            return False, f"{reason}（errcode {errcode}）"
        if returncode == 0 and not _is_mumu_help_output(stdout, stderr):
            # 旧版成功可能无输出；新版成功由上面的 JSON 分支覆盖。
            # 某些旧版对不认识的子命令可能打印帮助仍返回 0，需继续回退。
            return True, ""
        failures.append(_mumu_control_error_detail(stdout, stderr, returncode))
    concrete = [item for item in failures
                if "不支持当前命令" not in item]
    return False, (concrete[-1] if concrete else
                   (failures[-1] if failures else "MuMuManager 执行失败"))


# ===== 模拟器类型（v0.18：卡死恢复按类型选择"关闭/启动实例"的实现） =====
KIND_MUMU = "mumu"
KIND_LD = "ld"
KIND_OTHER = "other"

# 「模拟器类型」配置值 → 类型（0=自动：按截图模式推断）
_EMULATOR_KIND_BY_VALUE = {
    1: KIND_LD,
    2: KIND_MUMU,
    3: KIND_OTHER,
}
# 截图模式 → 类型（3=MuMu，4=雷电；其余都按"其它"处理，只能用 adb 重启）
_KIND_BY_SCREEN_MODE = {3: KIND_MUMU, 4: KIND_LD}


def detect_emulator_kind(config) -> str:
    """解析当前配置使用的模拟器类型：``mumu`` / ``ld`` / ``other``。

    优先级：显式配置「模拟器类型」（0=自动 / 1=雷电 / 2=MuMu / 3=其他）>
    按「截图模式」推断（3→MuMu、4→雷电、其余→other）。任何读取/解析异常都按
    ``other`` 处理（最保守：只尝试 adb 重启，不会误发 MuMu/雷电控制台命令）。
    """
    try:
        raw = config.get_config("模拟器类型", 0)
    except Exception as e:
        logger.debug("读取[模拟器类型]失败（按自动处理）: %s", e)
        raw = 0
    try:
        explicit = _EMULATOR_KIND_BY_VALUE.get(int(raw), "")
    except (TypeError, ValueError):
        explicit = ""
    if explicit:
        return explicit
    try:
        mode = int(config.get_config("截图模式", 0))
    except Exception:
        mode = 0
    return _KIND_BY_SCREEN_MODE.get(mode, KIND_OTHER)


__all__ = [
    "MUMU_MANAGER_CANDIDATES", "MUMU_DLL_CANDIDATES", "MUMU_RUNNING_MARKERS",
    "LD_CONSOLE_NAME", "LD_DLL_NAME", "LD_REQUIRED_FILES",
    "KIND_MUMU", "KIND_LD", "KIND_OTHER", "detect_emulator_kind",
    "is_16_9", "find_first", "find_mumu_manager", "find_mumu_dll",
    "find_ld_console", "missing_files", "check_mumu_files", "check_ld_files",
    "MumuInstanceInfo", "LdInstanceInfo", "parse_mumu_info", "parse_ld_list2",
    "probe_mumu_instance", "probe_ld_instances",
    "MUMU_CONTROL_ACTIONS", "build_mumu_control_commands",
    "run_mumu_manager_action", "probe_mumu_instances",
]
