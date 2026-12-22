# -*- coding: utf-8 -*-
"""V18 安装/更新持久状态：state/install.json 与 state/update.json。"""
from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.runtime import app_paths

_LOCK = threading.RLock()

INSTALL_STATE_FILE = "install.json"
UPDATE_STATE_FILE = "update.json"
MIGRATION_STATE_FILE = "migration.json"


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def install_state_path() -> Path:
    return app_paths.state_root() / INSTALL_STATE_FILE


def update_state_path() -> Path:
    return app_paths.state_root() / UPDATE_STATE_FILE


def migration_state_path() -> Path:
    return app_paths.state_root() / MIGRATION_STATE_FILE


def load_install_state() -> dict:
    with _LOCK:
        return _read_json(install_state_path())


def save_install_state(state: dict) -> None:
    with _LOCK:
        state = dict(state)
        state.setdefault("schema", 1)
        state["updated_at"] = now_iso()
        _atomic_write(install_state_path(), state)


def ensure_install_state(app_version: str = "", commit: str = "",
                         channel: str = "stable") -> dict:
    state = load_install_state()
    if state:
        return state
    state = {
        "schema": 1,
        "install_id": uuid.uuid4().hex,
        "installer": {"version": ""},
        "runtime": {"id": "cp312-win-x64", "abi": "cp312-win_amd64"},
        "app": {"id": f"app-{app_version}" if app_version else "",
                "version": app_version, "commit": commit, "channel": channel,
                "slot": f"app-{app_version}" if app_version else ""},
        "deps": {},
        "assets": {},
        "active": {"app": "", "deps": "", "assets": ""},
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    save_install_state(state)
    return state


def load_update_state() -> dict:
    with _LOCK:
        return _read_json(update_state_path())


def save_update_state(state: dict) -> None:
    with _LOCK:
        state = dict(state)
        state.setdefault("schema", 1)
        state["updated_at"] = now_iso()
        _atomic_write(update_state_path(), state)


def new_txn_id() -> str:
    return uuid.uuid4().hex[:16]


def _blank_state(*, txn: str = "", phase: str = "idle") -> dict:
    return {
        "schema": 1,
        "txn": str(txn or ""),
        "phase": str(phase or "idle"),
        "mode": "",
        "target": {},
        "staged_dir": "",
        "installer": None,
        "manifest_envelope": {},
        "manifest_sha256": "",
        "manifest_url": "",
        "percent": 0,
        "downloaded": 0,
        "total": 0,
        "message": "",
        "error": "",
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }


def reset_update_state() -> dict:
    state = _blank_state()
    save_update_state(state)
    return state


def begin_update_transaction(mode: str, phase: str = "checking",
                             *, txn: str = "", **fields: Any) -> dict:
    """开启全新更新事务：显式写入完整字段，禁止继承上一事务的任何残留。

    特别是 ``installer``/``target``/``staged_dir``/``manifest_*`` 必须由本次
    事务重新提供；app-only 暂存不会带上旧完整包的 installer，launcher 也不会
    因历史字段把 app 更新误判成完整安装包。
    """
    state = _blank_state(txn=txn or new_txn_id(), phase=phase)
    state["mode"] = str(mode or "").strip()
    state.update(fields)
    save_update_state(state)
    return state


def update_phase(phase: str, **fields: Any) -> dict:
    state = load_update_state() or reset_update_state()
    if not state:
        state = reset_update_state()
    state["phase"] = str(phase or "idle")
    state.update(fields)
    save_update_state(state)
    return state


__all__ = [
    "now_iso", "install_state_path", "update_state_path",
    "migration_state_path", "load_install_state", "save_install_state",
    "ensure_install_state", "load_update_state", "save_update_state",
    "new_txn_id", "reset_update_state", "begin_update_transaction",
    "update_phase",
]
