# -*- coding: utf-8 -*-
"""UI 每配置状态（v0.19 状态一致性重构）。

原来 MainWindow 用 9 个并行 dict/set 保存同一配置的启动链、生命周期轮询、
运行时状态、帧序号等，字段分散、清理时容易漏。现在统一成每配置一个
ConfigUiState；MainWindow 直接读写 ConfigStore.ui_state(config_id) 的字段。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class ConfigUiState:
    launch_phase: str = ""
    was_running: bool = False
    notified_error: str = ""
    lifecycle_polls: Optional[int] = None
    frame_seq: int = 0
    pending_shot: Optional[bool] = None
    runtime_state: dict = field(default_factory=dict)
    pending_run_action: str = ""
    limit_shown: bool = False
    #: 预设本轮是否在运行（停止瞬间触发一次队列/失败条幅轻量校准）
    preset_was_running: bool = False


__all__ = ["ConfigUiState"]
