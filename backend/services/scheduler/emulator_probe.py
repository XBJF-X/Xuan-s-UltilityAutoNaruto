# -*- coding: utf-8 -*-
"""模拟器能力探测（2026-12 重构批次 B）。

恢复状态机原来在三处重复写：

    state = device.emulator_state()
    if state.supported: 用精确状态
    else: 用截图/device_ready_for_use 回退

本类把“能力判断 + 回退”收口到一处，状态机只问 ``present()/booted()``。
后端支持精确状态时绝不使用截图回退；不支持时才使用明确的一次性回退。
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from backend.core.legacy.Screen.emulator_state import EmulatorRuntimeState


class EmulatorProbe:
    """按后端能力探测模拟器进程/启动状态（无服务回指）。"""

    def __init__(self, device: Any,
                 logger: Optional[logging.Logger] = None) -> None:
        self.device = device
        self.logger = logger or logging.getLogger("EmulatorProbe")

    # ---------------------------------------------------------------- 能力
    def runtime_state(self) -> Optional[EmulatorRuntimeState]:
        """查询精确状态；后端不可用/异常返回 None。"""
        if self.device is None:
            return None
        try:
            state = self.device.emulator_state()
        except Exception as e:
            self.logger.debug("查询模拟器状态失败: %s", e)
            return None
        return state if isinstance(state, EmulatorRuntimeState) else None

    def exact_state_supported(self) -> bool:
        state = self.runtime_state()
        return bool(state is not None and state.supported)

    def describe(self) -> str:
        state = self.runtime_state()
        if state is None:
            return "无法查询模拟器状态"
        if not state.supported:
            return f"后端不支持精确状态（{state.detail or 'fallback'}）"
        return (f"present={state.present} booted={state.booted} "
                f"window_ready={state.window_ready}")

    # ---------------------------------------------------------------- 状态
    def present(self) -> bool:
        """实例进程/窗口是否存在。"""
        state = self.runtime_state()
        if state is not None and state.supported:
            return bool(state.present)
        # 回退：不支持精确状态时，以“能否取到新帧”作为进程存在证据。
        return self._screen_available()

    def booted(self) -> bool:
        """系统是否启动到可操作程度（boot + 窗口/连接可用）。"""
        state = self.runtime_state()
        if state is not None and state.supported:
            return bool(state.booted and state.window_ready)
        return self._device_ready()

    def _screen_available(self) -> bool:
        if self.device is None:
            return False
        try:
            return self.device.screen_cap(allow_reuse=False) is not None
        except Exception as e:
            self.logger.debug("模拟器存在性回退截图失败: %s", e)
            return False

    def _device_ready(self) -> bool:
        if self.device is None:
            return False
        try:
            ready = getattr(self.device, "device_ready_for_use", None)
            return bool(ready()) if callable(ready) else False
        except Exception as e:
            self.logger.debug("模拟器启动完成回退检查失败: %s", e)
            return False


__all__ = ["EmulatorProbe"]
