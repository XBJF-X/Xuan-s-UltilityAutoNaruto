# -*- coding: utf-8 -*-
"""预约启动（Todo B1，统一待办 T2）。

用户点「预约启动」→ 选一个时间 → 到点自动执行**一键启动链**（开模拟器 → 等 adb →
开火影），可选顺带启动调度器。原则与手动点按钮完全一致：模拟器只能由本程序拉起
（`EmulatorController`），不直接调平台命令行。

## 关键约定

* **内存态**：预约存在后端进程里。程序退出/重启后预约消失 —— 因为"到点启动"
  必须由助手进程执行（它负责开模拟器）；若需开机自动拉起助手，用 Windows
  任务计划启动 launcher（文档已写）。
* 到点动作在后台线程串行执行（一次一键启动可能 60s），不会阻塞其它预约；
* 触发后条目自动移除；用户可随时取消；
* 时间语义：
  - ``auto``：今天的 HH:MM 还没到 → 今天；已过 → 明天（用户"随手点一下"的常见预期）
  - ``today``：今天该时刻（已过则**立即**触发，便于测试/补启动）
  - ``tomorrow``：明天该时刻
* 重复模式（2026-12-08 用户要求）：
  - ``once``：只预约启动一次（到点触发后删除）；
  - ``daily``：每天该时刻启动；每次触发后自动把条目顺延到次日同时刻，直到用户取消。
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Callable, Optional

logger = logging.getLogger("StartSchedule")

#: 后台检查间隔（秒）：预约精度到分钟，1s 足够且几乎不耗 CPU
CHECK_INTERVAL = 1.0
#: 同时存在的预约上限（防误点刷屏；取消后可再加）
MAX_ENTRIES = 20

DAY_AUTO = "auto"
DAY_TODAY = "today"
DAY_TOMORROW = "tomorrow"
_DAYS = {DAY_AUTO, DAY_TODAY, DAY_TOMORROW}

#: 预约重复模式（用户 2026-12-08 要求：一次 / 每天定时）
MODE_ONCE = "once"
MODE_DAILY = "daily"
_MODES = {MODE_ONCE, MODE_DAILY}


def parse_time(text: str) -> tuple[int, int]:
    """``"07:30"`` → (7, 30)；格式不对抛 ValueError。"""
    parts = str(text or "").strip().replace("：", ":").split(":")
    if len(parts) != 2:
        raise ValueError(f"时间格式应为 HH:MM：{text}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"时间超出范围：{text}")
    return hour, minute


def resolve_at(now: datetime, time_text: str, day: str = DAY_AUTO) -> datetime:
    """把「HH:MM + 今天/明天/自动」解析成具体时刻。"""
    hour, minute = parse_time(time_text)
    day = day if day in _DAYS else DAY_AUTO
    at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if day == DAY_TODAY:
        return at
    if day == DAY_TOMORROW:
        return at + timedelta(days=1)
    return at if at > now else at + timedelta(days=1)


class StartSchedule:
    """预约启动管理器（进程级单例由 API 层持有）。"""

    def __init__(self, fire: Optional[Callable[[dict], None]] = None,
                 *, now_fn: Callable[[], datetime] | None = None,
                 check_interval: float = CHECK_INTERVAL):
        self._lock = threading.RLock()
        self._entries: dict[int, dict] = {}
        self._next_id = 1
        self._fire = fire
        self._now = now_fn or datetime.now
        self._check_interval = max(0.2, float(check_interval))
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self.logger = logging.getLogger("StartSchedule")

    # ---------------------------------------------------------------- 配置
    def configure(self, fire: Optional[Callable[[dict], None]]) -> None:
        """注入到点执行的业务回调（由 API 层接线，保持 services 不依赖 api）。"""
        self._fire = fire

    def now(self) -> datetime:
        return self._now()

    # ---------------------------------------------------------------- 增删查
    def add(self, config_id: str, at: datetime,
            *, start_scheduler: bool = False, mode: str = MODE_ONCE) -> dict:
        """登记一条预约；返回条目 dict（含 id）。

        ``mode``：``once``（默认，触发一次后删除）/ ``daily``（每天该时刻触发，
        触发后自动顺延到次日）。
        """
        config_id = str(config_id or "").strip()
        if not config_id:
            raise ValueError("缺少配置 id")
        mode = mode if mode in _MODES else MODE_ONCE
        with self._lock:
            if len(self._entries) >= MAX_ENTRIES:
                raise ValueError(f"预约数量已达上限（{MAX_ENTRIES}），请先取消不用的")
            entry = {
                "id": self._next_id,
                "config_id": config_id,
                "at": at.replace(second=0, microsecond=0),
                "start_scheduler": bool(start_scheduler),
                "mode": mode,
                "created_at": self.now(),
            }
            self._entries[entry["id"]] = entry
            self._next_id += 1
        self.ensure_worker()
        self.logger.info("已登记预约启动：%s @ %s（%s，同时启动调度器=%s）",
                         config_id, entry["at"].strftime("%Y-%m-%d %H:%M"),
                         "每天" if mode == MODE_DAILY else "仅一次",
                         entry["start_scheduler"])
        return dict(entry)

    def cancel(self, entry_id: int) -> bool:
        with self._lock:
            removed = self._entries.pop(int(entry_id), None)
        if removed is not None:
            self.logger.info("已取消预约启动 #%s（%s）", entry_id, removed["config_id"])
        return removed is not None

    def cancel_config(self, config_id: str) -> int:
        with self._lock:
            doomed = [eid for eid, e in self._entries.items()
                      if e["config_id"] == str(config_id)]
            for eid in doomed:
                self._entries.pop(eid, None)
        return len(doomed)

    def list(self) -> list[dict]:
        with self._lock:
            entries = [dict(e) for e in self._entries.values()]
        return sorted(entries, key=lambda e: e["at"])

    def snapshot(self) -> list[dict]:
        """可 JSON 化的列表（时间转字符串，供接口/日志展示）。"""
        result = []
        for entry in self.list():
            item = dict(entry)
            item["at"] = entry["at"].strftime("%Y-%m-%d %H:%M")
            item["created_at"] = entry["created_at"].strftime("%Y-%m-%d %H:%M:%S")
            item["mode"] = entry.get("mode", MODE_ONCE)
            item["in_seconds"] = max(0, int((entry["at"] - self.now()).total_seconds()))
            result.append(item)
        return result

    # ---------------------------------------------------------------- 到点检查
    def check_due(self) -> list[dict]:
        """取出所有已到点的预约（并移除），逐个交给 fire。返回已触发的条目。"""
        now = self.now()
        due: list[dict] = []
        with self._lock:
            for entry in list(self._entries.values()):
                if entry["at"] > now:
                    continue
                due.append(dict(entry))       # 保留本次触发时刻（daily 随后会被顺延）
                if entry.get("mode") == MODE_DAILY:
                    # 每天定时：触发后顺延到下一个未来日期（电脑睡眠跨过多天也只补一次）
                    next_at = entry["at"] + timedelta(days=1)
                    while next_at <= now:
                        next_at += timedelta(days=1)
                    entry["at"] = next_at
                else:
                    self._entries.pop(entry["id"], None)
        for entry in sorted(due, key=lambda e: e["at"]):
            self.logger.info("预约启动到点：%s（%s）", entry["config_id"],
                             entry["at"].strftime("%H:%M"))
            fire = self._fire
            if fire is None:
                self.logger.warning("预约启动没有注册执行回调，跳过 %s", entry["config_id"])
                continue
            try:
                fire(dict(entry))
            except Exception as e:                 # 单条失败不影响其它预约
                self.logger.error("预约启动执行失败（%s）: %s", entry["config_id"], e,
                                  exc_info=True)
        return due

    # ---------------------------------------------------------------- 线程
    def ensure_worker(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._loop, name="start-schedule",
                                            daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)
        self._thread = None

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.check_due()
            except Exception as e:
                self.logger.error("预约启动检查异常（继续运行）: %s", e, exc_info=True)
            self._stop_event.wait(self._check_interval)


#: 进程级单例（API 层在导入时注入 fire 回调）
start_schedule = StartSchedule()


__all__ = [
    "CHECK_INTERVAL", "DAY_AUTO", "DAY_TODAY", "DAY_TOMORROW", "MAX_ENTRIES",
    "MODE_ONCE", "MODE_DAILY",
    "StartSchedule", "parse_time", "resolve_at", "start_schedule",
]
