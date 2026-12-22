# -*- coding: utf-8 -*-
"""V18 更新服务：检查 → 规划 → 下载/暂存 → 等待 launcher 应用。

后端绝不直接修改安装目录；应用阶段由 launcher 完成。
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time

from backend.services.update_v18 import manifest as mf
from backend.services.update_v18 import sources as src
from backend.services.update_v18 import stager
from backend.services.update_v18 import state as st

logger = logging.getLogger("UpdateServiceV18")

_LOCK = threading.Lock()
_monotonic = time.monotonic
_PROGRESS_THROTTLE_SECONDS = 0.2
_ARTIFACT_LABELS = {"app": "程序", "deps": "运行依赖", "assets": "资源文件"}


def _nonneg_int(value) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _mb(value) -> str:
    return f"{_nonneg_int(value) / 1_000_000:.1f}"


class _StageProgress:
    """把 stager 事件折算为 update.json 的整体进度并节流写入。

    * installer：下载占 0–98%，staged-installer 时 100%；
    * app-only：按字节加权下载占 0–88%，解压累计 0–9%，staged 时 100%；
    * 总大小未知（旧 manifest 且无 Content-Length）时保留 downloaded 字节，
      percent 为 0，前端显示不确定进度而不是假百分比。
    """

    def __init__(self, mode: str, artifacts: list[dict] | None = None,
                 installer: dict | None = None,
                 throttle: float | None = None) -> None:
        self.mode = "installer" if mode == "installer" else "app"
        self.artifacts = list(artifacts or [])
        self.installer = installer or {}
        self.count = max(1, len(self.artifacts)) if self.mode == "app" else 1
        if self.mode == "installer":
            self.total = _nonneg_int(self.installer.get("size"))
        else:
            self.total = sum(_nonneg_int(a.get("size"))
                             for a in self.artifacts)
        self.downloaded = 0
        self.extracted = 0
        self.percent = 0
        self._throttle = (_PROGRESS_THROTTLE_SECONDS if throttle is None
                          else max(0.0, float(throttle)))
        self._last_write = 0.0
        self._last_key: tuple = ()
        self._last_phase = ""

    def start_fields(self, phase: str) -> dict:
        """写入初始状态前调用：返回进度字段并记录开始时间。"""
        self._last_write = _monotonic()
        self._last_phase = phase
        self._last_key = self._state_key(phase)
        return {"percent": 0, "downloaded": 0, "total": self.total}

    def _state_key(self, phase: str) -> tuple:
        if self.total > 0:
            return phase, self.percent
        # 总大小未知时百分比不动，但仍需让“已下载 X MB”随字节更新
        return phase, self.percent, self.downloaded

    def _recompute_percent(self) -> None:
        if self.mode == "installer":
            if self.total > 0:
                self.percent = max(0, min(
                    98, int(self.downloaded * 98 / self.total)))
            else:
                self.percent = 0
            return
        base = (88.0 * self.downloaded / self.total
                if self.total > 0 else 0.0)
        bonus = 9.0 * self.extracted / max(1, self.count)
        self.percent = max(0, min(97, int(base + bonus)))

    def _persist(self, phase: str, message: str, *, force: bool = False) -> None:
        now = _monotonic()
        key = self._state_key(phase)
        if not force:
            if key == self._last_key:
                return
            if (phase == self._last_phase
                    and now - self._last_write < self._throttle):
                return
        st.update_phase(phase, percent=self.percent,
                        downloaded=self.downloaded, total=self.total,
                        message=message)
        self._last_write = now
        self._last_key = key
        self._last_phase = phase

    def handle(self, event: dict) -> None:
        if not isinstance(event, dict):
            return
        name = str(event.get("event") or "")
        kind = str(event.get("kind") or "")
        if name == "download":
            had_total = self.total > 0
            self.downloaded = _nonneg_int(event.get("downloaded"))
            total = _nonneg_int(event.get("total"))
            if total > 0:
                self.total = total
            self._recompute_percent()
            if self.mode == "installer":
                if self.total > 0 and self.downloaded >= self.total:
                    message = "完整安装包下载完成，正在校验安装包完整性…"
                elif self.total > 0:
                    message = (f"正在下载完整安装包… {_mb(self.downloaded)}"
                               f" / {_mb(self.total)} MB")
                else:
                    message = (f"正在下载完整安装包… 已下载 "
                               f"{_mb(self.downloaded)} MB")
                phase = "downloading-installer"
            else:
                label = _ARTIFACT_LABELS.get(kind, "更新")
                index = max(1, _nonneg_int(event.get("index")))
                count = max(1, _nonneg_int(event.get("count")) or self.count)
                suffix = f"（{index}/{count}）" if count > 1 else ""
                if self.total > 0:
                    message = (f"正在下载{label}{suffix}… "
                               f"{_mb(self.downloaded)} / {_mb(self.total)} MB")
                else:
                    message = (f"正在下载{label}{suffix}… 已下载 "
                               f"{_mb(self.downloaded)} MB")
                phase = "downloading"
            # 旧 manifest 没有 size 时，一旦拿到 Content-Length 立即切换为
            # 确定进度（不受 200ms 节流影响），避免首屏仍显示不确定动画。
            just_learned_total = not had_total and self.total > 0
            self._persist(phase, message, force=just_learned_total)
            return
        if name in ("extracting", "extracted"):
            self.downloaded = _nonneg_int(event.get("downloaded"))
            if name == "extracted":
                done = _nonneg_int(event.get("extracted")) or (self.extracted + 1)
                self.extracted = min(self.count, max(self.extracted, done))
            self._recompute_percent()
            label = _ARTIFACT_LABELS.get(kind, "更新")
            index = max(1, _nonneg_int(event.get("index")))
            count = max(1, _nonneg_int(event.get("count")) or self.count)
            suffix = f"（{index}/{count}）" if count > 1 else ""
            message = f"正在解压更新{label}{suffix}…"
            self._persist("extracting", message, force=True)

    def final_fields(self) -> dict:
        return {"percent": 100,
                "downloaded": (self.total if self.total > 0
                               else self.downloaded),
                "total": self.total}


def _manifest_digest(manifest_text: bytes) -> str:
    return hashlib.sha256(manifest_text).hexdigest()


def _manifest_state_fields(manifest: dict) -> dict:
    """把本次已验签 envelope 与摘要绑定进 update.json。"""
    envelope = manifest.get("_envelope") or {}
    digest = mf.envelope_digest(envelope) if isinstance(envelope, dict) and envelope else ""
    return {
        "manifest_envelope": envelope if isinstance(envelope, dict) else {},
        "manifest_sha256": digest,
        "manifest_url": str(manifest.get("_manifest_url") or ""),
    }


def _artifact_meta(artifacts: list[dict]) -> list[dict]:
    return [
        {
            "kind": str(item.get("kind") or ""),
            "id": str(item.get("id") or ""),
            "sha256": str(item.get("sha256") or ""),
            "size": _nonneg_int(item.get("size")),
        }
        for item in artifacts
    ]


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
        # 先开启全新事务（显式清空旧 installer/target/staging/manifest），
        # 即使之后检查/下载失败也不会把上一事务的完整包字段留给下一次 app 更新。
        st.begin_update_transaction("", "checking", txn="", message="正在检查更新...")
        manifest = src.load_manifest(channel)
        install_state = st.load_install_state()
        plan = mf.build_update_plan(install_state, manifest)
        if plan.get("noop"):
            st.reset_update_state()
            st.update_phase("idle", percent=0, downloaded=0, total=0,
                            message="已是最新版本")
            return {"ok": True, "noop": True, "plan": plan}
        manifest_fields = _manifest_state_fields(manifest)
        if plan.get("mode") == "installer":
            txn = st.new_txn_id()
            installer = plan.get("installer")
            progress = _StageProgress("installer", installer=installer)
            target = {
                "version": plan.get("version"),
                "mode": "installer",
                "channel": plan.get("channel", ""),
                "commit": str((manifest.get("release") or {}).get("commit") or ""),
                "installer": {
                    "sha256": str((installer or {}).get("sha256") or ""),
                    "size": _nonneg_int((installer or {}).get("size")),
                },
            }
            st.begin_update_transaction(
                "installer", "downloading-installer", txn=txn,
                target=target, message="正在下载完整安装包…",
                **manifest_fields,
                **progress.start_fields("downloading-installer"))
            staged = stager.stage_update(
                [], installer, txn, on_progress=progress.handle)
            installer_path = str(staged.get("installer") or "")
            installer_size = _nonneg_int((installer or {}).get("size"))
            if not installer_size and installer_path and os.path.isfile(installer_path):
                installer_size = os.path.getsize(installer_path)
            target["installer"]["size"] = installer_size
            st.update_phase(
                "staged-installer",
                txn=txn,
                target=target,
                staged_dir=staged["staging_dir"],
                installer=staged.get("installer", ""),
                **manifest_fields,
                **progress.final_fields(),
                message="安装包已暂存，等待 launcher 应用",
            )
            return {"ok": True, "mode": "installer", "txn": txn, **staged}
        txn = st.new_txn_id()
        artifacts = plan.get("artifacts") or []
        progress = _StageProgress("app", artifacts=artifacts)
        target = {
            "version": plan.get("version"),
            "mode": "app",
            "channel": plan.get("channel"),
            "commit": str((manifest.get("release") or {}).get("commit") or ""),
            **{f"{a['kind']}_id": a["id"] for a in artifacts},
            "artifacts": [{"kind": a["kind"], "id": a["id"]} for a in artifacts],
            "artifact_meta": _artifact_meta(artifacts),
        }
        st.begin_update_transaction(
            "app", "downloading", txn=txn, target=target,
            message="正在下载更新…", **manifest_fields,
            **progress.start_fields("downloading"))
        staged = stager.stage_update(
            artifacts, None, txn, on_progress=progress.handle)
        st.update_phase(
            "staged",
            txn=txn,
            target=target,
            staged_dir=staged["staging_dir"],
            **manifest_fields,
            **progress.final_fields(),
            message="更新已暂存，等待 launcher 应用",
        )
        return {"ok": True, "mode": "app", "txn": txn, **staged}
    except Exception as e:
        logger.exception("V18 暂存更新失败: %s", e)
        st.update_phase("error", percent=0, downloaded=0, total=0,
                        message=f"暂存失败：{e}", error=str(e))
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
    versions: list[str] = []
    app_root = app_paths.install_root() / "app" / "versions"
    if app_root.is_dir():
        versions = sorted(
            (p.name for p in app_root.iterdir() if p.is_dir()),
            key=mf.version_sort_key, reverse=True)
    return {"ok": True, "versions": versions}


def request_rollback(version: str = "") -> dict:
    from backend.runtime import app_paths

    requested = str(version or "").strip()
    if requested.startswith("app-"):
        requested = requested[len("app-"):]
    app_root = app_paths.install_root() / "app" / "versions"
    slots = [p.name for p in app_root.iterdir() if p.is_dir()] if app_root.is_dir() else []
    slots.sort(key=mf.version_sort_key, reverse=True)
    target_slot = ""
    target_version = ""
    if requested:
        for slot in slots:
            if slot == f"app-{requested}" or slot.removeprefix("app-") == requested:
                target_slot = slot
                target_version = slot.removeprefix("app-")
                break
        if not target_slot:
            return {"ok": False, "message": f"没有可回滚到版本 {requested} 的 app slot"}
    else:
        install_state = st.load_install_state()
        current = str((install_state.get("active") or {}).get("app") or "")
        target_slot = next((slot for slot in slots if slot != current), "")
        if not target_slot:
            return {"ok": False, "message": "没有可回滚的旧 app slot"}
        target_version = target_slot.removeprefix("app-")
    state = st.load_update_state()
    if not (state.get("manifest_envelope") and state.get("manifest_sha256")):
        return {"ok": False, "message": "缺少已验签的 manifest，无法处理回滚请求"}
    st.update_phase("rollback-requested",
                    target={"version": target_version, "slot": target_slot},
                    installer=None,
                    message="等待 launcher 回滚")
    return {"ok": True, "txn": state.get("txn", "")}


__all__ = [
    "check_update", "stage_update", "status", "request_apply",
    "rollback_available", "request_rollback",
]
