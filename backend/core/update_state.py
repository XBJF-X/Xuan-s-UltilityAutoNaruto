# -*- coding: utf-8 -*-
"""更新/回滚共享状态（唯一事实源）。

v0.19 状态一致性重构：原来 update_service.UPDATE_STATUS 与
rollback_service._STATUS 是两份字典，靠 _set_status 双写；回滚时若同步失败，
UI 的 /update-status 与 recovery 接口会各说各话。

现在只有一个 UpdateState 对象（线程安全），UPDATE_STATUS 是它的
MutableMapping 兼容视图（既有 `UPDATE_STATUS.update(...)` / `dict(...)`
调用与对象身份断言继续成立）。
"""
from __future__ import annotations

import enum
import threading
import time
from collections.abc import MutableMapping
from dataclasses import dataclass, field
from typing import Any, Iterator


class UpdatePhase(enum.Enum):
    IDLE = ""
    CHECKING = "checking"
    DOWNLOADING = "downloading"
    DOWNLOADING_INSTALLER = "downloading-installer"
    EXTRACTING = "extracting"
    REPLACING = "replacing"
    VERIFYING = "verifying"
    VERIFYING_FILES = "verifying-files"
    WRITING_VERSION = "writing-version"
    DONE = "done"
    ERROR = "error"


_DEFAULTS: dict[str, Any] = {
    "running": False,
    "mode": "",            # update / rollback
    "branch": "",
    "target_sha": "",
    "phase": "",
    "percent": 0,
    "message": "",
    "error": "",
    "output": None,
}


@dataclass
class UpdateState:
    """更新/回滚的单一状态对象（锁内读写）。"""

    _data: dict = field(default_factory=lambda: dict(_DEFAULTS))
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _since: float = 0.0

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def update(self, **kwargs) -> None:
        with self._lock:
            self._data.update({k: v for k, v in kwargs.items() if k in _DEFAULTS})
            self._since = time.time()

    def reset(self, **kwargs) -> None:
        with self._lock:
            self._data = dict(_DEFAULTS)
            self._data.update(kwargs)
            self._since = time.time()

    def snapshot(self) -> dict:
        with self._lock:
            data = dict(self._data)
            data["since"] = self._since
            return data

    def get(self, key: str, default=None):
        with self._lock:
            return self._data.get(key, default)

    def __getitem__(self, key: str):
        with self._lock:
            return self._data[key]

    def __setitem__(self, key: str, value) -> None:
        if key not in _DEFAULTS:
            raise KeyError(key)
        with self._lock:
            self._data[key] = value
            self._since = time.time()

    def __iter__(self) -> Iterator[str]:
        with self._lock:
            return iter(list(self._data))

    def __len__(self) -> int:
        return len(_DEFAULTS)


class UpdateStatusView(MutableMapping):
    """`UPDATE_STATUS` 兼容视图：读写都落到同一个 UpdateState。"""

    def __init__(self, state: UpdateState) -> None:
        self._state = state

    def __getitem__(self, key):
        return self._state[key]

    def __setitem__(self, key, value):
        self._state[key] = value

    def __delitem__(self, key):
        raise TypeError("UPDATE_STATUS 不允许删除固定字段")

    def __iter__(self):
        return iter(self._state)

    def __len__(self):
        return len(self._state)

    def get(self, key, default=None):
        return self._state.get(key, default)

    def update(self, *args, **kwargs):
        data = dict(*args, **kwargs)
        self._state.update(**data)

    def clear(self):
        self._state.reset()

    def copy(self):
        return self._state.snapshot()


#: 进程级单例（更新与回滚共用）
update_state = UpdateState()
UPDATE_STATUS = UpdateStatusView(update_state)
STATUS_LOCK = update_state.lock


__all__ = ["UpdatePhase", "UpdateState", "UpdateStatusView", "update_state",
           "UPDATE_STATUS", "STATUS_LOCK"]
