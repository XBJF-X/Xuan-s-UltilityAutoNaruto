# -*- coding: utf-8 -*-
"""预约启动（Todo B1 / Windows 任务计划版）。

用户点「预约启动」→ 选一个时间 → 到点自动执行**一键启动链**（开模拟器 → 等 adb →
开火影），可选顺带启动调度器。原则与手动点按钮完全一致：模拟器只能由本程序拉起
（`EmulatorController`），不直接调平台命令行。

## 关键约定（2026-12-15 改为配置持久化 + Windows 任务计划唤醒）

* **持久化**：预约字段写入各配置 ``Config_N.json`` 的顶层 ``预约启动`` 列表
  （DefaultConfig / config_schema 已声明）；每个配置独立，不再用 ``state/`` 新文件。
* **Windows 任务计划只做唤醒**：每个条目登记一个 ``Xuan-ScheduleStart-<id>`` 任务，
  到点执行 ``Xuan.exe --scheduled-wake <id>``；软件未运行则拉起 Xuan（托盘隐藏），
  运行中则直接退出无副作用。启动链与调度器仍由本进程执行。
* 软件运行中：本模块 1 秒 ``check_due`` 定时器执行；任务计划唤醒不重复触发。
* 迟到补跑：保持原行为 —— once 迟到也跑一次；daily 跨多天只补一次并顺延到未来时刻。
* 到点动作在后台线程串行执行，轮到每条时才提交，期间可取消尚未启动的预约；
* 重复模式：
  - ``once``：只预约启动一次（到点触发后删除条目与任务计划）；
  - ``daily``：每天该时刻启动；触发后把条目顺延到次日同时刻，任务计划保持每日触发；
* 注册失败：``TaskSchedulerService.register`` 抛错时**不写配置、不进内存**；
* 测试/无 Windows 环境：``store`` / ``task_scheduler`` 均可注入 fake，保持纯内存可用。
"""
from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from backend.core.config_schema import SCHEDULE_ENTRY_FIELDS
from backend.services.schedule_store import ScheduleStoreError
from backend.services.task_scheduler import TaskSchedulerError, task_name_for

logger = logging.getLogger("StartSchedule")

#: 后台检查间隔（秒）：预约精度到分钟，1s 足够且几乎不耗 CPU
CHECK_INTERVAL = 1.0
#: 同时存在的预约上限（防误点刷屏；取消后可再加）
MAX_ENTRIES = 20

#: 配置顶层字段名与条目 schema（持久化字段；任务名/任务状态不落盘）
SCHEDULE_FIELD = "预约启动"
ENTRY_FIELDS = SCHEDULE_ENTRY_FIELDS

DAY_AUTO = "auto"
DAY_TODAY = "today"
DAY_TOMORROW = "tomorrow"
_DAYS = {DAY_AUTO, DAY_TODAY, DAY_TOMORROW}

#: 预约重复模式（用户 2026-12-08 要求：一次 / 每天定时）
MODE_ONCE = "once"
MODE_DAILY = "daily"
_MODES = {MODE_ONCE, MODE_DAILY}

_AT_FMT = "%Y-%m-%d %H:%M"
_CREATED_FMT = "%Y-%m-%d %H:%M:%S"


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


def serialize_entry(entry: dict) -> dict:
    """运行中条目 → 配置持久化字段（仅 schema 字段，不含 config_id/task_name）。"""
    at = entry.get("at")
    if not isinstance(at, datetime):
        raise ScheduleStoreError(f"预约条目时间无效：{at!r}")
    created = entry.get("created_at")
    if not isinstance(created, datetime):
        created = datetime.now()
    mode = str(entry.get("mode") or MODE_ONCE)
    if mode not in _MODES:
        mode = MODE_ONCE
    return {
        "id": str(entry.get("id") or ""),
        "mode": mode,
        "at": at.strftime(_AT_FMT),
        "start_scheduler": bool(entry.get("start_scheduler")),
        "created_at": created.strftime(_CREATED_FMT),
    }


def _parse_entry(raw: Any, config_id: str) -> dict | None:
    """校验并解析单条持久化字段；非法条目返回 None（调用方记 WARNING）。"""
    if not isinstance(raw, dict):
        return None
    entry_id = str(raw.get("id") or "").strip()
    mode = str(raw.get("mode") or MODE_ONCE).strip().lower()
    if not entry_id or mode not in _MODES:
        return None
    at_text = str(raw.get("at") or "").strip().replace("T", " ")
    try:
        at = datetime.strptime(at_text[:16], _AT_FMT)
    except ValueError:
        return None
    created_text = str(raw.get("created_at") or "").strip().replace("T", " ")
    try:
        created = datetime.strptime(created_text[:19], _CREATED_FMT)
    except ValueError:
        created = datetime.now()
    try:
        name = task_name_for(entry_id)
    except TaskSchedulerError:
        return None
    return {
        "id": entry_id,
        "config_id": config_id,
        "at": at.replace(second=0, microsecond=0),
        "start_scheduler": bool(raw.get("start_scheduler")),
        "mode": mode,
        "created_at": created,
        "task_name": name,
    }


class StartSchedule:
    """预约启动管理器（进程级单例由 API 层持有）。

    ``store`` / ``task_scheduler`` 为 None 时退化为纯内存（单测/旧行为）。
    """

    def __init__(self, fire: Optional[Callable[[dict], None]] = None,
                 *, now_fn: Callable[[], datetime] | None = None,
                 check_interval: float = CHECK_INTERVAL,
                 store=None, task_scheduler=None):
        self._lock = threading.RLock()
        self._checking_due = False
        self._entries: dict[str, dict] = {}
        self._fire = fire
        self._now = now_fn or datetime.now
        self._check_interval = max(0.2, float(check_interval))
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._store = store
        self._task_scheduler = task_scheduler
        self.logger = logging.getLogger("StartSchedule")

    # ---------------------------------------------------------------- 配置/backing
    def configure(self, fire: Optional[Callable[[dict], None]]) -> None:
        """注入到点执行的业务回调（由 API 层接线，保持 services 不依赖 api）。"""
        self._fire = fire

    def configure_backing(self, *, store=None, task_scheduler=None) -> None:
        """注入配置持久化与任务计划服务（后端启动时调用）。"""
        with self._lock:
            if store is not None:
                self._store = store
            if task_scheduler is not None:
                self._task_scheduler = task_scheduler

    def now(self) -> datetime:
        return self._now()

    # ---------------------------------------------------------------- 持久化
    def _serialized_for_config(self, config_id: str) -> list[dict]:
        items = [e for e in self._entries.values()
                 if e.get("config_id") == config_id]
        items.sort(key=lambda e: (e.get("at") or datetime.min, str(e.get("id") or "")))
        return [serialize_entry(e) for e in items]

    def _persist_config(self, config_id: str) -> None:
        if self._store is None:
            return
        entries = self._serialized_for_config(config_id)
        self._store.save_config(config_id, entries)

    def load_from_store(self) -> int:
        """从各配置加载 ``预约启动``；非法条目跳过并记 WARNING，不阻塞启动。"""
        if self._store is None:
            return 0
        pairs = self._store.load()
        loaded: dict[str, dict] = {}
        for config_id, raw_entries in pairs:
            if not isinstance(raw_entries, list):
                self.logger.warning("配置 %s 的预约启动不是列表，已忽略", config_id)
                continue
            for raw in raw_entries:
                entry = _parse_entry(raw, config_id)
                if entry is None:
                    self.logger.warning(
                        "配置 %s 存在无效预约条目，已跳过：%r", config_id, raw)
                    continue
                if entry["id"] in loaded:
                    self.logger.warning(
                        "预约条目 id 重复（%s），已跳过后续条目（配置 %s）",
                        entry["id"], config_id)
                    continue
                loaded[entry["id"]] = entry
        with self._lock:
            self._entries = loaded
        self.logger.info("已从配置加载 %d 条预约启动", len(loaded))
        return len(loaded)

    # ---------------------------------------------------------------- 增删查
    def _new_id(self) -> str:
        for _ in range(20):
            eid = uuid.uuid4().hex[:12]
            if eid not in self._entries:
                return eid
        raise RuntimeError("无法生成唯一预约 id")

    def add(self, config_id: str, at: datetime,
            *, start_scheduler: bool = False, mode: str = MODE_ONCE) -> dict:
        """登记一条预约；返回条目 dict（含 id/task_name）。

        ``mode``：``once``（默认，触发一次后删除）/ ``daily``（每天该时刻触发，
        触发后自动顺延到次日）。

        顺序：校验 → 注册任务计划（失败直接抛错，不落盘/不入内存）→ 写配置
        （失败回滚内存并删除刚注册的任务）。注册失败绝不产生“假预约”。
        """
        config_id = str(config_id or "").strip()
        if not config_id:
            raise ValueError("缺少配置 id")
        mode = mode if mode in _MODES else MODE_ONCE
        if not isinstance(at, datetime):
            raise ValueError("预约时间格式不正确")
        with self._lock:
            if len(self._entries) >= MAX_ENTRIES:
                raise ValueError(f"预约数量已达上限（{MAX_ENTRIES}），请先取消不用的")
            entry_id = self._new_id()
            entry = {
                "id": entry_id,
                "config_id": config_id,
                "at": at.replace(second=0, microsecond=0),
                "start_scheduler": bool(start_scheduler),
                "mode": mode,
                "created_at": self.now(),
                "task_name": task_name_for(entry_id),
            }
            # 1) 先注册 Windows 任务计划；失败直接报错，配置和内存都不动
            if self._task_scheduler is not None:
                self._task_scheduler.register(entry)
            # 2) 再写配置；写盘失败回滚内存并删除任务
            self._entries[entry_id] = entry
            try:
                self._persist_config(config_id)
            except Exception:
                self._entries.pop(entry_id, None)
                if self._task_scheduler is not None:
                    try:
                        self._task_scheduler.unregister(entry)
                    except Exception as cleanup_error:
                        self.logger.warning(
                            "预约落盘失败后清理任务计划也失败（%s）: %s",
                            entry["task_name"], cleanup_error)
                raise
        self.ensure_worker()
        self.logger.info("已登记预约启动：%s @ %s（%s，同时启动调度器=%s，任务计划=%s）",
                         config_id, entry["at"].strftime(_AT_FMT),
                         "每天" if mode == MODE_DAILY else "仅一次",
                         entry["start_scheduler"], entry["task_name"])
        return dict(entry)

    def cancel(self, entry_id: str) -> bool:
        """取消一条预约：删任务计划（失败报错并保留条目）→ 移内存 → 写配置。"""
        eid = str(entry_id or "").strip()
        if not eid:
            return False
        with self._lock:
            entry = self._entries.get(eid)
            if entry is None:
                return False
            if self._task_scheduler is not None:
                self._task_scheduler.unregister(entry)
            self._entries.pop(eid, None)
            try:
                self._persist_config(entry["config_id"])
            except Exception:
                self._entries[eid] = entry
                if self._task_scheduler is not None:
                    try:
                        self._task_scheduler.register(entry)
                    except Exception as restore_error:
                        self.logger.warning(
                            "取消失败回滚后恢复任务计划失败（%s）: %s",
                            entry["task_name"], restore_error)
                raise
        self.logger.info("已取消预约启动 #%s（%s）", eid, entry["config_id"])
        return True

    def cancel_config(self, config_id: str, *,
                      ignore_task_errors: bool = False) -> int:
        """取消某配置全部预约；配置删除时传 ignore_task_errors=True（删配置优先）。"""
        cid = str(config_id or "")
        if not cid:
            return 0
        with self._lock:
            entries = [e for e in self._entries.values()
                       if e.get("config_id") == cid]
            if not entries:
                return 0
            deleted_tasks: list[dict] = []
            for entry in entries:
                if self._task_scheduler is None:
                    continue
                try:
                    self._task_scheduler.unregister(entry)
                    deleted_tasks.append(entry)
                except Exception as e:
                    if not ignore_task_errors:
                        for done in deleted_tasks:
                            try:
                                self._task_scheduler.register(done)
                            except Exception as restore_error:
                                self.logger.warning(
                                    "批量取消回滚任务计划失败（%s）: %s",
                                    done["task_name"], restore_error)
                        raise
                    self.logger.warning(
                        "删除配置 %s 的任务计划失败（忽略，继续删配置）: %s",
                        cid, e)
            for entry in entries:
                self._entries.pop(entry["id"], None)
            try:
                self._persist_config(cid)
            except Exception as e:
                if ignore_task_errors:
                    self.logger.warning(
                        "删除配置 %s 时清理预约持久化失败（忽略）: %s", cid, e)
                else:
                    for entry in entries:
                        self._entries[entry["id"]] = entry
                    for done in deleted_tasks:
                        try:
                            self._task_scheduler.register(done)
                        except Exception as restore_error:
                            self.logger.warning(
                                "批量取消回滚任务计划失败（%s）: %s",
                                done["task_name"], restore_error)
                    raise
        self.logger.info("已取消配置 %s 的 %d 条预约启动", cid, len(entries))
        return len(entries)

    def list(self) -> list[dict]:
        with self._lock:
            entries = [dict(e) for e in self._entries.values()]
        return sorted(entries, key=lambda e: e["at"])

    def snapshot(self) -> list[dict]:
        """可 JSON 化的列表（时间转字符串，供接口/日志展示）。"""
        result = []
        for entry in self.list():
            item = dict(entry)
            item["at"] = entry["at"].strftime(_AT_FMT)
            item["created_at"] = entry["created_at"].strftime(_CREATED_FMT)
            item["mode"] = entry.get("mode", MODE_ONCE)
            item["task_name"] = str(
                entry.get("task_name") or task_name_for(entry.get("id")))
            item["in_seconds"] = max(
                0, int((entry["at"] - self.now()).total_seconds()))
            result.append(item)
        return result

    def describe_tasks(self, entries: list[dict] | None = None) -> dict[str, dict]:
        """实时任务计划状态；无任务服务/查询异常时返回带 error 的状态。"""
        if self._task_scheduler is None:
            return {}
        items = list(entries) if entries is not None else self.list()
        try:
            return self._task_scheduler.describe(items)
        except Exception as e:
            self.logger.warning("查询预约任务计划状态失败: %s", e)
            return {
                str(entry.get("id") or ""): {
                    "name": entry.get("task_name", ""),
                    "registered": None,
                    "error": str(e),
                } for entry in items
            }

    def reconcile_tasks(self) -> dict:
        """启动后对账任务计划（持锁，避免与 add/cancel/到点触发竞态）。

        仅在后台线程调用；真实任务计划查询/创建可能耗时几百毫秒，但会阻塞
        同一时刻的预约增删与 check_due，属启动期一次性开销。
        """
        if self._task_scheduler is None:
            return {"created": [], "deleted": [], "errors": []}
        with self._lock:
            entries = [dict(e) for e in self._entries.values()]
            return self._task_scheduler.reconcile(entries)

    # ---------------------------------------------------------------- 到点检查
    def check_due(self) -> list[dict]:
        """逐条提交后再启动。写盘失败的配置保留原预约，下轮重试。"""
        # 单独限制检查重入，保持启动链串行，但允许用户同时增删预约。
        now = self.now()
        with self._lock:
            if self._checking_due:
                return []
            candidates = [entry for entry in self.list() if entry["at"] <= now]
            if not candidates:
                return []
            self._checking_due = True
        try:
            return self._dispatch_due(candidates, now)
        finally:
            with self._lock:
                self._checking_due = False

    def _dispatch_due(self, candidates: list[dict], now: datetime) -> list[dict]:
        due: list[dict] = []
        failed_configs: set[str] = set()
        # list() 返回按时刻排序的副本。启动链可能耗时数十秒，不能提前
        # 消耗后续预约，也不能在等待启动链期间持有增删预约用的锁。
        for entry in candidates:
            cid, eid = entry["config_id"], entry["id"]
            with self._lock:
                if self._stop_event.is_set():
                    break
                if cid in failed_configs or self._entries.get(eid) != entry:
                    # 前一条执行期间已取消，或已由另一轮检查移除/顺延。
                    continue
                if entry.get("mode") == MODE_DAILY:
                    # 每天定时：触发后顺延到下一个未来日期（电脑睡眠跨过多天也只补一次）
                    next_at = entry["at"] + timedelta(days=1)
                    while next_at <= now:
                        next_at += timedelta(days=1)
                    self._entries[eid] = dict(entry, at=next_at)
                else:
                    del self._entries[eid]
                try:
                    self._persist_config(cid)
                except Exception as e:
                    # 磁盘仍保留本次预约，不能执行或注销，否则重启会重复补跑。
                    self._entries[eid] = entry
                    failed_configs.add(cid)
                    self.logger.error(
                        "预约启动写回配置失败（%s），保留预约并稍后重试: %s", cid, e)
                    continue
            due.append(entry)
            self.logger.info("预约启动到点：%s（%s，任务计划=%s）",
                             entry["config_id"],
                             entry["at"].strftime("%H:%M"),
                             entry.get("task_name", ""))
            fire = self._fire
            if fire is None:
                self.logger.warning("预约启动没有注册执行回调，跳过 %s", entry["config_id"])
            else:
                try:
                    fire(dict(entry))
                except Exception as e:             # 单条失败不影响其它预约
                    self.logger.error("预约启动执行失败（%s）: %s", entry["config_id"], e,
                                      exc_info=True)
            # once：任务计划已触发/作废，触发后删除；daily 保持每日任务
            if (entry.get("mode") != MODE_DAILY
                    and self._task_scheduler is not None):
                try:
                    self._task_scheduler.unregister(entry)
                except Exception as e:
                    self.logger.warning(
                        "一次性预约触发后删除任务计划失败（%s，启动对账会清理）: %s",
                        entry.get("task_name", ""), e)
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

    def start(self) -> None:
        """启动后台检查线程（后端启动加载持久化预约后调用）。"""
        self.ensure_worker()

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


#: 进程级单例（API 层在导入时注入 fire 回调；后端启动时注入持久化/任务计划）
start_schedule = StartSchedule()


__all__ = [
    "CHECK_INTERVAL", "DAY_AUTO", "DAY_TODAY", "DAY_TOMORROW", "MAX_ENTRIES",
    "MODE_ONCE", "MODE_DAILY", "SCHEDULE_FIELD", "ENTRY_FIELDS",
    "StartSchedule", "parse_time", "resolve_at", "serialize_entry",
    "start_schedule",
]
