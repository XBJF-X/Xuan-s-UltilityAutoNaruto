# -*- coding: utf-8 -*-
"""V18 更新端点：签名 manifest、暂存、应用请求、回滚。

后端只下载/暂存；launcher 负责在进程退出后应用。
"""
from __future__ import annotations

import logging
import threading

from fastapi import APIRouter, HTTPException

from backend.services.update_v18 import service as update_service
from backend.services.update_v18 import sources as update_sources

logger = logging.getLogger("backend.api.update_v18")
router = APIRouter()

_stage_lock = threading.Lock()


@router.get("/check")
def check_update(channel: str = "stable"):
    return update_service.check_update(channel=channel or "stable")


@router.get("/status")
def update_status():
    return update_service.status()


@router.get("/manifest-urls")
def manifest_urls():
    return {"ok": True, "urls": update_sources.source_descriptions()}


@router.post("/stage")
def stage_update(payload: dict | None = None):
    channel = str((payload or {}).get("channel") or "stable")
    if not _stage_lock.acquire(blocking=False):
        return {"ok": False, "message": "已有更新任务在执行"}
    try:
        def _run():
            try:
                update_service.stage_update(channel=channel)
            finally:
                _stage_lock.release()
        threading.Thread(target=_run, name="V18UpdateStage", daemon=True).start()
        return {"ok": True, "message": "更新下载已开始"}
    except Exception as e:
        _stage_lock.release()
        logger.exception("启动 V18 更新下载失败: %s", e)
        return {"ok": False, "message": str(e)}


@router.post("/apply")
def apply_update():
    return update_service.request_apply()


@router.get("/rollback-packages")
def rollback_packages():
    return update_service.rollback_available()


@router.post("/rollback")
def rollback(payload: dict | None = None):
    version = str((payload or {}).get("version") or "")
    result = update_service.request_rollback(version)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=str(result.get("message") or "无法回滚到指定版本"))
    return result
