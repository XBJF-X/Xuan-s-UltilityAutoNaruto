# -*- coding: utf-8 -*-
"""V18 安装/应用/数据路径解析。

目标布局：

    <install>/
      Xuan.exe
      _internal/
      runtime/
      app/versions/<app-slot>/
      deps/versions/<deps-slot>/
      assets/versions/<assets-slot>/
      data/
        config/
        setting.ini
        database.db
        log/
        screenshots/   # v0.18–v0.20 旧截图目录（只读兼容/旧数据归档；新截图在 log/<日期>/<config_id>/screenshot/）
      state/
      cache/

环境变量（由 launcher 注入）：

    XUAN_INSTALL_ROOT
    XUAN_APP_DIR
    XUAN_RUNTIME_DIR
    XUAN_DEPS_DIR
    XUAN_ASSETS_DIR
    XUAN_DATA_ROOT
    XUAN_STATE_DIR
    XUAN_CACHE_DIR

开发/旧测试环境没有启动器注入时，回退到项目根目录（旧布局），
避免直接 import backend 的单元测试被迫创建/迁移 data/。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

#: V18 数据目录标记文件；不存在时按“开发/旧布局”处理
V18_STATE_MARKER = "install.json"


def _env_path(name: str) -> Path | None:
    value = str(os.environ.get(name) or "").strip()
    return Path(value) if value else None


def source_app_root() -> Path:
    """当前 backend 源码所在 app 目录（开发模式=项目根，安装版=app slot）。"""
    return Path(__file__).resolve().parents[2]


def _detect_install_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "state" / V18_STATE_MARKER).is_file():
            return parent
    return source_app_root()


def project_root() -> Path:
    """兼容旧名：返回 app 源码根（不是用户数据根）。"""
    return app_root()


def install_root() -> Path:
    return _env_path("XUAN_INSTALL_ROOT") or _detect_install_root()


def is_v18_layout(root: Path | None = None) -> bool:
    base = root or install_root()
    return (base / "state" / V18_STATE_MARKER).is_file()


def app_root() -> Path:
    """当前运行的 app 代码根（backend/ui 所在目录）。"""
    env = _env_path("XUAN_APP_DIR")
    if env is not None:
        return env
    return source_app_root()


def runtime_root() -> Path:
    return _env_path("XUAN_RUNTIME_DIR") or install_root() / "runtime"


def deps_root() -> Path:
    return _env_path("XUAN_DEPS_DIR") or install_root() / "deps"


def _active_slot(kind: str) -> str:
    try:
        data = json.loads((install_root() / "state" / V18_STATE_MARKER)
                          .read_text(encoding="utf-8"))
        active = data.get("active") or {}
        return str(active.get(kind) or "")
    except Exception:
        return ""


def assets_root() -> Path:
    env = _env_path("XUAN_ASSETS_DIR")
    if env is not None:
        return env
    slot = _active_slot("assets")
    if slot:
        return install_root() / "assets" / "versions" / slot
    return install_root() / "assets"


def _deployed_or_env_data() -> bool:
    return _env_path("XUAN_DATA_ROOT") is not None or is_v18_layout()


def data_root() -> Path:
    env = _env_path("XUAN_DATA_ROOT")
    if env is not None:
        return env
    if is_v18_layout():
        return install_root() / "data"
    # 开发/旧测试环境：沿用项目根（旧 config/log/setting.ini 仍可直接工作）
    return install_root()


def state_root() -> Path:
    return _env_path("XUAN_STATE_DIR") or install_root() / "state"


def cache_root() -> Path:
    return _env_path("XUAN_CACHE_DIR") or install_root() / "cache"


def config_dir() -> Path:
    return data_root() / "config"


def setting_path() -> Path:
    return data_root() / "setting.ini"


def database_path() -> Path:
    if _deployed_or_env_data():
        return data_root() / "database.db"
    # 开发/旧布局兼容：旧资源库仍在 src/database.db
    return install_root() / "src" / "database.db"


def log_root() -> Path:
    # 测试批可用 XUAN_LOG_ROOT 单独隔离日志，同时保留只读/开发数据库路径
    # （否则测试读取 src/database.db 的用例会因 data_root 被改到临时目录而失败）。
    return _env_path("XUAN_LOG_ROOT") or data_root() / "log"


def screenshots_root() -> Path:
    """v0.18–v0.20 独立截图根（仅历史只读兼容/旧目录归档；新截图不再写此目录）。"""
    return _env_path("XUAN_SCREENSHOTS_ROOT") or data_root() / "screenshots"


def app_slot(name: str) -> Path:
    return app_root() if name in ("", "current") else install_root() / "app" / "versions" / name


def ensure_layout() -> None:
    """在 V18 部署模式下创建 data/state/cache 目录（不负责迁移）。"""
    for path in (data_root(), state_root(), cache_root(), config_dir(),
                 log_root(), screenshots_root()):
        path.mkdir(parents=True, exist_ok=True)


__all__ = [
    "V18_STATE_MARKER", "source_app_root", "project_root", "install_root",
    "is_v18_layout",
    "app_root", "runtime_root", "deps_root", "assets_root", "data_root",
    "state_root", "cache_root", "config_dir", "setting_path",
    "database_path", "log_root", "screenshots_root", "app_slot",
    "ensure_layout",
]
