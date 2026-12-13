"""System.log 资源监控（CPU / 内存 / 进程）—— v0.18。

用途：排查"程序/电脑卡死"这类事后没有日志线索的问题。每 30s 采样一次，写入
`log/<日期>/System.log`（程序级唯一一份，日期目录根层，100MB×10 轮转），
并且**不进日志面板**（独立 logger + propagate=False）。

采样内容（用户指定范围）：
- 系统 CPU 使用率 / 内存占用；
- XUAN 自身整棵进程树（launcher + backend + webview 子进程）的内存合计、CPU 合计、进程数；
- 模拟器进程（MuMu / 雷电已知进程名族）**合并统计**；
- 系统内存占用前 5 的进程。

另外提供 `sample(tag)` 供事件触发：卡死告警、任务失败、调度器启停、程序退出时立刻落一行
（同一秒内的事件只落一条，避免一次事故刷出十几行）。

System.log 不再按配置复制；`_writers` 只保留 config_id→username 诊断元数据。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Optional

try:
    import psutil
except ImportError:  # pragma: no cover - 发行包必装（backend/requirements.txt），本地缺库时降级
    psutil = None

from backend.log_setup import get_program_file_handler
from backend.services import process_groups as proc_groups
from backend.runtime import runtime_stats

# 采样间隔（用户确认：30s；下限 5s，避免误配置把磁盘写满）
DEFAULT_INTERVAL_SECONDS = 30.0
MIN_INTERVAL_SECONDS = 5.0
# 内存 TOP N
TOP_N = 5
# 事件快照去重窗口（秒）
EVENT_DEDUPE_SECONDS = 1.0

# XUAN 自身进程名（向上找根进程时只认这些，避免把终端/explorer 拉进来）
_XUAN_PROCESS_NAMES = {"xuan.exe", "python.exe", "pythonw.exe"}

# 已知模拟器进程名 → 所属模拟器（用于合并统计与标注）
_EMULATOR_PROCESS_NAMES = {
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

_MB = 1024 * 1024
_GB = 1024 * _MB


def _fmt_bytes(value: float) -> str:
    if value >= _GB:
        return f"{value / _GB:.2f}GB"
    return f"{value / _MB:.1f}MB"


class SystemMonitor:
    """进程级单例：按已注册配置写 System.log；采样失败绝不打断调度/任务。"""

    def __init__(self, interval: float = DEFAULT_INTERVAL_SECONDS,
                 logger: Optional[logging.Logger] = None):
        self.logger = logger or logging.getLogger("SystemMonitor")
        try:
            self.interval = max(MIN_INTERVAL_SECONDS, float(interval))
        except (TypeError, ValueError):
            self.interval = DEFAULT_INTERVAL_SECONDS
        self._lock = threading.Lock()
        # config_id -> {"username": str, "logger": logging.Logger}
        self._writers: dict[str, dict] = {}
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started = False
        self._missing_warned = False
        self._last_event_at = 0.0
        self._warmed = False
        # 当前活跃配置（仅用于 UI/诊断；System.log 是程序级唯一文件）
        self._active_id: Optional[str] = None
        self._system_handler: Optional[logging.Handler] = None
        self._system_logger = logging.getLogger("SystemMonitor.File")
        self._system_logger.setLevel(logging.INFO)
        self._system_logger.propagate = False

    # ---------------- 生命周期 ----------------

    def start(self) -> None:
        """启动后台采样线程（幂等）。缺 psutil 时只告警，不影响主程序。"""
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stop_event.clear()
        if psutil is None:
            self._warn_missing()
            return
        self._ensure_system_logger()
        self._warm_up()
        self._thread = threading.Thread(target=self._loop, name="SystemMonitor",
                                        daemon=True)
        self._thread.start()
        self.logger.info("系统资源监控已启动（间隔 %.0fs）", self.interval)

    def stop(self) -> None:
        """停止采样并 flush 所有 System.log handler。"""
        with self._lock:
            if not self._started:
                return
            self._started = False
            self._stop_event.set()
            thread = self._thread
            self._thread = None
        if thread is not None:
            thread.join(timeout=3.0)
        if self._system_handler is not None:
            try:
                self._system_handler.flush()
            except Exception as e:
                self.logger.debug("flush System.log 失败: %s", e)
        self.logger.info("系统资源监控已停止")

    def register_writer(self, config_id: str, username: str) -> None:
        """记录配置元数据（兼容旧调用）。

        新结构下 System.log 是程序级唯一文件，不再为每个配置创建 logger/handler；
        这里只保留 config_id -> username 用于诊断/活跃标记。
        """
        config_id = str(config_id or "")
        if not config_id:
            return
        with self._lock:
            writer = self._writers.get(config_id)
            if writer is None:
                self._writers[config_id] = {"username": username}
            else:
                writer["username"] = username
            self._active_id = self._active_id or config_id
        self.logger.debug("System.log 配置元数据已登记: config=%s user=%s",
                          config_id, username)

    def unregister_writer(self, config_id: str) -> None:
        """摘除配置元数据（不再持有每配置 logger/handler）。"""
        config_id = str(config_id or "")
        if not config_id:
            return
        with self._lock:
            self._writers.pop(config_id, None)
            if self._active_id == config_id:
                self._active_id = next(iter(self._writers), None)
        self.logger.debug("System.log 配置元数据已摘除: config=%s", config_id)

    # ---------------- 采样 ----------------

    def sample(self, tag: str = "periodic", extra_text: Optional[str] = None) -> dict:
        """采样一次并写入 System.log（当前活跃配置）；任何异常都不外抛。

        Args:
            tag: `periodic` 或事件标签（`sched:start` / `ocr:init` / `probe:dml` / `resources:release`…）
            extra_text: 自定义 `breakdown=` 文本；留空时用 `runtime_stats` 自动生成（零扫描）
        """
        if psutil is None:
            self._warn_missing()
            return {}
        try:
            if tag != "periodic":
                now = time.monotonic()
                with self._lock:
                    if now - self._last_event_at < EVENT_DEDUPE_SECONDS:
                        return {}
                    self._last_event_at = now
            data = self._collect()
            breakdown = extra_text if extra_text is not None else self._auto_breakdown(data)
            self._emit(self._format(data, tag, breakdown))
            return data
        except Exception as e:
            # 监控属于辅助能力：失败只留痕，绝不打断调度/任务（外部依赖不可控的降级）
            self.logger.warning("系统资源采样失败（跳过本轮）: %s", e)
            return {}

    def _tick_ocr_resources(self) -> None:
        """周期采样顺带驱动 OCR 资源的宽限释放（不额外起线程）。

        只有在"零活跃调度器 + 无持有者 + 过宽限期"时才会真的动手，
        其余情况拿到 {"released": False, "why": "busy|grace"}，开销可忽略。
        """
        try:
            from backend.runtime import ocr_runtime
            ocr_runtime.maybe_release("periodic")
        except Exception as e:
            self.logger.debug("周期释放 OCR 资源失败（忽略）: %s", e)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            self.sample("periodic")
            self._tick_ocr_resources()
            deadline = time.monotonic() + self.interval
            while (not self._stop_event.is_set()
                   and time.monotonic() < deadline):
                time.sleep(0.5)

    def _warm_up(self) -> None:
        """首次调用 cpu_percent() 恒为 0：先预热一次并丢弃，保证首条数据有意义。"""
        if self._warmed:
            return
        self._warmed = True
        try:
            psutil.cpu_percent(None)
            for proc in self._xuan_processes():
                try:
                    proc.cpu_percent(None)
                except Exception as e:
                    self.logger.debug("预热进程 CPU 采样失败: %s", e)
        except Exception as e:
            self.logger.debug("预热 CPU 采样失败: %s", e)

    def _warn_missing(self) -> None:
        if self._missing_warned:
            return
        self._missing_warned = True
        self.logger.error(
            "未安装 psutil，System.log 资源监控不可用（v0.18 安装包应自带；"
            "热更新不携带依赖，请下载最新安装包）")

    # ---------------- 采集 ----------------

    def _collect(self) -> dict:
        vm = psutil.virtual_memory()
        return {
            "cpu": float(psutil.cpu_percent(None)),
            "mem_percent": float(vm.percent),
            "mem_used": float(vm.used),
            "mem_total": float(vm.total),
            "xuan": self._xuan_stats(),
            "emu": self._emulator_stats(),
            "top": self._top_processes(),
        }

    def _xuan_chain(self) -> list:
        """后端自身 + 向上到 launcher 的祖先链（只认 xuan/python 进程名）。"""
        me = psutil.Process(os.getpid())
        chain = [me]
        parent = me.parent()
        while parent is not None and parent.name().lower() in _XUAN_PROCESS_NAMES:
            chain.append(parent)
            parent = parent.parent()
        return chain

    def _xuan_processes(self) -> list:
        """XUAN 整棵进程树：向上找到 launcher（只认 xuan/python 进程名），再向下递归。"""
        chain = self._xuan_chain()
        if not chain:
            return []
        top = chain[-1]
        procs = {proc.pid: proc for proc in [top] + top.children(recursive=True)}
        for proc in chain:
            procs[proc.pid] = proc
        return list(procs.values())

    def _attributed_webview(self, ancestor_pids: set) -> list:
        """归属本程序的 WebView2 进程（browser + 其子进程）；失败返回空表，绝不打断采样。"""
        try:
            candidates = []
            for proc in psutil.process_iter(["pid", "name"]):
                try:
                    name = str((proc.info or {}).get("name") or "").lower()
                except Exception as e:
                    self.logger.debug("读取进程名失败（跳过）: %s", e)
                    continue
                if name == proc_groups.WEBVIEW_NAME:
                    candidates.append(proc)
            if not candidates:
                return []
            owned = proc_groups.webview_pid_set(candidates, set(ancestor_pids))
            return [proc for proc in candidates if getattr(proc, "pid", None) in owned]
        except Exception as e:
            # 归属属于增强能力：失败只留痕，不影响既有口径（退回"只统计进程树"）
            self.logger.debug("WebView2 归属失败（按进程树统计）: %s", e)
            return []

    def _xuan_stats(self) -> dict:
        """XUAN 真实占用：进程树 ∪ 归属的 WebView2，并按角色分组（划分，各项之和=合计）。"""
        chain = self._xuan_chain()
        chain_pids = [getattr(proc, "pid", 0) for proc in chain]
        entries = list(self._xuan_processes())
        known = {getattr(proc, "pid", 0) for proc in entries}
        owned = set()
        for proc in self._attributed_webview(chain_pids):
            pid = getattr(proc, "pid", 0)
            if not pid:
                continue
            owned.add(pid)
            if pid not in known:
                known.add(pid)
                entries.append(proc)
        groups = proc_groups.classify(entries, os.getpid(), chain_pids, owned)
        stats = proc_groups.total(groups)
        stats["groups"] = groups
        return stats

    def _proc_stats(self, procs: list) -> dict:
        rss = 0
        cpu = 0.0
        count = 0
        for proc in procs:
            try:
                rss += int(proc.memory_info().rss)
                cpu += float(proc.cpu_percent(None))
                count += 1
            except Exception as e:
                # 进程在采样瞬间退出/无权限：跳过该进程并留 DEBUG 线索
                self.logger.debug("跳过进程 %s: %s", getattr(proc, "pid", "?"), e)
        return {"rss": rss, "cpu": cpu, "count": count}

    def _emulator_stats(self) -> dict:
        """模拟器进程按已知进程名族合并统计（多开时全部合并）。"""
        procs = []
        kinds = set()
        for proc in psutil.process_iter(["name"]):
            try:
                name = str((proc.info or {}).get("name") or "").lower()
            except Exception as e:
                self.logger.debug("读取进程名失败: %s", e)
                continue
            kind = _EMULATOR_PROCESS_NAMES.get(name)
            if kind:
                procs.append(proc)
                kinds.add(kind)
        stats = self._proc_stats(procs)
        stats["kind"] = ("mixed" if len(kinds) > 1
                         else (next(iter(kinds)) if kinds else "none"))
        return stats

    def _top_processes(self) -> list[dict]:
        """系统内存占用前 N 的进程（按 RSS 降序）。"""
        items: list[dict] = []
        for proc in psutil.process_iter(["pid", "name", "memory_info"]):
            try:
                info = proc.info or {}
                memory = info.get("memory_info")
                if memory is None:
                    continue
                items.append({
                    "pid": int(info.get("pid") or 0),
                    "name": str(info.get("name") or "?"),
                    "rss": int(memory.rss),
                })
            except Exception as e:
                self.logger.debug("读取进程内存失败: %s", e)
                continue
        items.sort(key=lambda item: item["rss"], reverse=True)
        return items[:TOP_N]

    # ---------------- 输出 ----------------

    def _auto_breakdown(self, data: dict = None) -> str:
        """自动 breakdown：场景图规模 + 分项内部拆分 + OCR 计数器（只读内存，成本可忽略）。"""
        try:
            from backend.services.scheduler_service import peek_shared_scene_graph
            graph = peek_shared_scene_graph()
            if graph is None:
                prefix = "sg=none"
            else:
                scenes = getattr(graph, "scenes", {}) or {}
                elements = 0
                image_bytes = 0
                for scene in scenes.values():
                    for element in (getattr(scene, "elements", ()) or ()):
                        elements += 1
                        for attr in ("gray", "mask"):
                            array = getattr(element, attr, None)
                            if array is not None:
                                image_bytes += int(getattr(array, "nbytes", 0) or 0)
                # sg_kb = 元素模板图（gray+mask）常驻字节，用于判断"后端涨是不是场景图"
                prefix = f"sg={len(scenes)}场景/{elements}元素/{image_bytes // 1024}KB"
        except Exception as e:
            self.logger.debug("读取共享场景图规模失败（breakdown 降级）: %s", e)
            prefix = "sg=?"

        extra = {}
        groups = ((data or {}).get("xuan") or {}).get("groups") or {}
        roles = (groups.get("webview") or {}).get("roles") or {}
        if roles:
            short = {"browser": "b", "renderer": "r", "gpu": "g",
                     "utility": "u", "crashpad": "c", "other": "o"}
            ordered = sorted(roles.items(), key=lambda item: -item[1])
            extra["wv"] = "/".join(
                f"{short.get(name, name)}:{_fmt_bytes(value)}" for name, value in ordered)
        launcher_pids = (groups.get("launcher") or {}).get("pids") or []
        if launcher_pids:
            extra["lp"] = "/".join(f"{pid}:{_fmt_bytes(rss)}" for pid, rss in launcher_pids[:3])
        try:
            extra["th"] = threading.active_count()
        except Exception as e:
            self.logger.debug("读取线程数失败（忽略）: %s", e)
        try:
            return runtime_stats.breakdown(prefix, **extra)
        except Exception as e:
            self.logger.debug("生成 breakdown 失败（忽略）: %s", e)
            return prefix

    def _format(self, data: dict, tag: str, extra_text: Optional[str] = None) -> str:
        xuan = data.get("xuan", {})
        emu = data.get("emu", {})
        top = ", ".join(
            f"{item['name']}({item['pid']}):{_fmt_bytes(item['rss'])}"
            for item in data.get("top", [])
        ) or "无"
        groups = xuan.get("groups") or {}
        parts = " ".join(
            f"{name}={_fmt_bytes(groups.get(name, {}).get('rss', 0))}"
            for name in proc_groups.GROUP_ORDER
            if (groups.get(name) or {}).get("count")
        )
        parts_suffix = f" ({parts})" if parts else ""
        return (
            f"tag={tag} | CPU={data.get('cpu', 0.0):.1f}% "
            f"MEM={data.get('mem_percent', 0.0):.1f}%"
            f"({_fmt_bytes(data.get('mem_used', 0))}/{_fmt_bytes(data.get('mem_total', 0))})"
            f" | XUAN rss={_fmt_bytes(xuan.get('rss', 0))}"
            f" cpu={xuan.get('cpu', 0.0):.1f}% procs={xuan.get('count', 0)}"
            f"{parts_suffix}"
            f"{' | breakdown=' + extra_text if extra_text else ''}"
            f" | EMU({emu.get('kind', 'none')}) rss={_fmt_bytes(emu.get('rss', 0))}"
            f" cpu={emu.get('cpu', 0.0):.1f}% procs={emu.get('count', 0)}"
            f" | TOP{TOP_N}={top}"
        )

    def set_active(self, config_id: str) -> None:
        """标记"当前活跃配置"（有调度器在跑的那个）；System.log 只写它一份。

        同一行写进 N 个用户目录曾是纯重复写盘（6 配置 = 6 倍）。没有活跃配置时
        （例如程序刚启动、还没启动过调度器）退回"写全部已注册配置"，保证不丢日志。
        """
        config_id = str(config_id or "")
        if not config_id:
            return
        with self._lock:
            if config_id in self._writers:
                self._active_id = config_id

    def active_config(self) -> Optional[str]:
        with self._lock:
            return self._active_id

    def _ensure_system_logger(self) -> None:
        handler = get_program_file_handler("System.log")
        if handler is self._system_handler:
            return
        for old in list(self._system_logger.handlers):
            try:
                self._system_logger.removeHandler(old)
            except Exception:
                pass
        self._system_handler = handler
        self._system_logger.addHandler(handler)

    def _emit(self, line: str) -> None:
        try:
            self._ensure_system_logger()
            self._system_logger.info("%s", line)
        except Exception as e:
            self.logger.warning("写入程序级 System.log 失败: %s", e)

    # ---------------- 供测试/诊断 ----------------

    def registered_configs(self) -> list[str]:
        with self._lock:
            return sorted(self._writers)

    def flush(self) -> None:
        if self._system_handler is not None:
            try:
                self._system_handler.flush()
            except Exception as e:
                self.logger.debug("flush System.log 失败: %s", e)


_singleton: Optional[SystemMonitor] = None
_singleton_lock = threading.Lock()


def get_system_monitor() -> SystemMonitor:
    """进程级单例（由 main.lifespan 启动；Config 注册写入目标）。"""
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            _singleton = SystemMonitor()
        return _singleton


__all__ = [
    "DEFAULT_INTERVAL_SECONDS", "MIN_INTERVAL_SECONDS", "TOP_N",
    "SystemMonitor", "get_system_monitor",
]
