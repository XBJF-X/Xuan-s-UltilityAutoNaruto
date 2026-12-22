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
    #: 最近一次接受的 launch-chain started_at 及“等待后端受理新请求”门闩
    launch_started_at: float = 0.0
    launch_await_new: bool = False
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


def is_active_failure(entry: dict | None) -> bool:
    """M-24：历史持久化条幅 active=False 只展示，不参与失败任务/计数。"""
    return isinstance(entry, dict) and entry.get("active") is not False


def runtime_state_message(state: dict | None) -> str:
    """M-27：运行状态门禁统一消息（优先 detail/conflict；无 detail 才用旧兜底）。"""
    if not isinstance(state, dict) or not state:
        return "无法读取模拟器/游戏运行状态，请稍后重试"
    conflict = str(state.get("conflict") or "").strip()
    if conflict:
        return conflict
    detail = str(state.get("detail") or "").strip()
    if detail:
        return detail
    instance_running = bool(state.get("instance_running"))
    adb_online = bool(state.get("adb_online", state.get("emulator")))
    serial = str(state.get("serial") or state.get("configured_serial") or "").strip()
    if instance_running and not adb_online:
        return (f"模拟器实例在运行，但串口 {serial or '未配置'} "
                "尚未在 ADB 在线（等待连接/授权）")
    if not state.get("emulator"):
        if "configured_serial" in state and not str(
                state.get("configured_serial") or "").strip() and not serial:
            return "未配置可用串口"
        if serial:
            return f"模拟器未就绪（adb 里没有在线串口 {serial}）"
        return "模拟器未启动：请先「启动模拟器」或直接「一键启动」"
    if not state.get("game"):
        return "火影忍者未启动：请先「启动火影」或直接「一键启动」"
    return ""


__all__ = ["ConfigUiState", "is_active_failure", "runtime_state_message"]
