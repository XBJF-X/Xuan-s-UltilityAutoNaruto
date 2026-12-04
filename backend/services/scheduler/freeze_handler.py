"""卡死告警的调度器侧入口（v0.18）：把监视器事件转交恢复流程。

职责极薄：监视器在**自己的检测线程**里调用 `on_watchdog_freeze`，这里立刻转独立线程
处理（避免阻塞检测循环），真正的"脱困 → 重启游戏 → 启停模拟器 → 通知"在
`services/scheduler/recovery.py::RecoveryController` 里。

为什么不在任务线程里自救（v0.17 的做法）：任务已经被判定卡死，让它继续操作设备会和
救援动作抢同一个 Operationer/Device；而且"自救成功"过去只看动作是否执行、不看画面
是否真的恢复，容易假成功。v0.18 统一由调度器在停止任务后接管设备。
"""
from __future__ import annotations

import logging
import threading
import traceback
from typing import Any


class FreezeIncidentHandler:
    """超时监视器卡死事件 → 恢复流程"""

    def __init__(self, service: Any):
        self.service = service

    @property
    def logger(self) -> logging.Logger:
        return self.service.logger

    @property
    def watchdog(self):
        return getattr(self.service, "watchdog", None)

    # ---------------- 入口 ----------------

    def on_watchdog_freeze(self, event) -> None:
        """超时监视器告警回调（在监视器线程中触发，转独立线程处理避免阻塞检测）。"""
        threading.Thread(target=self.process_freeze_event,
                         args=(event,),
                         daemon=True).start()

    def process_freeze_event(self, event) -> None:
        """处理一次卡死/无法识别事件（独立线程；恢复流程内部负责收尾）。"""
        try:
            controller = self.service.recovery_controller
            controller.handle(event)
        except Exception as e:
            # 恢复入口异常：记录后仍要解除监视器挂起，避免永久不再告警
            self.logger.error("卡死事件处理入口异常: %s\n%s", e, traceback.format_exc())
            watchdog = self.watchdog
            if watchdog is not None:
                try:
                    watchdog.notify_recovery_done(event.level)
                except Exception as inner:
                    self.logger.warning("解除监视器挂起失败: %s", inner)


__all__ = ["FreezeIncidentHandler"]
