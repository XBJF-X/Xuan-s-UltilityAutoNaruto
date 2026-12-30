"""扫描循环（后台线程 + 一轮扫描的三态推进）

阶段 4.5：从 `SchedulerService`(1335 行) 抽出的第五块职责。

搬走：
- `start_scan_loop`（原 `_start_scan_loop`）：启动后台线程
- `run_loop`（原 `_scan_loop`）：按固定周期（`SCAN_INTERVAL_MS`，1s）循环；
  不再读取已移除的「扫描间隔」配置；致命异常（BaseException）留痕并经
  `service._report_loop_death` 上报后退出
- `report_loop_death`（原 `_report_loop_death`）
- `scan`（原 `scan`）：等待队列(2) → 就绪队列(1) → 执行队列(0) 三态推进 + 抢占 + 空闲通知
- `scan_once`（原 `_scan_once`）：临时预设模式的顺序执行

本类持有 `scanning`（防重入标志）与 `thread`；服务侧以同名 property 暴露
（`_scanning` / `_scan_thread`）。`_lock` 仍由服务持有（`start()` / `stop()` 生命周期用）。

注意：`run_loop` 与 `scan_once` 需要回调服务方法（`service.scan()` /
`service._report_loop_death()` / `service._notify_preset_finished()` 等），
以保持"实例属性替换即可拦截"的既有测试/扩展点（`verify_phase0_hardening.py`
会替换 `sched._report_loop_death`）。
"""
from __future__ import annotations

import logging
import threading
import time
import traceback
from contextlib import nullcontext
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from backend.core.task_state import TaskStatus, task_status as status_of

#: 后台扫描固定周期（毫秒）。原「扫描间隔」配置项属于旧遗留，已从配置/schema/UI 移除；
#: 扫描节奏统一硬编码，不再读取配置（旧 Config JSON 中残留的同名键直接忽略）。
SCAN_INTERVAL_MS = 1000


class ScanLoop:
    """后台扫描循环与单轮扫描"""

    def __init__(self, service: Any):
        self.service = service
        # 防重入标志：`scan()` 正在执行时再次进入直接返回（`activation_manager`
        # 会在任务完成回调里回调 `service.scan()`，靠此标志避免重入）
        self.scanning = False
        # 非阻塞锁替代"if self.scanning"的检查-置位竞态（2026-12 架构审阅 A4）
        self._scan_lock = threading.Lock()
        self.thread = None

    @staticmethod
    def _is_failed(service: Any, task_name: str) -> bool:
        """任务是否失败（TaskRuntimeState 是调度事实源；条幅库仅历史展示）。"""
        try:
            task = service.task_queue.get_task(task_name)
        except Exception:
            task = None
        if task is not None:
            try:
                if status_of(task) is TaskStatus.FAILED:
                    return True
            except Exception:
                pass
        store = getattr(service, "task_failure_store", None)
        if store is None:
            return False
        try:
            return bool(store.is_failed(task_name))
        except Exception:
            return False

    @property
    def logger(self) -> logging.Logger:
        return self.service.logger

    # ---------------- 后台线程 ----------------

    def start_scan_loop(self) -> None:
        """启动后台扫描循环线程"""
        self.thread = threading.Thread(target=self.run_loop, daemon=True)
        self.thread.start()

    def run_loop(self) -> None:
        """后台扫描循环：按固定 `SCAN_INTERVAL_MS` 等待后进入下一轮。

        扫描周期已硬编码，不再读取旧「扫描间隔」配置；致命异常留痕 + 上报 + 停机，
        普通异常只留痕并继续下一轮（保持既有语义）。
        """
        service = self.service
        wait_time = SCAN_INTERVAL_MS / 1000.0
        while service.running:
            try:
                service.scan()
                # 等待下一个扫描周期（用短循环代替 sleep 以支持快速退出）
                deadline = time.time() + wait_time
                while service.running and time.time() < deadline:
                    time.sleep(0.05)
            except Exception:
                self.logger.error("扫描异常:\n%s", traceback.format_exc())
            except BaseException:
                # 非 Exception 的致命异常（BaseException）绝不允许静默终结扫描循环；
                # 经服务方法上报，保持既有 monkeypatch 扩展点有效
                self.logger.error("扫描循环致命异常，调度器转为停止:\n%s",
                                  traceback.format_exc())
                service._report_loop_death("扫描循环")
                return

    def report_loop_death(self, loop_name: str) -> None:
        """后台循环因致命异常退出时置停机并上报，避免"显示运行中却永不干活"。

        状态必须走 SchedulerState 状态机（running/lifecycle 同一份快照），
        并释放 OCR 活跃登记；否则循环死了，GET /status 仍显示 running=True，
        OCR 资源也会永远不回收。
        """
        service = self.service
        error = f"{loop_name}异常退出，调度器已停止"
        try:
            state = getattr(service, "state", None)
            if state is not None and hasattr(state, "fail_runtime"):
                state.fail_runtime(error)
            else:
                # object.__new__ 构造的测试桩：保留旧行为
                service.running = False
            cleanup = getattr(service, "_cleanup_after_runtime_death", None)
            if callable(cleanup):
                cleanup(error)
            store = getattr(service, "task_state_store", None)
            reset = getattr(store, "reset_tasks", None)
            if callable(reset):
                reset()
            note = getattr(service, "_note_ocr_running", None)
            if callable(note):
                note(False)
            push = getattr(service, "_push_snapshot", None)
            if callable(push):
                push()
        except Exception as e:
            self.logger.error("收敛 %s 异常退出状态失败: %s", loop_name, e,
                              exc_info=True)
        self.logger.error("%s 已退出，调度器状态置为停止", loop_name)
        try:
            if service.on_status_change:
                service.on_status_change({
                    "running": False,
                    "status": "error",
                    "task_count": len(service.task_queue),
                    "error": error,
                })
        except Exception as e:
            # 上报失败不能再次抛出（否则异常会吞掉循环死亡的现场）
            self.logger.warning("上报 %s 异常退出失败: %s", loop_name, e)

    # ---------------- 单轮扫描 ----------------

    def scan(self) -> None:
        """改进的扫描方法，避免快速重入（与原版 scan 逻辑一致）"""
        service = self.service
        if not service.running:
            return
        if self.scanning:
            # 兼容既有测试/扩展点：显式置位 scanning 时视为已在扫描
            return
        # 非阻塞锁：多个线程（扫描线程 / 任务完成回调 / activation_manager）
        # 同时进入时只有一个能拿到，旧 `if self.scanning` 存在检查-置位竞态。
        if not self._scan_lock.acquire(blocking=False):
            return
        self.scanning = True
        try:
            # v0.18：框架级错误请求停机 —— 在扫描线程里真正 stop()（stop 会 join
            # 任务线程，不能在任务线程里调）
            take_stop = getattr(service, "_take_framework_stop_request", None)
            stop_reason = take_stop() if callable(take_stop) else ""
            if stop_reason:
                self.logger.warning("收到停止请求，正在停止调度器：%s", stop_reason)
                service.stop(stop_reason)
                return

            # v0.18：卡死恢复进行中 —— 不启动新任务（救援流程正在占用设备）
            if getattr(service, "recovery_in_progress", False):
                return

            if service.run_once:
                self.scan_once()
                return
            now = datetime.now(ZoneInfo("Asia/Shanghai"))
            self.execute(self.plan(now))
        finally:
            self.scanning = False
            self._scan_lock.release()

    # ---------------- 决策与执行分离（阶段 4 收尾） ----------------

    def _should_reschedule_missed_window(self, task, now: datetime) -> bool:
        """到期任务是否已错过可执行窗口（需要警告顺延而非启动）。

        - 立即执行/忽略窗口/预设等跳过窗口校验的任务不拦；
        - 旧测试桩没有 ``probe_execute_window`` 或 ``reschedule_missed_window``
          时保持旧行为，避免影响既有调度路径；
        - 探测异常按旧行为放行并留 debug 痕迹。
        """
        if bool(getattr(task, "force_execute_now", False)):
            return False
        if bool(getattr(task, "ignore_time_window", False)):
            return False
        skip = getattr(task, "_should_skip_window_check", None)
        if callable(skip):
            try:
                if skip():
                    return False
            except Exception:
                pass
        probe = getattr(task, "probe_execute_window", None)
        reschedule = getattr(task, "reschedule_missed_window", None)
        if not callable(probe) or not callable(reschedule):
            return False
        try:
            runnable, _state = probe(now)
        except Exception as e:
            self.logger.debug(
                "任务 %s 窗口预检失败，按旧行为继续启动: %s",
                getattr(task, "task_name", ""), e)
            return False
        return not bool(runnable)

    def plan(self, now: datetime) -> list[tuple]:
        """**只做决策、不改任何状态**，返回本轮要执行的命令列表。

        命令形态（`execute` 依序消费）：
        - `("mark_ready", task)`：等待队列(2) → 就绪队列(1)
        - `("start", task)`：就绪(1) → 执行(0) 并拉起执行线程
        - `("preempt", running_task, next_task)`：抢占正在执行的任务
        - `("notify_idle", now)`：空闲判定与通知

        等价性关键：原实现是"先把到点的等待任务置为就绪，再 `get_tasks_by_status(1)`
        取就绪集合交给 `planner.pick_next`"，因此**本 tick 刚转就绪的任务也会参与本轮挑选**。
        这里用局部 `due_tasks` 模拟这次状态迁移，使 `pick_next` 看到的集合与原实现一致
        （唯一的理论差异：优先级与 create_time 完全相同的两个任务之间的先后，属不可达场景）。
        """
        service = self.service
        commands: list[tuple] = []

        # ---- 1. 等待队列(2) → 就绪队列(1)：先判定，不落状态 ----
        # v0.18：本次运行内因错误关闭的任务直接跳过（内存标记，不写 是否启用）
        due_tasks = []
        for task in service.task_queue.get_tasks_by_status(2):
            if self._is_failed(service, task.task_name):
                continue
            # TaskPlanner 纯逻辑判断：已启用且下次执行时间已到
            if not service.planner.is_due(task, now):
                continue
            # 运行中扫描护栏：任务已到期但当前不在有效可执行窗口（如电脑睡眠
            # 错过周三 21:00~21:30）→ 警告并顺延下一窗口，不启动、不记失败。
            if self._should_reschedule_missed_window(task, now):
                commands.append(("reschedule_missed_window", task, now))
                continue
            due_tasks.append(task)
            commands.append(("mark_ready", task))

        # ---- 2. 就绪队列(1) → 执行(0)：模拟迁移后的就绪集合 ----
        ready_tasks = [task for task in service.task_queue.get_tasks_by_status(1)
                       if getattr(task, "is_activated", False)
                       and not self._is_failed(service, task.task_name)]
        ready_tasks += due_tasks
        # TaskPlanner 选择：优先立即执行标记，否则按优先级取最高
        next_task = service.planner.pick_next(ready_tasks)
        if next_task is not None:
            running_tasks = service.task_queue.get_tasks_by_status(0)
            if not running_tasks:
                # 没有正在执行的任务 → 直接执行。
                # 注意：不在进入执行队列时清除 force_execute_now（"立即执行"）标记，
                # 标记保留到任务完成回调统一清除——使 should_preempt 能识别
                # "立即执行启动"的任务，保护其不被普通任务抢占（见 TaskPlanner）。
                commands.append(("start", next_task))
            else:
                # 有正在执行的任务 → 检查抢占（更高优先级，或被选中的任务带"立即执行"标记）
                running_task = running_tasks[0]
                if service.planner.should_preempt(running_task, next_task):
                    if getattr(running_task, "battle_in_progress", False):
                        # 一场完整对局尚未结算：暂缓自动抢占（下一 tick 再看）。
                        # 用户手动停止/禁用不走这里，仍立即停连点。
                        commands.append(("defer_preempt", running_task, next_task))
                    else:
                        commands.append(("preempt", running_task, next_task))

        # ---- 3. 空闲判定：执行告一段落时通知用户（仅账号配置模式）----
        commands.append(("notify_idle", now))
        return commands

    def _dispatch(self, command: tuple) -> bool:
        """在开关锁内复核计划，返回是否实际启动了任务。仅用于账号模式。"""
        service = self.service
        kind, task = command[0], command[-1]
        expected = TaskStatus.WAITING if kind == "mark_ready" else TaskStatus.READY
        if (status_of(task) is not expected
                or not getattr(task, "is_activated", False)
                or self._is_failed(service, task.task_name)):
            return False
        if kind == "mark_ready":
            if service._update_task_status(task.task_name, TaskStatus.READY):
                self.logger.info(
                    f"[{task.task_name}]-[{task.base_priority}] 进入就绪队列")
            return False
        if kind in ("preempt", "defer_preempt"):
            running_task = command[1]
            if status_of(running_task) is not TaskStatus.RUNNING:
                return False
            # 计划生成后也可能刚进入对局。保留上游的整局保护，下一次扫描再决定。
            if getattr(running_task, "battle_in_progress", False):
                if getattr(running_task, "_preempt_deferred_to", "") != task.task_name:
                    running_task._preempt_deferred_to = task.task_name
                    self.logger.info(
                        "[%s] 当前仍在整场对局中，暂缓被 [%s] 抢占："
                        "先完成当前对局，期间不切换任务",
                        running_task.task_name, task.task_name)
            elif kind == "preempt":
                self.logger.info(
                    f"[{running_task.task_name}] 被 [{task.task_name}] 抢占")
                running_task._preempt_deferred_to = ""
                service.executor.stop_task(running_task)
            return False
        if not service._update_task_status(task.task_name, TaskStatus.RUNNING):
            return False
        self.logger.info(f"[{task.task_name}]-[{task.base_priority}] 进入执行队列")
        mark_active = getattr(service, "_mark_active_again", None)
        if callable(mark_active):
            mark_active()
        # 直到执行器创建本轮取消令牌并启动线程，禁用才可按 RUNNING 请求停止。
        service.executor.start_task(task)
        return True

    def execute(self, commands: list[tuple]) -> None:
        """依序执行计划；锁外通知，避免回调阻塞开关或重复进入调度。"""
        service = self.service
        manager = getattr(service, "activation_manager", None)
        dispatch_lock = getattr(manager, "dispatch_lock", nullcontext())
        for command in commands:
            kind = command[0]

            if kind in ("mark_ready", "start", "preempt", "defer_preempt"):
                with dispatch_lock:
                    started = self._dispatch(command)
                if started:
                    if service.on_task_state_change:
                        service.on_task_state_change({
                            "name": command[1].task_name,
                            "status": 0,
                            "action": "start",
                        })
                    service._push_snapshot()

            elif kind == "notify_idle":
                service._notify_account_idle(command[1])
                # 通知时机（1 小时告一段落）与提前结束判定分离：
                # 后者只看当前自然日是否还有可执行任务。
                finish_check = getattr(service, "_maybe_finish_account_run", None)
                if callable(finish_check):
                    finish_check(command[1])

            elif kind == "reschedule_missed_window":
                task, now = command[1], command[2]
                handler = getattr(service, "_reschedule_missed_window_task", None)
                if callable(handler):
                    handler(task, now)
                else:
                    task.reschedule_missed_window(now)

            else:  # pragma: no cover - 规划器只产出上面几种命令
                raise ValueError(f"未知的扫描命令: {kind!r}")


    def _probe_preset_window(self, task) -> tuple:
        """预设执行前校验任务可执行窗口（返回 runnable, state, error）。

        预设不等待窗口：不在窗口内（未开始/已过期/探测异常）直接记失败并推荐用户
        改用账号配置模式执行。无 probe 的测试替身按可执行处理。
        """
        probe = getattr(task, "probe_execute_window", None)
        if not callable(probe):
            return True, "", ""
        try:
            tz = getattr(task, "tz_info", None) or ZoneInfo("Asia/Shanghai")
            runnable, state = probe(datetime.now(tz))
            return bool(runnable), str(state or ""), ""
        except Exception as e:
            self.logger.warning(
                "探测任务 %s 可执行窗口异常: %s",
                getattr(task, "task_name", "?"), e)
            return False, "探测异常", f"{type(e).__name__}: {e}"

    def scan_once(self) -> None:
        """临时预设模式：严格按「任务预设队列」逐条执行。

        - 队列顺序即执行顺序，允许重复任务名；不看 是否启用/优先级/下次执行时间；
        - 执行前校验任务可执行窗口：窗口外/探测异常记录失败条幅并提示账号配置模式；
        - 失败按任务名本轮关闭（后续同名条目跳过），继续下一项；全部跑完自动停止；
        - 当前任务执行中（或恢复中）不启动下一条。
        """
        service = self.service
        runner = service.preset_runner
        if service.task_queue.get_tasks_by_status(0):
            return  # 当前有任务在执行，等待其结束

        while runner.has_pending():
            entry = runner.next_waiting_entry()
            if entry is None:
                break
            task_name = str(entry.get("name", ""))
            if runner.is_name_failed(task_name):
                runner.mark_skipped(entry, "同名任务本轮已失败关闭")
                service._push_snapshot()
                continue
            task = service.task_queue.get_task(task_name)
            if task is None:
                reason = (f"任务预设队列包含不存在的任务「{task_name}」，"
                          "请从队列移除该条目，或改用账号配置模式执行")
                service.fail_preset_entry(
                    entry, label="任务不存在", reason=reason, kind="preset_missing")
                continue
            if self._is_failed(service, task_name) or bool(getattr(task, "failed", False)):
                runner.mark_skipped(entry, "任务本轮已因错误关闭")
                service._push_snapshot()
                continue

            runnable, state, probe_error = self._probe_preset_window(task)
            if probe_error:
                reason = (f"任务可执行窗口探测失败（{probe_error}），"
                          "为避免无效执行已关闭该任务；请改用账号配置模式执行该任务")
                service.fail_preset_entry(
                    entry, label="窗口校验失败", reason=reason,
                    kind="preset_window", detail=state)
                continue
            if not runnable:
                schedule_desc = str(getattr(task, "schedule_description", "") or "")
                schedule_part = f"，排期：{schedule_desc}" if schedule_desc else ""
                reason = (f"当前不在可执行窗口（{state}{schedule_part}）。"
                          "任务预设不会等待窗口或跳过窗口执行，"
                          "请改用账号配置模式执行该任务")
                service.fail_preset_entry(
                    entry, label="不在可执行窗口", reason=reason,
                    kind="preset_window", detail=state)
                continue

            # 窗口校验通过后进入执行；运行中忽略窗口 DDL，避免预设内被时间打断
            task.ignore_time_window = True
            runner.mark_running(entry)
            if status_of(task) is TaskStatus.WAITING:
                service._update_task_status(task_name, 1)
            if status_of(task) is TaskStatus.READY:
                service._update_task_status(task_name, 0)
                task.force_execute_now = False  # 预设顺序执行，无需立即执行标记
                mark_active = getattr(service, "_mark_active_again", None)
                if callable(mark_active):
                    mark_active()
                total = len(getattr(runner, "entries", []) or [])
                self.logger.info(
                    f"[预设顺序执行] 开始任务: {task_name} "
                    f"({int(entry.get('index', 0)) + 1}/{total or '?'})")
                if service.on_task_state_change:
                    service.on_task_state_change({
                        "name": task_name,
                        "status": 0,
                        "action": "start",
                    })
                service.executor.start_task(task)
                service._push_snapshot()
                return
            # 状态异常（非法状态导致无法启动）：跳过该条目，继续下一个
            self.logger.warning(
                "预设条目 %s 状态异常(%s)，跳过继续", task_name, status_of(task))
            runner.mark_skipped(entry, f"任务状态异常（{status_of(task)}）")
            service._push_snapshot()

        if service.task_queue.get_tasks_by_status(0):
            return
        # 待执行队列耗尽 → 通知用户后自动关闭调度器
        if service.running:
            self.logger.info("预设任务全部执行完毕，自动关闭调度器")
            service._notify_preset_finished()
            threading.Thread(target=service.stop,
                             kwargs={"reason": "预设任务全部执行完毕"},
                             daemon=True).start()
