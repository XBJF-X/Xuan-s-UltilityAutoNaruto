# -*- coding: utf-8 -*-
"""V18 更新服务：检查 → 规划 → 下载/暂存 → 等待 launcher 应用。

后端绝不直接修改安装目录；应用阶段由 launcher 完成。
"""
from __future__ import annotations

import hashlib
import logging
import threading

from backend.services.update_v18 import manifest as mf
from backend.services.update_v18 import sources as src
from backend.services.update_v18 import stager
from backend.services.update_v18 import state as st

logger = logging.getLogger("UpdateServiceV18")

_LOCK = threading.Lock()


def _manifest_digest(manifest_text: bytes) -> str:
    return hashlib.sha256(manifest_text).hexdigest()


def check_update(channel: str = "stable") -> dict:
    """拉取签名 manifest 并返回计划（不下载 artifact）。"""
    with _LOCK:
        try:
            manifest = src.load_manifest(channel)
            install_state = st.load_install_state()
            plan = mf.build_update_plan(install_state, manifest)
            return {
                "ok": True,
                "channel": channel,
                "manifest_url": manifest.get("_manifest_url", ""),
                "current": {
                    "app": (install_state.get("app") or {}).get("version", ""),
                    "deps": (install_state.get("deps") or {}).get("id", ""),
                },
                "latest": manifest.get("release"),
                "plan": plan,
            }
        except Exception as e:
            logger.warning("V18 检查更新失败: %s", e)
            return {"ok": False, "message": str(e)}


def stage_update(channel: str = "stable") -> dict:
    """下载并暂存 plan；只写 cache/staging，不修改安装文件。"""
    if not _LOCK.acquire(blocking=False):
        return {"ok": False, "message": "已有更新任务在执行"}
    try:
        st.update_phase("checking", message="正在检查更新...")
        manifest = src.load_manifest(channel)
        install_state = st.load_install_state()
        plan = mf.build_update_plan(install_state, manifest)
        if plan.get("noop"):
            st.update_phase("idle", message="已是最新版本")
            return {"ok": True, "noop": True, "plan": plan}
        if plan.get("mode") == "installer":
            st.update_phase("downloading-installer", message="正在下载完整安装包...")
            txn = st.new_txn_id()
            staged = stager.stage_update([], plan.get("installer"), txn)
            st.update_phase(
                "staged-installer",
                txn=txn,
                target={"version": plan.get("version"), "mode": "installer"},
                staged_dir=staged["staging_dir"],
                installer=staged.get("installer", ""),
                manifest_envelope=manifest.get("_envelope") or {},
                message="安装包已暂存，等待 launcher 应用",
            )
            return {"ok": True, "mode": "installer", "txn": txn, **staged}
        st.update_phase("downloading", message="正在下载更新...")
        txn = st.new_txn_id()
        staged = stager.stage_update(plan.get("artifacts") or [], None, txn)
        st.update_phase(
            "staged",
            txn=txn,
            target={
                "version": plan.get("version"),
                "channel": plan.get("channel"),
                "commit": str((manifest.get("release") or {}).get("commit") or ""),
                **{f"{a['kind']}_id": a["id"]
                   for a in plan.get("artifacts") or []},
                "artifacts": [{"kind": a["kind"], "id": a["id"]}
                              for a in plan.get("artifacts") or []],
            },
            staged_dir=staged["staging_dir"],
            manifest_url=manifest.get("_manifest_url", ""),
            manifest_envelope=manifest.get("_envelope") or {},
            message="更新已暂存，等待 launcher 应用",
        )
        return {"ok": True, "mode": "app", "txn": txn, **staged}
    except Exception as e:
        logger.exception("V18 暂存更新失败: %s", e)
        st.update_phase("error", message=f"暂存失败：{e}", error=str(e))
        return {"ok": False, "message": str(e)}
    finally:
        _LOCK.release()


def status() -> dict:
    return {"ok": True, **st.load_update_state()}


def request_apply() -> dict:
    """只写状态请求；launcher 轮询到 applying 后处理。"""
    state = st.load_update_state()
    if str(state.get("phase") or "") not in ("staged", "staged-installer"):
        return {"ok": False, "message": "没有已暂存的更新"}
    st.update_phase("apply-requested", message="等待 launcher 应用更新")
    return {"ok": True, "txn": state.get("txn", "")}


def rollback_available() -> dict:
    """读取本地旧 slot 列表（launcher 也可提供）；只读。"""
    from backend.runtime import app_paths
    versions = []
    app_root = app_paths.install_root() / "app" / "versions"
    if app_root.is_dir():
        versions = sorted((p.name for p in app_root.iterdir() if p.is_dir()),
                          reverse=True)
    return {"ok": True, "versions": versions}


def request_rollback(version: str = "") -> dict:
    state = st.load_update_state()
    st.update_phase("rollback-requested", target={"version": version},
                    message="等待 launcher 回滚")
    return {"ok": True, "txn": state.get("txn", "")}


__all__ = [
    "check_update", "stage_update", "status", "request_apply",
    "rollback_available", "request_rollback",
]
