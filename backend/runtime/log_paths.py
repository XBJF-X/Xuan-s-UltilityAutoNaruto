# -*- coding: utf-8 -*-
"""日志/截图目录结构的唯一路径入口（v0.20：按 config_id 隔离）。

新结构：

    log/<YYYY-MM-DD>/
        Main.log
        System.log
        launcher.log
        backend.log
        ocr_worker.stderr.log
        <config_id>/
            Xuan.log
            screenshot/
                <任务名>/
                用户截图/

第一类截图（普通自动 / 错误、超时、卡死 / 用户手动）统一放在
``log/<日期>/<config_id>/screenshot/`` 下，与日志一并受每日配额和 3 天清理管理。

每日分享可选战力截图不在本模块：``screen_shot/<用户名>/战力截图/``，
不受配额/日志清理影响，不参与反馈打包和删除配置归档。

旧 v0.18–v0.20 的独立 ``data/screenshots/<日期>/<用户名或config_id>/`` 仅作
历史只读兼容与旧目录归档，新截图不再写入。

用户名只用于展示和反馈 zip 名，不参与新路径。历史 ``<用户名>/`` 目录只在
当前配置是该用户名唯一归属者时作为只读兼容回退，不搬迁/重命名/删除。
删除配置时 config_id 目录归档到 ``<日期>/_deleted/<config_id>__<时间戳>/``，
防止最小空闲 Config_N 被复用后新配置继承旧数据。
"""
from __future__ import annotations

import json
import re
import shutil
import threading
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from backend.utils import get_real_path
from backend.runtime.paths import safe_component

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: 程序级日志文件名（位于日期目录根层）
PROGRAM_LOG_NAMES = (
    "Main.log", "System.log", "launcher.log", "backend.log",
    "ocr_worker.stderr.log",
)
DELETED_DIR = "_deleted"
USER_SCREENSHOT_DIR = "用户截图"
_ARCHIVE_LOCK = threading.RLock()


def log_root() -> Path:
    return Path(get_real_path("log"))


def today_str(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y-%m-%d")


def is_day_name(name: str) -> bool:
    if not _DATE_RE.match(str(name or "")):
        return False
    try:
        datetime.strptime(str(name), "%Y-%m-%d")
        return True
    except ValueError:
        return False


def day_dir(date: str | None = None) -> Path:
    path = log_root() / (date or today_str())
    path.mkdir(parents=True, exist_ok=True)
    return path


def program_log_path(name: str, date: str | None = None) -> Path:
    """程序级日志：log/<date>/<name>。"""
    safe_name = safe_component(name, fallback="program.log")
    return day_dir(date) / safe_name


def config_log_dir(config_id: str, date: str | None = None) -> Path:
    """配置专属日志目录（可写新建）：log/<date>/<config_id>。"""
    safe_name = safe_component(config_id, fallback="unknown")
    path = day_dir(date) / safe_name
    path.mkdir(parents=True, exist_ok=True)
    return path


def user_dir(config_id: str, date: str | None = None) -> Path:
    """兼容旧名：参数现为 config_id（不再接受用户名作为路径键）。"""
    return config_log_dir(config_id, date)


def user_log_path(config_id: str, date: str | None = None) -> Path:
    return config_log_dir(config_id, date) / "Xuan.log"


def screenshot_root(config_id: str, date: str | None = None) -> Path:
    """任务/用户截图根：log/<date>/<config_id>/screenshot。"""
    path = config_log_dir(config_id, date) / "screenshot"
    path.mkdir(parents=True, exist_ok=True)
    return path


def task_screenshot_dir(config_id: str, task_name: str,
                        date: str | None = None) -> Path:
    safe_task = safe_component(task_name or "unknown", fallback="unknown")
    path = screenshot_root(config_id, date) / safe_task
    path.mkdir(parents=True, exist_ok=True)
    return path


def user_screenshot_dir(config_id: str, date: str | None = None) -> Path:
    path = screenshot_root(config_id, date) / USER_SCREENSHOT_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def _legacy_username_map(config_dir: str | Path | None = None) -> dict[str, str]:
    """config_id -> 用户名，仅保留能唯一归属到单个配置的旧目录名。"""
    from backend.runtime import app_paths
    base = Path(config_dir) if config_dir else app_paths.config_dir()
    counts: dict[str, int] = {}
    claimed: dict[str, str] = {}
    try:
        paths = sorted(base.glob("Config_*.json"))
    except OSError:
        return {}
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        raw = data.get("用户名")
        if not isinstance(raw, str) or not raw.strip():
            continue
        safe_name = safe_component(raw, fallback="unknown")
        claimed[path.stem] = safe_name
        counts[safe_name] = counts.get(safe_name, 0) + 1
    return {cid: name for cid, name in claimed.items() if counts.get(name) == 1}


def legacy_username_dir(config_id: str, date: str | None = None, *,
                        root: str | Path | None = None,
                        config_dir: str | Path | None = None) -> Optional[Path]:
    """历史 ``<date>/<用户名>`` 只读目录：仅当该用户名唯一归属本配置时返回。"""
    cid = str(config_id or "").strip()
    if not cid:
        return None
    legacy_name = _legacy_username_map(config_dir).get(cid)
    if not legacy_name or legacy_name == safe_component(cid, fallback="unknown"):
        return None
    base = Path(root) if root is not None else log_root()
    day = base / (date or today_str())
    candidate = day / legacy_name
    try:
        if candidate.is_dir() and candidate.resolve().is_relative_to(day.resolve()):
            return candidate
    except OSError:
        return None
    return None


def readonly_config_dir(config_id: str, date: str | None = None, *,
                        root: str | Path | None = None,
                        config_dir: str | Path | None = None) -> Optional[Path]:
    """读路径兼容：优先本配置 config_id 目录，否则唯一归属的旧用户名目录。"""
    cid = str(config_id or "").strip()
    if not cid:
        return None
    base = Path(root) if root is not None else log_root()
    day = base / (date or today_str())
    primary = day / safe_component(cid, fallback="unknown")
    try:
        if primary.is_dir():
            return primary
    except OSError:
        pass
    return legacy_username_dir(cid, date, root=base, config_dir=config_dir)


def archive_config_storage(config_id: str, timestamp: str | None = None) -> dict:
    """删除配置时归档其所有日期的 config_id 日志（含第一类截图）与旧 screenshots 历史目录。

    不触碰 ``screen_shot/<用户名>/战力截图/``（每日分享战力截图不随配置删除归档）。
    失败保持原状可重试。
    """
    from backend.runtime import app_paths
    cid = safe_component(config_id, fallback="")
    if not cid:
        return {"ok": False, "moved": [], "errors": ["非法 config_id"]}
    stamp = timestamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    moved: list[str] = []
    errors: list[str] = []
    with _ARCHIVE_LOCK:
        for label, base in (("log", log_root()),
                            ("legacy_screenshots", Path(app_paths.screenshots_root()))):
            for day in iter_day_dirs(base):
                src = day / cid
                if not src.is_dir():
                    continue
                archive_root = day / DELETED_DIR
                dest = archive_root / f"{cid}__{stamp}"
                n = 2
                while dest.exists():
                    dest = archive_root / f"{cid}__{stamp}_{n}"
                    n += 1
                try:
                    archive_root.mkdir(parents=True, exist_ok=True)
                    if not archive_root.resolve().is_relative_to(day.resolve()):
                        raise OSError("归档目标越界")
                    shutil.move(str(src), str(dest))
                    moved.append(str(dest))
                except Exception as e:
                    errors.append(f"{label}/{day.name}/{cid}: {e}")
    return {"ok": not errors, "moved": moved, "errors": errors}


def iter_day_dirs(root: Path | None = None) -> Iterable[Path]:
    base = root or log_root()
    try:
        candidates = sorted(base.iterdir(), key=lambda p: p.name, reverse=True)
    except OSError:
        return []
    for path in candidates:
        if path.is_dir() and is_day_name(path.name):
            yield path


__all__ = [
    "PROGRAM_LOG_NAMES", "log_root", "today_str", "is_day_name",
    "day_dir", "program_log_path", "config_log_dir", "user_dir", "user_log_path",
    "screenshot_root", "task_screenshot_dir", "user_screenshot_dir",
    "iter_day_dirs", "DELETED_DIR", "USER_SCREENSHOT_DIR",
    "legacy_username_dir", "readonly_config_dir", "archive_config_storage",
]
