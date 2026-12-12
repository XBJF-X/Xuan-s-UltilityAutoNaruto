# -*- coding: utf-8 -*-
"""System.log 进程归属与分组（v0.18.1 内存优化 C 项）。

## 为什么需要
`System.log` 原来只统计"按 ppid 找到的那棵树"，而 **WebView2 的 browser 进程父进程是
explorer.exe**（Chromium 子进程被收养的常见行为），ppid 链在宿主处断开 → 整组 WebView
进程（实测 477.5MB）不计入，口径少报 41%。

## 归属信号（按可靠性排序）
1. `--mojo-named-platform-channel-pipe=<宿主PID>.<a>.<b>`：WebView2 自己写进命令行的
   宿主进程 PID，命中本程序祖先链即归属（最精确，不受改名/重打包影响）；
2. `--user-data-dir=<目录>`：与宿主指定的 WebView2 用户数据目录相同；
3. browser 的 ppid 递归收子进程（renderer / gpu / utility / crashpad）。

## 分组
`backend / launcher / webview / ocr_worker / other(=conhost+shim)`，**划分而非重叠**：
每个进程只落一组，因此各项之和恒等于合计（可供 System.log 自洽校验）。

本模块只做纯逻辑（对"假进程"也能跑），采集仍由 `system_monitor` 负责，便于离线回归。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

logger = logging.getLogger(__name__)

GROUP_BACKEND = "backend"
GROUP_LAUNCHER = "launcher"
GROUP_UI = "ui"
GROUP_WEBVIEW = "webview"
GROUP_WORKER = "ocr_worker"
GROUP_OTHER = "other"

# 输出顺序：与 System.log 分项一致（worker 仅在有 worker 进程时出现）
GROUP_ORDER = (GROUP_BACKEND, GROUP_LAUNCHER, GROUP_UI, GROUP_WEBVIEW,
               GROUP_WORKER, GROUP_OTHER)

WEBVIEW_NAME = "msedgewebview2.exe"
CONHOST_NAME = "conhost.exe"
MOJO_FLAG = "--mojo-named-platform-channel-pipe="
USER_DATA_FLAG = "--user-data-dir="
# 不含该标记的 webview 进程即 browser（渲染/GPU/utility 进程都带 --type=）
TYPE_FLAG = "--type="
LAUNCHER_SCRIPT = "launcher.py"
UI_MARKERS = ("ui.main", "ui/main.py", "ui\\main.py")
BACKEND_MARKERS = ("backend.main", "uvicorn")
WORKER_MARKERS = ("ocr_worker",)


# ---------------------------------------------------------------- 进程字段读取

def _name(proc: Any) -> str:
    for attr in ("name",):
        try:
            value = getattr(proc, attr)
            value = value() if callable(value) else value
            if value:
                return str(value).lower()
        except Exception as exc:  # 进程已退出/无权限：按"未知"处理，不影响其它进程
            logger.debug("读取进程名失败 %s: %s", getattr(proc, "pid", "?"), exc)
    try:
        return str((getattr(proc, "info", {}) or {}).get("name") or "").lower()
    except Exception as exc:
        logger.debug("读取 info.name 失败 %s: %s", getattr(proc, "pid", "?"), exc)
        return ""


def _cmdline(proc: Any) -> List[str]:
    try:
        value = proc.cmdline()
        return [str(x) for x in (value or [])]
    except Exception as exc:  # 已退出/无权限：当作空命令行（后续规则会退化为按名字判定）
        logger.debug("读取命令行失败 %s: %s", getattr(proc, "pid", "?"), exc)
        return []


def _ppid(proc: Any) -> Optional[int]:
    try:
        return int(proc.ppid())
    except Exception as exc:
        logger.debug("读取父进程失败 %s: %s", getattr(proc, "pid", "?"), exc)
        return None


def _rss(proc: Any) -> int:
    try:
        return int(proc.memory_info().rss)
    except Exception as exc:
        logger.debug("读取 RSS 失败 %s: %s", getattr(proc, "pid", "?"), exc)
        return 0


def _cpu(proc: Any) -> float:
    try:
        return float(proc.cpu_percent(None))
    except Exception as exc:
        logger.debug("读取 CPU 失败 %s: %s", getattr(proc, "pid", "?"), exc)
        return 0.0


def _pid(proc: Any) -> int:
    try:
        return int(proc.pid)
    except Exception:
        return 0


# ---------------------------------------------------------------- 命令行解析

def _flag_value(cmdline: Sequence[str], flag: str) -> Optional[str]:
    for token in cmdline:
        token = str(token)
        if token.startswith(flag):
            return token[len(flag):].strip('"')
    return None


def mojo_host_pid(cmdline: Sequence[str]) -> Optional[int]:
    """从 WebView2 browser 命令行里取宿主进程 PID（`--mojo-named-platform-channel-pipe=166044.1.2`）。"""
    value = _flag_value(cmdline, MOJO_FLAG)
    if not value:
        return None
    head = value.split(".")[0]
    try:
        return int(head)
    except (TypeError, ValueError):
        return None


def user_data_dir(cmdline: Sequence[str]) -> Optional[str]:
    value = _flag_value(cmdline, USER_DATA_FLAG)
    if not value:
        return None
    return value.replace("/", "\\").rstrip("\\").lower()


def is_browser(proc: Any) -> bool:
    """名字是 webview 且命令行不含 --type= → 这是 browser 主进程（不是子进程）。"""
    if _name(proc) != WEBVIEW_NAME:
        return False
    return not any(str(t).startswith(TYPE_FLAG) for t in _cmdline(proc))


# ---------------------------------------------------------------- 归属

def webview_pid_set(
    candidates: Iterable[Any],
    ancestor_pids: Set[int],
    user_data_dirs: Sequence[str] = (),
) -> Set[int]:
    """在候选进程（通常=全机 msedgewebview2.exe）里挑出"属于本程序"的那些 PID。

    Args:
        candidates: 候选进程（可含多套 webview：VS Code / 其它应用 / 本程序）
        ancestor_pids: 本程序祖先链 PID（后端自己 + launcher 链）
        user_data_dirs: 本程序 WebView2 用户数据目录（兜底信号，可空）

    Returns:
        归属本程序的 PID 集合（含 browser 与其后代）。
    """
    normalized_dirs = {str(d).replace("/", "\\").rstrip("\\").lower() for d in user_data_dirs if d}
    procs = list(candidates)
    browsers: List[Any] = []
    for proc in procs:
        try:
            if is_browser(proc):
                browsers.append(proc)
        except Exception as exc:
            logger.debug("判定 browser 失败 %s: %s", _pid(proc), exc)

    owned_browsers: Set[int] = set()
    for browser in browsers:
        cmdline = _cmdline(browser)
        host = mojo_host_pid(cmdline)
        if host is not None and host in ancestor_pids:
            owned_browsers.add(_pid(browser))
            continue
        udd = user_data_dir(cmdline)
        if udd and normalized_dirs and udd in normalized_dirs:
            owned_browsers.add(_pid(browser))

    if not owned_browsers:
        return set()

    owned = set(owned_browsers)
    # browser 的子孙（renderer / gpu / utility / crashpad）
    changed = True
    while changed:
        changed = False
        for proc in procs:
            pid = _pid(proc)
            if pid in owned:
                continue
            if _ppid(proc) in owned:
                owned.add(pid)
                changed = True
    return owned


# ---------------------------------------------------------------- 分组

def _empty_group() -> Dict[str, Any]:
    # pids/roles 只用于 System.log 的"分项内部拆分"（webview 是 browser 还是 renderer 在涨），
    # 不参与合计（合计只累加 rss/cpu/count）。
    return {"rss": 0, "cpu": 0.0, "count": 0, "pids": [], "roles": {}}


def _webview_role(proc: Any) -> str:
    """webview 进程角色：browser / renderer / gpu / utility / crashpad / other。"""
    if is_browser(proc):
        return "browser"
    joined = " ".join(_cmdline(proc))
    for role in ("renderer", "gpu", "utility", "crashpad"):
        if ("--type=" + role) in joined:
            return role
    return "other"


def classify(
    entries: Iterable[Any],
    me_pid: int,
    chain_pids: Sequence[int],
    owned_webview_pids: Optional[Set[int]] = None,
) -> Dict[str, Dict[str, float]]:
    """把进程按角色分组（划分：每个 PID 只落一组）。

    Args:
        entries: 待分组进程（进程树 ∪ 归属的 WebView2）
        me_pid: 后端自身 PID（= backend 组）
        chain_pids: 后端到 launcher 的祖先链（除 me 外都是 shim 或 launcher）
        owned_webview_pids: 已归属的 WebView2 PID 集合

    Returns:
        {组名: {"rss": int, "cpu": float, "count": int}}，只含 count>0 的组。
    """
    webview = set(owned_webview_pids or ())
    chain = {int(p) for p in chain_pids}
    groups: Dict[str, Dict[str, float]] = {}
    seen: Set[int] = set()
    entries = list(entries)

    # 父进程表：用于判定"某个 webview 进程是不是我们这条链的后代"
    # （另一应用的 WebView2 同名同貌，只能靠祖先关系区分）
    parent_of: Dict[int, int] = {}
    for proc in entries:
        pid = _pid(proc)
        if pid:
            parent_of[pid] = _ppid(proc) or 0
    ours = chain | {int(me_pid)} | webview

    def _belongs_to_program(pid: int) -> bool:
        seen_parents: Set[int] = set()
        current = pid
        for _ in range(32):  # 进程树深度上限，防御环
            parent = parent_of.get(current)
            if not parent or parent in seen_parents:
                return False
            if parent in ours:
                return True
            seen_parents.add(parent)
            current = parent
        return False

    for proc in entries:
        pid = _pid(proc)
        if not pid or pid in seen:
            continue
        seen.add(pid)
        name = _name(proc)
        cmdline = _cmdline(proc)
        joined = " ".join(cmdline).lower()
        is_launcher_script = LAUNCHER_SCRIPT in joined or (name in ("xuan.exe", "xuan"))

        if pid in webview:
            group = GROUP_WEBVIEW
        elif name == WEBVIEW_NAME:
            # 同名进程里只认"本程序这条链的后代"；其它应用的 WebView2 落 other
            group = GROUP_WEBVIEW if _belongs_to_program(pid) else GROUP_OTHER
        elif pid == int(me_pid):
            group = GROUP_BACKEND
        elif name == CONHOST_NAME:
            group = GROUP_OTHER
        elif any(marker in joined for marker in UI_MARKERS):
            group = GROUP_UI
        elif any(tag in joined for tag in WORKER_MARKERS):
            group = GROUP_WORKER
        elif is_launcher_script:
            # cmdline 明确是 launcher.py：链上的其它 python 才是"启动垫片"
            group = GROUP_LAUNCHER
        elif pid in chain:
            group = GROUP_OTHER  # 没带 launcher.py 的祖先 = venv/uviсorn 垫片
        elif any(tag in joined for tag in BACKEND_MARKERS):
            group = GROUP_BACKEND
        elif name in ("xuan.exe",):
            group = GROUP_LAUNCHER
        else:
            group = GROUP_OTHER

        rss_bytes = _rss(proc)
        bucket = groups.setdefault(group, _empty_group())
        bucket["rss"] += rss_bytes
        bucket["cpu"] += _cpu(proc)
        bucket["count"] += 1
        bucket["pids"].append((pid, rss_bytes))
        if group == GROUP_WEBVIEW:
            role = _webview_role(proc)
            bucket["roles"][role] = bucket["roles"].get(role, 0) + rss_bytes

    result: Dict[str, Dict[str, Any]] = {}
    for name in GROUP_ORDER:
        if name not in groups:
            continue
        bucket = groups[name]
        bucket["pids"] = sorted(bucket["pids"], key=lambda item: -item[1])[:6]
        if not bucket["roles"]:
            bucket.pop("roles", None)
        result[name] = bucket
    return result


def total(groups: Dict[str, Dict[str, float]]) -> Dict[str, float]:
    """各组之和（划分语义下即"真实合计"）。"""
    rss = sum(int(g.get("rss", 0)) for g in groups.values())
    cpu = sum(float(g.get("cpu", 0.0)) for g in groups.values())
    count = sum(int(g.get("count", 0)) for g in groups.values())
    return {"rss": rss, "cpu": cpu, "count": count}


__all__ = [
    "GROUP_BACKEND", "GROUP_LAUNCHER", "GROUP_UI", "GROUP_WEBVIEW",
    "GROUP_WORKER", "GROUP_OTHER",
    "GROUP_ORDER", "WEBVIEW_NAME", "CONHOST_NAME", "MOJO_FLAG", "USER_DATA_FLAG",
    "mojo_host_pid", "user_data_dir", "is_browser", "webview_pid_set", "classify", "total",
]
