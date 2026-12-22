# -*- coding: utf-8 -*-
"""UI 配置状态仓（2026-12 架构审阅 B1）。

纯 Python、无 Qt import：持有 cards / snapshots / config_tasks / config_detail，
让 MainWindow 的"状态"和"装配/路由"分开，可独立单测。
"""
from __future__ import annotations

from ui.state.config_ui_state import ConfigUiState


class ConfigStore:
    def __init__(self, cards: list | None = None) -> None:
        self.cards: list = list(cards or [])
        self.snapshots: dict[str, dict] = {}
        self.config_tasks: dict[str, dict] = {}
        self.config_detail: dict[str, dict] = {}
        #: v0.19：每配置的 UI 瞬态状态（启动链/轮询/运行时/帧序号…）
        self.ui_states: dict[str, ConfigUiState] = {}

    # ---- 查询 ----
    def card(self, config_id: str):
        return next((c for c in self.cards if getattr(c, "id", "") == config_id), None)

    def tasks_for(self, config_id: str) -> dict:
        return self.config_tasks.get(config_id) or {}

    def detail_for(self, config_id: str) -> dict:
        return self.config_detail.get(config_id) or {}

    def ui_state(self, config_id: str, *, create: bool = True):
        cid = str(config_id or "")
        if not cid:
            return None
        state = self.ui_states.get(cid)
        if state is None and create:
            state = ConfigUiState()
            self.ui_states[cid] = state
        return state

    # ---- 写入 ----
    def set_cards(self, cards: list) -> None:
        self.cards = list(cards or [])

    def set_snapshot(self, snap: dict) -> None:
        cid = str((snap or {}).get("config_id") or "")
        if cid:
            self.snapshots[cid] = snap

    def set_config_tasks(self, config_id: str, tasks: dict) -> None:
        if config_id:
            self.config_tasks[config_id] = tasks or {}

    def set_config_detail(self, config_id: str, detail: dict) -> None:
        if config_id:
            self.config_detail[config_id] = detail or {}

    def prune(self, valid_ids: set[str]) -> set[str]:
        """L-12：剔除已不存在配置的卡片/快照/详情/瞬态 UI 状态，返回移除的 id。"""
        keep = {str(cid) for cid in valid_ids}
        removed = (set(self.snapshots) | set(self.config_tasks)
                   | set(self.config_detail) | set(self.ui_states)) - keep
        for mapping in (self.snapshots, self.config_tasks, self.config_detail,
                        self.ui_states):
            for cid in removed:
                mapping.pop(cid, None)
        return removed


__all__ = ["ConfigStore"]
