# -*- coding: utf-8 -*-
"""临时预设运行器（任务预设队列：条目计划、顺序执行、实时编辑、进度重置）

2026-12-16 预设队列改造：
- 执行来源只有每份临时配置的 ``任务预设队列``（任务名列表，允许重复）；
  ``是否启用`` / ``任务执行顺序`` / 优先级 / ``下次执行时间`` 均不参与预设执行。
- 启动时把保存队列展开为运行时**条目计划**：每个条目代表一次执行，
  状态为 ``waiting / running / done / failed / skipped``。重复任务名靠位置区分，
  任务对象仍按任务名复用（TaskQueue/状态存储路径不变）。
- 失败按任务名本轮关闭：当前条目记 ``failed``；后续同名条目在轮到它们时记
  ``skipped`` 并跳过；保存队列不变，下一轮启动重新完整执行（失败/跳过项重试）。
- 运行中允许编辑**未执行段**：已处理/失败/跳过 + 当前执行条目前缀固定，
  只替换 waiting 后缀；当前任务不打断。队列前缀不一致时拒绝（API 返回 409）。
- 预设不写 ``下次执行时间``；停止时仅重置执行进度（警告不重试）。
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Any, List, Optional

ENTRY_WAITING = "waiting"
ENTRY_RUNNING = "running"
ENTRY_DONE = "done"
ENTRY_FAILED = "failed"
ENTRY_SKIPPED = "skipped"


def _new_entry(index: int, name: str) -> dict:
    return {
        "index": int(index),
        "name": str(name),
        "status": ENTRY_WAITING,
        "error": "",
        "label": "",
    }


class PresetRunner:
    """临时预设的执行计划 / 待执行队列 / 实时编辑 / 进度状态"""

    def __init__(self, service: Any):
        self.service = service
        self._lock = threading.RLock()
        # 是否已由 init_pending 初始化过本轮计划（用于判断运行中编辑能否校验前缀）
        self.initialized = False
        # 运行时条目计划（含已执行/失败/跳过/当前/等待）
        self.entries: List[dict] = []
        # 本轮启动时的保存队列（实时编辑后与配置保持一致）
        self.saved_queue: List[str] = []
        # 本轮已失败关闭的任务名（后续同名条目跳过）
        self.failed_names: set[str] = set()
        # 本次预设的任务总数（通知文案用）
        self.preset_total = 0
        # 兼容旧属性：已执行完的任务数（账号配置通知判定/既有测试读取）
        self.completed_count = 0

    @property
    def logger(self) -> logging.Logger:
        return self.service.logger

    @property
    def config(self):
        return getattr(self.service, "config", None)

    # ---------------------------------------------------------------- 兼容属性
    @property
    def pending_tasks(self) -> List[str]:
        """兼容旧读写点：等待执行的任务名（按计划顺序，含重复项）。"""
        with self._lock:
            return [entry["name"] for entry in self.entries
                    if entry["status"] == ENTRY_WAITING]

    @pending_tasks.setter
    def pending_tasks(self, value: List[str]) -> None:
        """既有测试桩会直接设置待执行列表以构造场景：重建为全 waiting 计划。"""
        names = [str(name) for name in (value or [])]
        with self._lock:
            self.saved_queue = list(names)
            self.entries = [_new_entry(index, name)
                            for index, name in enumerate(names)]
            self.failed_names = set()
            self.initialized = True
            self.preset_total = len(names)
            self.completed_count = 0

    # ---------------------------------------------------------------- 生命周期
    def reset_counters(self) -> None:
        """调度器启动时清零计数（原 `start()` 中的两行赋值）。"""
        with self._lock:
            self.completed_count = 0
            self.preset_total = 0

    def init_pending(self) -> None:
        """读取保存的「任务预设队列」生成条目计划。

        不看 `是否启用`、不再按 `任务执行顺序`/优先级补全；队列原样展开（含重复项）。
        """
        raw = self.config.get_config("任务预设队列", []) or []
        if not isinstance(raw, (list, tuple)):
            raw = []
        queue = [str(name) for name in raw if isinstance(name, str) and name]
        with self._lock:
            self.saved_queue = list(queue)
            self.entries = [_new_entry(index, name)
                            for index, name in enumerate(queue)]
            self.failed_names = set()
            self.initialized = True
            self.preset_total = len(queue)
            self.completed_count = 0
        self.logger.info(
            f"预设待执行队列（按顺序，共 {len(queue)} 项）: "
            f"{' -> '.join(queue) or '空'}")

    def has_pending(self) -> bool:
        with self._lock:
            return any(entry["status"] == ENTRY_WAITING
                       for entry in self.entries)

    def next_waiting_entry(self) -> Optional[dict]:
        """取最靠前的等待条目（不改变状态，由调用方 mark_running/mark_*）。"""
        with self._lock:
            for entry in self.entries:
                if entry["status"] == ENTRY_WAITING:
                    return entry
            return None

    def current_entry(self) -> Optional[dict]:
        with self._lock:
            for entry in self.entries:
                if entry["status"] == ENTRY_RUNNING:
                    return entry
            return None

    def is_name_failed(self, task_name: str) -> bool:
        with self._lock:
            return str(task_name) in self.failed_names

    def mark_running(self, entry: dict) -> None:
        with self._lock:
            entry["status"] = ENTRY_RUNNING
            entry["error"] = ""
            entry["label"] = ""
            self.logger.info(
                f"[预设队列 {entry['index'] + 1}/{len(self.entries)}] "
                f"开始执行: {entry['name']}")

    def mark_skipped(self, entry: dict, reason: str = "") -> None:
        with self._lock:
            entry["status"] = ENTRY_SKIPPED
            entry["error"] = str(reason or "")
            self.logger.info(
                f"[预设队列 {entry['index'] + 1}/{len(self.entries)}] "
                f"跳过同名已关闭任务 {entry['name']}: {reason or '本轮已失败'}")

    def mark_failed(self, entry: dict, error: str = "",
                    label: str = "") -> None:
        """标记条目失败并把任务名加入本轮关闭集合（后续同名条目跳过）。"""
        with self._lock:
            entry["status"] = ENTRY_FAILED
            entry["error"] = str(error or "")
            entry["label"] = str(label or "")
            self.failed_names.add(entry["name"])
            self.logger.warning(
                f"[预设队列 {entry['index'] + 1}/{len(self.entries)}] "
                f"失败关闭: {entry['name']} | {label or '执行失败'} | "
                f"{error or '未知原因'}")

    def on_task_finished(self, task) -> None:
        """任务完成回调统一入口：把 current running 条目落为 done/failed。"""
        failure = getattr(task, "last_failure", None)
        status = getattr(task, "status", None)
        failed = (bool(failure)
                  or bool(getattr(task, "failed", False))
                  or str(getattr(status, "name", status)) == "FAILED")
        with self._lock:
            entry = next((item for item in self.entries
                          if item["status"] == ENTRY_RUNNING), None)
            if entry is None:
                self.logger.warning(
                    f"任务 {getattr(task, 'task_name', '?')} 完成但预设队列没有执行中的条目")
                return
            name = entry["name"]
            if failed:
                error = ""
                label = ""
                if isinstance(failure, dict):
                    error = str(failure.get("reason", "") or "")
                    label = str(failure.get("label", "") or "")
                elif failure:
                    error = str(failure)
                entry["status"] = ENTRY_FAILED
                entry["error"] = error or "任务执行失败"
                entry["label"] = label
                self.failed_names.add(name)
            else:
                entry["status"] = ENTRY_DONE
                entry["error"] = ""
                entry["label"] = ""

    # ---------------------------------------------------------------- 运行中实时编辑
    def apply_queue(self, names: List[str]):
        """运行中替换未执行段（waiting 后缀），更新保存队列（单次写当前配置）。

        返回 ``(status, detail)``：
        - ``("ok", "")``：已更新运行时计划并保存配置；
        - ``("conflict", "")``：新队列的已执行前缀/当前项与运行时计划不一致；
        - ``("not_initialized", "")``：本轮计划尚未初始化，调用方只保存配置；
        - ``("save_failed", "")``：写盘失败，内存/队列已回滚。
        """
        new_names = [str(name) for name in (names or [])]
        with self._lock:
            if not self.initialized:
                return "not_initialized", ""
            split = 0
            while split < len(self.entries) and \
                    self.entries[split]["status"] != ENTRY_WAITING:
                split += 1
            # 正常计划中已处理/当前项全部位于 waiting 之前；防御异常顺序
            prefix = self.entries[:split]
            suffix_entries = self.entries[split:]
            if any(entry["status"] != ENTRY_WAITING for entry in suffix_entries):
                # 计划顺序异常（不应发生）：保守拒绝实时编辑，避免错乱
                return "conflict", ""
            prefix_names = [entry["name"] for entry in prefix]
            if list(new_names[:len(prefix_names)]) != prefix_names:
                return "conflict", ""
            old_queue = list(self.config.get_config("任务预设队列", []) or [])
            self.config.setting_dics["任务预设队列"] = list(new_names)
            if not self.config.save_config_to_file():
                self.config.setting_dics["任务预设队列"] = old_queue
                self.logger.error("保存任务预设队列失败，已回滚内存队列")
                return "save_failed", ""
            pending = [_new_entry(len(prefix) + offset, name)
                       for offset, name in enumerate(new_names[len(prefix):])]
            for index, entry in enumerate(prefix):
                entry["index"] = index
            self.entries = prefix + pending
            self.saved_queue = list(new_names)
            self.preset_total = len(self.entries)
            self.logger.info(
                "运行中更新预设队列（未执行段）: 已处理/当前 %d 项 + 待执行 %d 项",
                len(prefix), len(pending))
            return "ok", ""

    # ---------------------------------------------------------------- 进度/快照
    def progress(self) -> dict:
        with self._lock:
            entries = list(self.entries)
            done = sum(1 for entry in entries
                       if entry["status"] == ENTRY_DONE)
            failed = sum(1 for entry in entries
                         if entry["status"] == ENTRY_FAILED)
            skipped = sum(1 for entry in entries
                          if entry["status"] == ENTRY_SKIPPED)
            current_index = -1
            running = False
            for entry in entries:
                if entry["status"] == ENTRY_RUNNING:
                    current_index = int(entry.get("index", 0))
                    running = True
                    break
            waiting = sum(1 for entry in entries
                          if entry["status"] == ENTRY_WAITING)
            return {
                "total": len(entries),
                "completed": done,
                "failed": failed,
                "skipped": skipped,
                "processed": done + failed + skipped,
                "waiting": waiting,
                "current_index": current_index,
                "running": running,
            }

    def snapshot(self) -> dict:
        with self._lock:
            entries = [dict(entry) for entry in self.entries]
            return {
                "entries": entries,
                "progress": self.progress(),
                "saved_queue": list(self.saved_queue),
            }

    # ---------------------------------------------------------------- 停止收尾
    def reset_progress(self) -> None:
        """临时预设运行结束后，将执行进度重置为默认值（不写下次执行时间）。

        失败只记 warning、不重试（用户接受）；进度重置失败不阻塞停止。
        下次执行时间在预设模式从不写入，也不在停止时重置。
        """
        try:
            with open(self.config.default_config_path, "r",
                      encoding="utf-8") as f:
                default_tasks = json.load(f).get("任务", {})
            changed = False
            for task_name, task_info in self.config.tasks.items():
                default_task = default_tasks.get(task_name, {})
                default_prog = default_task.get("执行进度", {})
                cur_prog = task_info.get("执行进度", {})
                if not isinstance(cur_prog, dict):
                    continue
                for key in list(cur_prog.keys()):
                    if key in default_prog and cur_prog[key] != default_prog[key]:
                        cur_prog[key] = default_prog[key]
                        changed = True
            if changed:
                if self.config.save_config_to_file():
                    self.logger.info("预设执行进度已重置为默认值")
                else:
                    self.logger.warning("重置预设执行进度写盘失败（继续停止，不重试）")
        except Exception as e:
            self.logger.warning(f"重置预设执行进度失败: {e}")
