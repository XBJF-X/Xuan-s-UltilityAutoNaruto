# -*- coding: utf-8 -*-
"""运行结束后的可选动作：自动关闭模拟器 / 自动退出程序（Todo B5，统一待办 T1）。

## 什么时候算"运行结束"

复用已有的两个通知判定（`IdleNotifier`），避免再来一套口径：

* **预设模式**（`run_once`）：勾选的任务全部执行完毕 → `notify_preset_finished`；
* **账号配置模式**：执行队列/就绪队列为空、且 1 小时内没有排期 → `notify_account_idle`。

> 注意：账号配置模式的"告一段落"是**可以重复发生**的（第二天又会跑）。所以本模块
> 只在**通知真正发出的那一次**执行动作（由 `IdleNotifier` 返回是否通知来判定），
> 不会在每次扫描时空转。

## 两个开关（`[助手设置]`，默认都关）

| 键 | 行为 |
|---|---|
| `运行结束自动关闭模拟器` | 运行结束后调 `Device.stop_emulator()`（按配置的模拟器类型走 MuMu/雷电控制台） |
| `运行结束自动关闭程序` | 先请求停止调度器（非阻塞），等它停稳后把 `exit_requested` 写进状态快照 → 前端退出 → launcher 清理后端与 adb |

顺序：**先停调度器 → 再关模拟器 → 最后让前端退出**。反过来（先关模拟器）会让
仍在跑的任务全部报错。等待停稳放在后台线程里，绝不阻塞扫描线程。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

#: 等调度器完全停止的上限（秒）：超过就照常关模拟器/退出，不等了
STOP_WAIT_TIMEOUT = 30.0
#: 轮询调度器是否已停的间隔
STOP_POLL_INTERVAL = 0.2


class FinishActions:
    """运行结束后的动作执行器（协作对象，由 SchedulerService 懒加载持有）。"""

    def __init__(self, service: Any):
        self.service = service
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
    def flags() -> tuple[bool, bool]:
        """读 `[助手设置]` 的两个开关：(关模拟器, 关程序)。读取失败按"都关"。"""
        try:
            from backend.services.settings_service import SettingsService

            settings = SettingsService()
            return (settings.getboolean("助手设置", "运行结束自动关闭模拟器", default=False),
                    settings.getboolean("助手设置", "运行结束自动关闭程序", default=False))
        except Exception as e:
            logging.getLogger("FinishActions").warning(
                f"读取运行结束自动关闭配置失败，按都不执行处理: {e}")
            return False, False

    # ---------------------------------------------------------------- 入口
    def after_run_finished(self, reason: str) -> bool:
        """运行结束：按开关执行动作。返回是否真的做了动作（便于测试/日志）。"""
        close_emulator, close_app = self.flags()
        if not close_emulator and not close_app:
            return False
        self.logger.info(
            "运行结束（%s）：自动动作 =%s%s",
            reason,
            " 关闭模拟器" if close_emulator else "",
            " 退出程序" if close_app else "",
        )
        # 停稳/关模拟器可能耗时数秒，放到后台线程；本函数立即返回
        self._thread_factory(
            lambda: self._run(reason, close_emulator, close_app))
        return True

    # ---------------------------------------------------------------- 执行
    def _run(self, reason: str, close_emulator: bool, close_app: bool) -> None:
        try:
            if close_app:
                # 非阻塞：扫描线程会消费这个请求并真正 stop()
                self.service.request_stop(reason)
                self._wait_stopped()
            if close_emulator:
                self._close_emulator(reason)
            if close_app:
                self.service.request_exit(reason)
                self.logger.info("已请求退出程序（%s）：前端收到状态后会自动关闭", reason)
        except Exception as e:                     # 后台线程顶层兜底：绝不静默
            self.logger.error("运行结束自动动作异常（%s）: %s", reason, e, exc_info=True)

    def _wait_stopped(self) -> None:
        try:
            running = getattr(self.service, "running", False)
            if not running:
                return
        except Exception:
            return
        deadline = time.monotonic() + STOP_WAIT_TIMEOUT
        while time.monotonic() < deadline:
            try:
                if not getattr(self.service, "running", False):
                    self.logger.debug("调度器已停止，继续执行运行结束动作")
                    return
            except Exception:
                return
            time.sleep(STOP_POLL_INTERVAL)
        self.logger.warning("等待调度器停止超时（%.0fs），继续执行运行结束动作",
                            STOP_WAIT_TIMEOUT)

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


__all__ = ["FinishActions", "STOP_WAIT_TIMEOUT", "STOP_POLL_INTERVAL"]
