# -*- coding: utf-8 -*-
"""UI 每配置状态（v0.19 状态一致性重构）。

原来 MainWindow 用 9 个并行 dict/set 保存同一配置的启动链、生命周期轮询、
运行时状态、帧序号等，字段分散、清理时容易漏。现在统一成每配置一个
ConfigUiState；MainWindow 通过 ConfigFieldView 保持既有 `window._xxx[cid]`
调用方式不变。
"""
from __future__ import annotations

from collections.abc import MutableMapping
from dataclasses import dataclass, field
from typing import Any, Optional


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


#: 字段名 → 默认值（用于视图的删除/清空）
_DEFAULTS: dict[str, Any] = {
    "launch_phase": "",
    "was_running": False,
    "notified_error": "",
    "lifecycle_polls": None,
    "frame_seq": 0,
    "pending_shot": None,
    "runtime_state": {},
    "pending_run_action": "",
    "limit_shown": False,
}


class ConfigFieldView(MutableMapping):
    """把 ConfigStore.ui_states 的一个字段暴露成 dict/set 风格视图。"""

    def __init__(self, store, field: str) -> None:
        self._store = store
        self._field = field
        self._default = _DEFAULTS[field]

    def _state(self, config_id: str, create: bool = True):
        return self._store.ui_state(config_id, create=create)

    def _value(self, config_id: str):
        state = self._state(config_id, create=False)
        if state is None:
            raise KeyError(config_id)
        value = getattr(state, self._field)
        if value is None:
            raise KeyError(config_id)
        return value

    def __getitem__(self, config_id):
        return self._value(str(config_id))

    def __setitem__(self, config_id, value) -> None:
        state = self._state(str(config_id))
        setattr(state, self._field, value)

    def __delitem__(self, config_id) -> None:
        state = self._state(str(config_id), create=False)
        if state is None:
            raise KeyError(config_id)
        setattr(state, self._field, self._default)

    def __iter__(self):
        field = self._field
        default = self._default
        for config_id, state in self._store.ui_states.items():
            value = getattr(state, field)
            if value is not None and value != default:
                yield config_id

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def __contains__(self, config_id) -> bool:
        state = self._state(str(config_id), create=False)
        if state is None:
            return False
        value = getattr(state, self._field)
        if value is None:
            return False
        return value != self._default

    # set 风格（_was_running / _limit_shown）
    def add(self, config_id) -> None:
        self[str(config_id)] = True

    def discard(self, config_id) -> None:
        state = self._state(str(config_id), create=False)
        if state is not None:
            setattr(state, self._field, self._default)

    def remove(self, config_id) -> None:
        if config_id not in self:
            raise KeyError(config_id)
        self.discard(config_id)

    def clear(self) -> None:
        for state in self._store.ui_states.values():
            setattr(state, self._field, self._default)

    def pop(self, config_id, default=None):
        try:
            value = self[config_id]
        except KeyError:
            return default
        self.discard(config_id)
        return value

    def get(self, config_id, default=None):
        try:
            return self[config_id]
        except KeyError:
            return default


__all__ = ["ConfigUiState", "ConfigFieldView"]
