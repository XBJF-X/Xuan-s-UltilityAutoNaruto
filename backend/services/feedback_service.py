"""反馈打包服务：日志/截图收集、压缩、进度状态

阶段 3.4（后半）：把原先写在 `backend/api/utils/feedback.py` 里的业务逻辑下沉到服务层，
路由只做参数映射。

- `collect_options(config_id, date)`：`GET /feedback/options` 的逻辑（日期/任务选项）
- `start_package(...)`：`POST /feedback/package` 的逻辑（running 互斥 + 起后台线程）
- `run_package(...)`：真正的打包线程体（收集 log/ 内文件 → 压缩 → 进度）
- `FEEDBACK_STATUS` / `set_status` / `snapshot`：进度状态与读取（原 `_FEEDBACK_STATUS`、
  `_set_feedback_status`、`feedback_package_status` 的逻辑）

分层：`api → services` 允许，本模块不依赖 api；`api/utils/{common,feedback}.py` 以同名再导出
保持既有调用点与测试（`utils_api._FEEDBACK_STATUS.clear()`、
`utils_api._do_feedback_package(...)`）继续有效——状态字典是**同一个对象**。
"""
from __future__ import annotations

import logging
import os
import re
import threading
import zipfile
from pathlib import Path

from backend.runtime import app_paths
from backend.runtime.paths import is_within, safe_component
from backend.runtime.events import job_registry

logger = logging.getLogger("FeedbackService")

# 打包进度状态：v0.18 起由 `runtime/events.JobRegistry` 统一管理（统一待办 F3）。
# 状态字典仍以 `FEEDBACK_STATUS` 名字暴露、且是**同一个对象**（api 层
# `_FEEDBACK_STATUS` 再导出、既有测试直接 `.update()` 都继续有效）；每次 update
# 会额外发布 `job.feedback` 事件，前端以后可从轮询改成推送。
_FEEDBACK_JOB = job_registry.job("feedback")
FEEDBACK_STATUS: dict = _FEEDBACK_JOB.status
_FEEDBACK_LOCK = _FEEDBACK_JOB.lock

# 日期目录名（YYYY-MM-DD）
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def set_status(**kwargs) -> None:
    """更新打包进度（原 `_set_feedback_status`；顺带发布 `job.feedback` 进度事件）。"""
    _FEEDBACK_JOB.update(**kwargs)


def snapshot() -> dict:
    """读取打包进度快照（原 `/feedback/package-status` 的逻辑）"""
    return _FEEDBACK_JOB.snapshot()


def _flush_logs() -> None:
    """打包/列选项前强制 flush 所有日志 handler，确保实时日志已落盘"""
    try:
        from backend.log_setup import flush_all_handlers
        flush_all_handlers()
    except Exception as e:
        # 日志模块不可用不应阻断反馈流程（外部依赖降级），仅留痕
        logger.debug("flush 日志 handler 失败（继续反馈流程）: %s", e)


def _config_username(config_id: str) -> str:
    from backend.services.log_service import get_config_username
    return get_config_username(config_id)


def collect_options(config_id: str = "", date: str = "") -> dict:
    """根据 V18 新结构生成反馈选择项。

    - Xuan.log：log/<日期>/<config_id>/（旧用户名目录仅唯一归属只读兼容）
    - 第一类截图：log/<日期>/<config_id>/screenshot/<任务名>/*；
      旧 v0.18–v0.20 的 screenshots/<日期>/<config_id>/<任务名>/* 仅作历史只读兼容；
      用户手动截图（screenshot/用户截图/）不计入反馈任务选项
    - 每日分享战力截图 screen_shot/<用户名>/战力截图/ 不参与反馈
    - 程序日志：data/log/<日期>/Main.log 等
    """
    _flush_logs()
    if not config_id:
        logger.warning("反馈选项请求缺少 config_id")
        return {"ok": False, "message": "缺少 config_id"}
    username = _config_username(config_id)
    if not username:
        logger.warning("反馈选项请求配置不存在（config_id=%s），无法定位日志目录", config_id)
        return {"ok": False, "message": "配置不存在，无法定位日志目录"}
    log_root = Path(app_paths.log_root())
    legacy_screens_root = Path(app_paths.screenshots_root())
    username = safe_component(username, fallback="unknown")
    from backend.runtime.log_paths import (
        is_day_name, readonly_config_dir, USER_SCREENSHOT_DIR,
    )

    dates: list[dict] = []
    screenshots: dict[str, list[str]] = {}
    date_dirs: dict[str, str] = {}
    latest_user_dir = ""
    date_names: set[str] = set()
    for base in (log_root, legacy_screens_root):
        try:
            date_names.update(p.name for p in base.iterdir()
                              if p.is_dir() and is_day_name(p.name))
        except OSError:
            pass
    for date_name in sorted(date_names, reverse=True):
        log_user = readonly_config_dir(config_id, date_name, root=log_root)
        legacy_shot_user = readonly_config_dir(
            config_id, date_name, root=legacy_screens_root)
        if log_user is None and legacy_shot_user is None:
            continue
        selected_dir = log_user if log_user is not None else legacy_shot_user
        latest_user_dir = str(selected_dir.resolve())
        task_set: set[str] = set()
        task_bases: list[Path] = []
        if log_user is not None and (log_user / "screenshot").is_dir():
            task_bases.append(log_user / "screenshot")
        if legacy_shot_user is not None and legacy_shot_user.is_dir():
            task_bases.append(legacy_shot_user)
        for task_base in task_bases:
            task_set.update(
                d.name for d in task_base.iterdir()
                if d.is_dir() and not d.name.startswith(".")
                and d.name not in ("_deleted", USER_SCREENSHOT_DIR)
            )
        task_names = sorted(task_set, key=str)
        screenshots[date_name] = task_names
        date_dirs[date_name] = str(selected_dir.resolve())
        dates.append({
            "date": date_name,
            "label": date_name[5:],
            "has_screenshot": bool(task_names),
            "tasks": task_names,
        })

    result: dict = {"ok": True, "username": username, "dates": dates,
                    "screenshots": screenshots,
                    "log_dir": latest_user_dir or str(log_root.resolve()),
                    "date_dirs": date_dirs}
    if date:
        result["tasks"] = screenshots.get(date, [])
    return result

def start_package(config_id: str, date: str, task_names: list[str], save_path: str,
                  include_system_log: bool = False) -> dict:
    """启动后台打包（原 `POST /feedback/package` 的逻辑）

    打包内容：log/<日期>/Main.log* + launcher.log* + backend.log* +
    log/<日期>/<config_id>/Xuan.log* +
    log/<日期>/<config_id>/screenshot/<任务名>/*（历史只读兼容
    screenshots/<日期>/<config_id>/<任务名>/*）；不包含用户手动截图与
    screen_shot/<用户名>/战力截图/*；
    ``include_system_log=True`` 时额外包含日期根层的 System.log*
    （含进程名与内存占用，需用户显式勾选并二次确认）。
    输出：XuanFeedBook_{用户名}_{YYYYMMDD}.zip
    """
    if not config_id or not date:
        logger.warning("反馈打包请求缺少 config_id 或日期")
        return {"ok": False, "message": "缺少 config_id 或日期"}
    if not save_path:
        logger.warning("反馈打包请求缺少保存位置")
        return {"ok": False, "message": "缺少保存位置"}

    with _FEEDBACK_LOCK:
        if FEEDBACK_STATUS["running"]:
            logger.info("反馈打包请求被忽略：打包已在执行中")
            return {"ok": False, "message": "打包已在执行中"}
    # 互斥检查与状态重置放在同一把锁内完成，避免两个并发请求都通过检查
    _FEEDBACK_JOB.reset(running=True)
    threading.Thread(
        target=run_package,
        args=(config_id, date, task_names, save_path, include_system_log),
        daemon=True,
    ).start()
    return {"ok": True, "message": "打包任务已启动"}


def run_package(config_id: str, date: str, task_names: list[str], save_path: str,
                include_system_log: bool = False) -> None:
    """打包线程体（原 `_do_feedback_package`）"""
    try:
        # 打包前兜底写回所有日志 handler，确保实时日志落盘后一并打包
        _flush_logs()

        username = _config_username(config_id)
        log_root = Path(app_paths.log_root())
        legacy_screens_root = Path(app_paths.screenshots_root())
        username = safe_component(username, fallback="unknown")
        safe_config_id = safe_component(config_id, fallback="unknown")
        date = safe_component(date, fallback="")
        if not _DATE_DIR_RE.match(date):
            set_status(phase="error", percent=0, running=False,
                       message=f"日期格式非法: {date}", error="bad_date")
            return
        day_dir = log_root / date
        from backend.runtime.log_paths import readonly_config_dir
        log_user_dir = readonly_config_dir(config_id, date, root=log_root)
        legacy_shot_root = readonly_config_dir(
            config_id, date, root=legacy_screens_root)
        if log_user_dir is None and legacy_shot_root is None:
            set_status(phase="error", percent=0, running=False,
                       message=f"该日期没有该配置的日志/截图目录: {date}/{safe_config_id}",
                       error="no_user_dir")
            return

        files: list[tuple[Path, str]] = []

        # 1. 程序级日志：Main/launcher/backend/System（System 需显式勾选）
        for log_name in ("Main.log", "launcher.log", "backend.log"):
            for fp in sorted(day_dir.glob(f"{log_name}*"), key=lambda p: p.name):
                if fp.is_file():
                    files.append((fp, fp.name))
        if include_system_log:
            for fp in sorted(day_dir.glob("System.log*"), key=lambda p: p.name):
                if fp.is_file():
                    files.append((fp, fp.name))

        # 2. 用户 Xuan.log*
        if log_user_dir is not None and log_user_dir.is_dir():
            for fp in sorted(log_user_dir.glob("Xuan.log*"), key=lambda p: p.name):
                if fp.is_file():
                    files.append((fp, f"{safe_config_id}/{fp.name}"))

        # 3. 第一类截图：log/<date>/<config_id>/screenshot/<任务名>/*
        #    （旧 v0.18–v0.20 的 screenshots/<date>/<config_id>/<任务名>/* 仅作历史兼容）
        task_bases: list[tuple[Path, Path]] = []
        if log_user_dir is not None:
            new_shot_base = log_user_dir / "screenshot"
            if new_shot_base.is_dir():
                task_bases.append((new_shot_base, log_root))
        if legacy_shot_root is not None and legacy_shot_root.is_dir():
            task_bases.append((legacy_shot_root, legacy_screens_root))
        seen_arcnames: set[str] = set()
        for raw_name in task_names:
            task_name = safe_component(raw_name, fallback="")
            if not task_name or task_name in ("_deleted", "用户截图"):
                continue
            for shot_base, allowed_root in task_bases:
                task_dir = shot_base / task_name
                if not task_dir.is_dir() or not is_within(allowed_root, task_dir):
                    continue
                for fp in sorted(task_dir.rglob("*")):
                    if not fp.is_file() or not is_within(allowed_root, fp):
                        continue
                    rel = fp.relative_to(shot_base).as_posix()
                    arcname = f"{safe_config_id}/screenshot/{rel}"
                    if arcname in seen_arcnames:
                        continue
                    seen_arcnames.add(arcname)
                    files.append((fp, arcname))

        # 3-1. 兜底断言：日志/第一类截图必须位于 log/ 或旧 screenshots/ 兼容根；
        #      screen_shot/<用户名>/战力截图/ 不在允许根内，永不进反馈包。
        files = [(fp, arc) for fp, arc in files
                 if is_within(log_root, fp) or is_within(legacy_screens_root, fp)]

        if not files:
            set_status(phase="error", percent=0, running=False,
                       message="未找到任何可打包的日志文件", error="empty")
            return

        total = len(files)
        save_path = str(save_path or "").strip()
        if not save_path:
            set_status(phase="error", percent=0, running=False,
                       message="未选择保存位置", error="bad_save_path")
            return
        os.makedirs(save_path, exist_ok=True)
        date_compact = date.replace("-", "")
        zip_name = f"XuanFeedBook_{username}_{date_compact}.zip"
        zip_path = os.path.join(save_path, zip_name)

        set_status(phase="zipping", percent=0, message=f"正在压缩 {total} 个文件...")
        with zipfile.ZipFile(
            zip_path, "w", zipfile.ZIP_DEFLATED, allowZip64=True, compresslevel=9
        ) as zf:
            for i, (fp, arcname) in enumerate(files):
                try:
                    zf.write(str(fp), arcname)
                except Exception as e:
                    # 单个文件写入失败不应中断整包（可能是权限/占用），留痕后继续
                    logger.warning("打包跳过 %s: %s", fp, e)
                    continue
                pct = int((i + 1) / total * 100)
                set_status(phase="zipping", percent=pct, current=arcname,
                           message=f"压缩中 {i + 1}/{total}")

        set_status(
            phase="done", percent=100, running=False,
            message=f"反馈包已生成：{zip_path}", output=zip_path,
        )
    except Exception as e:
        logger.error("反馈打包失败: %s", e, exc_info=e)
        set_status(phase="error", percent=0, running=False, message=f"打包失败：{e}", error=str(e))


__all__ = ["FEEDBACK_STATUS", "set_status", "snapshot", "collect_options",
           "start_package", "run_package"]
