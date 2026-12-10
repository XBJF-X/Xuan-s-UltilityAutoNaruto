# -*- coding: utf-8 -*-
"""模拟器运行时状态（恢复链状态机使用）。

恢复流程不按固定秒数判断，而是查询可观测状态：
- 实例进程/窗口是否存在；
- 系统是否启动完成（LD 用 `ldconsole list2` 的 sysboot，MuMu/adb 用 boot_completed）；
- 截图/控制是否可用（由 Device 层另行判断）。

本模块只定义状态，不包含等待/超时。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EmulatorRuntimeState:
    supported: bool = False       # 后端是否支持精确状态查询
    present: bool = False         # 实例进程/窗口是否存在
    booted: bool = False          # 系统是否启动完成
    window_ready: bool = False    # 顶层窗口/PID 是否有效
    adb_state: str = "unknown"    # device / offline / missing / unknown
    detail: str = ""

    @property
    def ready(self) -> bool:
        return bool(self.present and self.booted and self.window_ready)


__all__ = ["EmulatorRuntimeState"]
