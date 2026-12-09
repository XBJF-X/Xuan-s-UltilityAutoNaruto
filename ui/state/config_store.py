# -*- coding: utf-8 -*-
"""UI 配置状态仓（2026-12 架构审阅 B1）。

纯 Python、无 Qt import：持有 cards / snapshots / config_tasks / config_detail，
让 MainWindow 的"状态"和"装配/路由"分开，可独立单测。
"""
from __future__ import annotations


class ConfigStore:
    def __init__(self, cards: list | None = None) -> None:
        self.cards: list = list(cards or [])
        self.snapshots: dict[str, dict] = {}
        self.config_tasks: dict[str, dict] = {}
        self.config_detail: dict[str, dict] = {}

    # ---- 查询 ----
    def card(self, config_id: str):
        return next((c for c in self.cards if getattr(c, "id", "") == config_id), None)

    def tasks_for(self, config_id: str) -> dict:
        return self.config_tasks.get(config_id) or {}

    def detail_for(self, config_id: str) -> dict:
        return self.config_detail.get(config_id) or {}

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


__all__ = ["ConfigStore"]
