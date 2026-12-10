# -*- coding: utf-8 -*-
"""运行结束后的可选动作：无 / 关闭模拟器 / 关闭程序 / 关机（用户 2026-12-09 反馈 8）。

## 什么时候算"运行结束"

复用已有的两个通知判定（`IdleNotifier`），避免再来一套口径：

* **预设模式**（`run_once`）：勾选的任务全部执行完毕 → `notify_preset_finished`；
* **账号配置模式**：执行队列/就绪队列为空、且 1 小时内没有排期 → `notify_account_idle`。

## 行为（`[助手设置] 运行结束后行为`）

| 值 | 行为 |
|---|---|
| `none` | 不执行（默认） |
| `close_emulator` | 停调度器 → 关模拟器 |
| `close_program` | 停调度器 → 退出助手 |
| `shutdown` | 停调度器 → flush 日志 → Windows 关机 |

旧版 `运行结束自动关闭模拟器/程序` 仅用于迁移，不再由新界面显示。
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
from typing import Any, Callable

BEHAVIOR_NONE = "none"
BEHAVIOR_CLOSE_EMULATOR = "close_emulator"
BEHAVIOR_CLOSE_PROGRAM = "close_program"
BEHAVIOR_SHUTDOWN = "shutdown"
BEHAVIORS = {
    BEHAVIOR_NONE: "无",
    BEHAVIOR_CLOSE_EMULATOR: "关闭模拟器",
    BEHAVIOR_CLOSE_PROGRAM: "关闭程序",
    BEHAVIOR_SHUTDOWN: "关机",
}


class FinishActions:
    """运行结束后的动作执行器（协作对象，由 SchedulerService 懒加载持有）。"""

    def __init__(self, service: Any,
                 shutdown_fn: Callable[[], bool] | None = None):
        self.service = service
        self.shutdown_fn = shutdown_fn or self._default_shutdown
        # 可替换的线程工厂（测试里换成同步执行，避免真的起线程等 30 秒）
        self._thread_factory = self._default_thread_factory

    @staticmethod
    def _default_thread_factory(target) -> threading.Thread:
        thread = threading.Thread(target=target, name="run-finished-actions", daemon=True)
        thread.start()
        return thread

    @property
    def logger(self) -> logging.Logger:
        return self.service.logger

    # ---------------------------------------------------------------- 配置
    @staticmethod
    def behavior() -> str:
        """读取新枚举；新键缺失时从旧两个布尔迁移。读取失败按 none。"""
        try:
            from backend.services.settings_service import SettingsService

            settings = SettingsService()
            raw = str(settings.get("助手设置", "运行结束后行为", "") or "").strip().lower()
            # 只有用户 setting.ini 显式写了新键才直接采用；否则（DefaultSetting 合并出的
            # 默认 none）继续检查旧布尔并迁移。
            if raw in BEHAVIORS and settings.has_user_option("助手设置", "运行结束后行为"):
                return raw
            # 迁移旧版：关闭程序优先于关闭模拟器（旧版两者都开时先退出程序）
            if settings.getboolean("助手设置", "运行结束自动关闭程序", default=False):
                logging.getLogger("FinishActions").info(
                    "旧设置「运行结束自动关闭程序」→ 运行结束后行为=close_program")
                return BEHAVIOR_CLOSE_PROGRAM
            if settings.getboolean("助手设置", "运行结束自动关闭模拟器", default=False):
                logging.getLogger("FinishActions").info(
                    "旧设置「运行结束自动关闭模拟器」→ 运行结束后行为=close_emulator")
                return BEHAVIOR_CLOSE_EMULATOR
            return raw if raw in BEHAVIORS else BEHAVIOR_NONE
        except Exception as e:
            logging.getLogger("FinishActions").warning(
                f"读取运行结束后行为失败，按不执行处理: {e}")
            return BEHAVIOR_NONE

    @classmethod
    def flags(cls) -> tuple[bool, bool]:
        """兼容旧调用：返回 (关模拟器, 关程序)。新代码用 behavior()。"""
        behavior = cls.behavior()
        return (behavior == BEHAVIOR_CLOSE_EMULATOR,
                behavior == BEHAVIOR_CLOSE_PROGRAM)

    # ---------------------------------------------------------------- 入口
    def after_run_finished(self, reason: str) -> bool:
        """运行结束：按行为执行动作。返回是否真的做了动作（便于测试/日志）。"""
        behavior = self.behavior()
        if behavior == BEHAVIOR_NONE:
            return False
        self.logger.info("运行结束（%s）：行为=%s", reason, BEHAVIORS.get(behavior, behavior))
        # 停稳/关模拟器/关机可能耗时数秒，放到后台线程；本函数立即返回
        self._thread_factory(lambda: self._run(reason, behavior))
        return True

    # ---------------------------------------------------------------- 执行
    def _run(self, reason: str, behavior: str) -> None:
        try:
            self.service.request_stop(reason)
            if not self._wait_stopped():
                # 停止失败/异常时不执行关模拟器/退出/关机等破坏性动作：
                # 设备可能仍在释放、日志可能还没 flush，继续动作会和 stop() 竞争。
                self.logger.error(
                    "调度器停止未正常完成，已取消运行结束动作（%s）", reason)
                return
            if behavior == BEHAVIOR_CLOSE_EMULATOR:
                self._close_emulator(reason)
            elif behavior == BEHAVIOR_CLOSE_PROGRAM:
                self.service.request_exit(reason)
                self.logger.info("已请求退出程序（%s）：前端收到状态后会自动关闭", reason)
            elif behavior == BEHAVIOR_SHUTDOWN:
                self._flush_logs()
                if self.shutdown_fn():
                    self.logger.warning("运行结束（%s）：已发起 Windows 关机", reason)
                else:
                    self.logger.error("运行结束（%s）：关机命令执行失败", reason)
        except Exception as e:                     # 后台线程顶层兜底：绝不静默
            self.logger.error("运行结束自动动作异常（%s）: %s", reason, e, exc_info=True)

    def _wait_stopped(self) -> bool:
        """等待调度器真正收尾（不是只看 running/固定 30s）。

        正式 API 是 ``SchedulerService.wait_stop_done()``：它由 stop() 在设备/
        控制/截图释放、残留触点清理完成后 set 事件。没有该 API 的旧测试桩/旧实例
        只做一次安全判断：仍 running 就拒绝执行破坏性动作。
        """
        try:
            wait_done = getattr(self.service, "wait_stop_done", None)
            if callable(wait_done):
                ok = bool(wait_done())
                if ok:
                    self.logger.debug("调度器已真正停止，继续执行运行结束动作")
                return ok
            return not bool(getattr(self.service, "running", False))
        except Exception as e:
            self.logger.error("等待调度器停止失败: %s", e)
            return False

    def _close_emulator(self, reason: str) -> bool:
        device = getattr(self.service, "device", None)
        if device is None:
            self.logger.warning("运行结束自动关闭模拟器：设备未初始化，跳过")
            return False
        try:
            ok = bool(device.stop_emulator())
        except Exception as e:
            self.logger.warning("运行结束自动关闭模拟器失败: %s", e)
            return False
        if ok:
            self.logger.info("运行结束自动关闭模拟器：已发送关闭命令（%s）", reason)
        else:
            self.logger.warning("运行结束自动关闭模拟器：模拟器未响应关闭命令（%s）", reason)
        return ok

    def _flush_logs(self) -> None:
        try:
            from backend.log_setup import flush_all_handlers
            flush_all_handlers()
        except Exception as e:
            self.logger.warning("关机前 flush 日志失败（继续关机）: %s", e)

    def _default_shutdown(self) -> bool:
        """Windows 关机；其它平台返回 False（不静默执行危险动作）。"""
        if os.name != "nt":
            self.logger.error("当前平台不支持自动关机（仅 Windows）")
            return False
        try:
            subprocess.run(["shutdown", "/s", "/t", "0"], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception as e:
            self.logger.error("执行关机命令失败: %s", e)
            return False


__all__ = ["FinishActions", "BEHAVIOR_NONE", "BEHAVIOR_CLOSE_EMULATOR",
           "BEHAVIOR_CLOSE_PROGRAM", "BEHAVIOR_SHUTDOWN", "BEHAVIORS"]
