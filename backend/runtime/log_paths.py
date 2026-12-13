# -*- coding: utf-8 -*-
"""日志目录结构的唯一路径入口（v0.19）。

新结构：

    log/<YYYY-MM-DD>/
        Main.log
        System.log
        launcher.log
        backend.log
        ocr_worker.stderr.log
        <用户名>/
            Xuan.log

截图单独存放于 data/screenshots/<日期>/<用户名>/：

    <任务名>/
    用户截图/

旧结构（log/<用户名>/<日期>/...）不再读取；启动清理时删除。
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Iterable

from backend.utils import get_real_path
from backend.runtime.paths import safe_component

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: 程序级日志文件名（位于日期目录根层）
PROGRAM_LOG_NAMES = (
    "Main.log", "System.log", "launcher.log", "backend.log",
    "ocr_worker.stderr.log",
)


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


def user_dir(username: str, date: str | None = None) -> Path:
    safe_name = safe_component(username, fallback="unknown")
    path = day_dir(date) / safe_name
    path.mkdir(parents=True, exist_ok=True)
    return path


def user_log_path(username: str, date: str | None = None) -> Path:
    return user_dir(username, date) / "Xuan.log"


def screenshot_root(username: str, date: str | None = None) -> Path:
    """任务/用户截图根：data/screenshots/<date>/<username>。"""
    from backend.runtime import app_paths
    safe_name = safe_component(username, fallback="unknown")
    path = app_paths.screenshots_root() / (date or today_str()) / safe_name
    path.mkdir(parents=True, exist_ok=True)
    return path


def task_screenshot_dir(username: str, task_name: str,
                        date: str | None = None) -> Path:
    safe_task = safe_component(task_name or "unknown", fallback="unknown")
    path = screenshot_root(username, date) / safe_task
    path.mkdir(parents=True, exist_ok=True)
    return path


def user_screenshot_dir(username: str, date: str | None = None) -> Path:
    path = screenshot_root(username, date) / "用户截图"
    path.mkdir(parents=True, exist_ok=True)
    return path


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
    "day_dir", "program_log_path", "user_dir", "user_log_path",
    "screenshot_root", "task_screenshot_dir", "user_screenshot_dir",
    "iter_day_dirs",
]
