"""System.log 资源监控（CPU / 内存 / 进程）—— v0.18。

用途：排查"程序/电脑卡死"这类事后没有日志线索的问题。每 30s 采样一次，写入
`log/<用户名>/<日期>/System.log`（与 `Xuan.log` **完全同构**：同目录、同 100MB×10
轮转、同 3 天目录清理），并且**不进日志面板**（独立 logger + propagate=False）。

采样内容（用户指定范围）：
- 系统 CPU 使用率 / 内存占用；
- XUAN 自身整棵进程树（launcher + backend + webview 子进程）的内存合计、CPU 合计、进程数；
- 模拟器进程（MuMu / 雷电已知进程名族）**合并统计**；
- 系统内存占用前 5 的进程。

另外提供 `sample(tag)` 供事件触发：卡死告警、任务失败、调度器启停、程序退出时立刻落一行
（同一秒内的事件只落一条，避免一次事故刷出十几行）。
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

from backend.log_setup import get_config_system_handler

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
        for writer in self._writers.values():
            for handler in list(writer["logger"].handlers):
                try:
                    handler.flush()
                except Exception as e:
                    self.logger.debug("flush System.log 失败: %s", e)
        self.logger.info("系统资源监控已停止")

    def register_writer(self, config_id: str, username: str) -> None:
        """注册一个配置（由 Config 挂载日志 handler 时调用，幂等）。

        与 `Xuan.log` 同一时刻创建（`Config._attach_config_log_handler` 里成对创建），
        因此"有 Xuan.log 就有 System.log"。
        """
        config_id = str(config_id or "")
        if not config_id:
            return
        with self._lock:
            writer = self._writers.get(config_id)
            if writer is not None and writer.get("username") == username:
                return
            logger = logging.getLogger(f"SystemMonitor.{config_id}")
            logger.setLevel(logging.INFO)
            logger.propagate = False  # 不进 Main.log、不进 WS 日志面板
            if writer is None:
                self._writers[config_id] = {"username": username, "logger": logger}
            else:
                writer["username"] = username
        self.logger.debug("System.log 写入已注册: config=%s user=%s", config_id, username)

    def unregister_writer(self, config_id: str) -> None:
        """摘除某个配置的 System.log 写入目标（配置被删除时调用）。

        注册表以 config_id 为键且从不自动移除：用户反复增删配置时，旧 logger
        （以及它身上挂的 System.log handler）会一直留在进程里。
        这里只摘除 **本 logger 上的 handler 引用**，不关闭 handler —— 同一用户的
        另一个配置可能还在用同一个 handler 对象（按 (用户名, 日期) 缓存）。
        """
        config_id = str(config_id or "")
        if not config_id:
            return
        with self._lock:
            writer = self._writers.pop(config_id, None)
        if writer is None:
            return
        logger = writer.get("logger")
        for handler in list(getattr(logger, "handlers", []) or []):
            try:
                handler.flush()
            except Exception as e:
                self.logger.debug("flush 被摘除配置的 System.log 失败（忽略）: %s", e)
            try:
                logger.removeHandler(handler)
            except Exception as e:
                self.logger.debug("移除 System.log handler 失败（忽略）: %s", e)
        self.logger.debug("System.log 写入已摘除: config=%s", config_id)

    # ---------------- 采样 ----------------

    def sample(self, tag: str = "periodic") -> dict:
        """采样一次并写入所有已注册配置的 System.log；任何异常都不外抛。"""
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
            self._emit(self._format(data, tag))
            return data
        except Exception as e:
            # 监控属于辅助能力：失败只留痕，绝不打断调度/任务（外部依赖不可控的降级）
            self.logger.warning("系统资源采样失败（跳过本轮）: %s", e)
            return {}

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            self.sample("periodic")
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
            "xuan": self._proc_stats(self._xuan_processes()),
            "emu": self._emulator_stats(),
            "top": self._top_processes(),
        }

    def _xuan_processes(self) -> list:
        """XUAN 整棵进程树：向上找到 launcher（只认 xuan/python 进程名），再向下递归。"""
        me = psutil.Process(os.getpid())
        chain = [me]
        parent = me.parent()
        while parent is not None and parent.name().lower() in _XUAN_PROCESS_NAMES:
            chain.append(parent)
            parent = parent.parent()
        top = chain[-1]
        procs = {proc.pid: proc for proc in [top] + top.children(recursive=True)}
        for proc in chain:
            procs[proc.pid] = proc
        return list(procs.values())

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

    def _format(self, data: dict, tag: str) -> str:
        xuan = data.get("xuan", {})
        emu = data.get("emu", {})
        top = ", ".join(
            f"{item['name']}({item['pid']}):{_fmt_bytes(item['rss'])}"
            for item in data.get("top", [])
        ) or "无"
        return (
            f"tag={tag} | CPU={data.get('cpu', 0.0):.1f}% "
            f"MEM={data.get('mem_percent', 0.0):.1f}%"
            f"({_fmt_bytes(data.get('mem_used', 0))}/{_fmt_bytes(data.get('mem_total', 0))})"
            f" | XUAN rss={_fmt_bytes(xuan.get('rss', 0))}"
            f" cpu={xuan.get('cpu', 0.0):.1f}% procs={xuan.get('count', 0)}"
            f" | EMU({emu.get('kind', 'none')}) rss={_fmt_bytes(emu.get('rss', 0))}"
            f" cpu={emu.get('cpu', 0.0):.1f}% procs={emu.get('count', 0)}"
            f" | TOP{TOP_N}={top}"
        )

    def _emit(self, line: str) -> None:
        with self._lock:
            writers = list(self._writers.values())
        for writer in writers:
            try:
                handler = get_config_system_handler(writer["username"])
                logger = writer["logger"]
                # 跨天/改用户名时换 handler：同一个 logger 只保留当前日期的 System.log
                for existing in list(logger.handlers):
                    if (getattr(existing, "_xuan_system_handler", False)
                            and existing is not handler):
                        logger.removeHandler(existing)
                if handler not in logger.handlers:
                    handler._xuan_system_handler = True
                    logger.addHandler(handler)
                logger.info(line)
            except Exception as e:
                self.logger.warning(
                    "写入 System.log 失败（config 用户=%s）: %s",
                    writer.get("username"), e)

    # ---------------- 供测试/诊断 ----------------

    def registered_configs(self) -> list[str]:
        with self._lock:
            return sorted(self._writers)

    def flush(self) -> None:
        with self._lock:
            writers = list(self._writers.values())
        for writer in writers:
            for handler in list(writer["logger"].handlers):
                try:
                    handler.flush()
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
