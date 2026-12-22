# -*- coding: utf-8 -*-
"""V18 更新 artifact 下载、校验与安全暂存。

安全边界：
- 只写 cache/staging；
- SHA256 校验；
- zip 解压禁止绝对路径、..、符号链接、设备文件；
- 限制总大小/文件数；
- 不直接修改 app/ 或安装目录。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
import zipfile
from pathlib import Path

from backend.runtime import app_paths, http_trust
from backend.services.update_v18.manifest import ManifestError

MAX_ARTIFACT_BYTES = 2 * 1024 * 1024 * 1024
MAX_EXTRACTED_BYTES = 3 * 1024 * 1024 * 1024
MAX_ENTRIES = 200000


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _content_length(resp) -> int:
    """读取响应声明的总大小；缺失/非法时返回 0（调用方显示不确定进度）。"""
    headers = getattr(resp, "headers", None)
    if not headers:
        return 0
    try:
        raw = headers.get("Content-Length")
        if raw is None:
            raw = headers.get("content-length")
        size = int(raw)
    except (TypeError, ValueError):
        return 0
    return size if size > 0 else 0


def download_file(url: str, dest: Path, expected_sha256: str = "",
                  expected_size: int = 0, timeout: float = 60.0,
                  on_progress=None) -> Path:
    """流式下载到 .part，边下边算 SHA256，并在每个 chunk 后上报进度。

    ``on_progress(downloaded, total)``：total 优先用签名 manifest 的 size，
    缺失时用响应 Content-Length，仍未知则为 0（UI 显示不确定进度）。
    """
    if not str(url).lower().startswith("https://"):
        raise ManifestError("artifact URL 必须是 https")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    h = hashlib.sha256()
    expected_size = int(expected_size or 0)
    total = expected_size if expected_size > 0 else 0
    downloaded = 0
    with http_trust.get(url, stream=True, timeout=timeout) as resp:
        if resp.status_code != 200:
            raise ManifestError(f"下载失败 HTTP {resp.status_code}: {url}")
        if total <= 0:
            total = _content_length(resp)
        if on_progress is not None:
            on_progress(0, total)
        with open(tmp, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                downloaded += len(chunk)
                if downloaded > MAX_ARTIFACT_BYTES:
                    tmp.unlink(missing_ok=True)
                    raise ManifestError("artifact 超过大小上限")
                h.update(chunk)
                f.write(chunk)
                if on_progress is not None:
                    on_progress(downloaded, total)
    actual = h.hexdigest()
    if expected_size and downloaded != expected_size:
        tmp.unlink(missing_ok=True)
        raise ManifestError(f"artifact 大小不匹配: {downloaded} != {expected_size}")
    if expected_sha256 and actual.lower() != expected_sha256.lower():
        tmp.unlink(missing_ok=True)
        raise ManifestError("artifact SHA256 不匹配")
    os.replace(tmp, dest)
    return dest


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> Path:
    """安全解压到 dest_dir；不允许路径穿越/符号链接。"""
    dest_dir = Path(dest_dir)
    if dest_dir.exists():
        shutil.rmtree(dest_dir, ignore_errors=True)
    dest_dir.mkdir(parents=True, exist_ok=True)
    root = dest_dir.resolve()
    total = 0
    count = 0
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                count += 1
                if count > MAX_ENTRIES:
                    raise ManifestError("zip 文件数超过上限")
                name = info.filename.replace("\\", "/")
                if not name or name.endswith("/"):
                    continue
                if name.startswith("/") or ".." in name.split("/"):
                    raise ManifestError(f"zip 路径非法: {name!r}")
                if info.external_attr >> 16:
                    mode = info.external_attr >> 16
                    if stat.S_ISLNK(mode):
                        raise ManifestError(f"zip 不允许符号链接: {name!r}")
                target = (dest_dir / name).resolve()
                if not target.is_relative_to(root):
                    raise ManifestError(f"zip 路径越界: {name!r}")
                total += int(info.file_size)
                if total > MAX_EXTRACTED_BYTES:
                    raise ManifestError("zip 解压后超过大小上限")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out, length=1024 * 1024)
    except zipfile.BadZipFile as e:
        raise ManifestError(f"zip 损坏: {e}") from e
    return dest_dir


def download_artifact(artifact: dict, staging_dir: Path,
                      on_download=None) -> Path:
    """只下载一个 app/deps/assets artifact 的 zip（不修改暂存解压目录）。"""
    staging_dir.mkdir(parents=True, exist_ok=True)
    zip_path = staging_dir / f"{artifact['id']}.zip"
    last_error = ""
    for url in artifact.get("urls") or []:
        try:
            download_file(url, zip_path, artifact.get("sha256", ""),
                          artifact.get("size", 0), on_progress=on_download)
            return zip_path
        except Exception as e:
            last_error = str(e)
            continue
    raise ManifestError(f"所有 artifact 下载失败: {last_error}")


def stage_artifact(artifact: dict, staging_dir: Path,
                   on_download=None) -> Path:
    """下载并解压一个 app/deps/assets artifact。"""
    zip_path = download_artifact(artifact, staging_dir,
                                 on_download=on_download)
    return safe_extract_zip(zip_path, staging_dir / "unpacked")


def stage_installer(installer: dict, staging_dir: Path,
                    on_download=None) -> Path:
    staging_dir.mkdir(parents=True, exist_ok=True)
    dest = staging_dir / "XuanInstaller.exe"
    last_error = ""
    for url in installer.get("urls") or []:
        try:
            return download_file(
                url, dest, installer.get("sha256", ""),
                installer.get("size", 0), on_progress=on_download)
        except Exception as e:
            last_error = str(e)
            continue
    raise ManifestError(f"installer 下载失败: {last_error}")


def _declared_size(item: dict | None) -> int:
    try:
        size = int((item or {}).get("size") or 0)
    except (TypeError, ValueError):
        return 0
    return size if size > 0 else 0


def stage_update(artifacts: list[dict], installer: dict | None,
                 txn: str, on_progress=None) -> dict:
    """把 plan 中的 artifacts/installer 下载到 cache/staging/<txn>。

    ``on_progress(event)`` 传结构化事件（供 service 写总体进度，不影响返回结构）：
    * ``download``：``kind/downloaded/total/current/current_total/done/index/count``；
      downloaded/total 为总体已下载/计划字节，current* 为当前文件字节。
    * ``extracting`` / ``extracted``：解压开始/完成（仅 app-only 多 artifact）。
    """
    root = app_paths.cache_root() / "staging" / txn
    root.mkdir(parents=True, exist_ok=True)

    def _emit(payload: dict) -> None:
        if on_progress is not None:
            on_progress(payload)

    staged = []
    planned = sum(_declared_size(item) for item in artifacts)
    count = len(artifacts)
    done = 0
    for index, item in enumerate(artifacts, 1):
        kind = item.get("kind")
        if kind not in ("app", "deps", "assets"):
            raise ManifestError(f"不支持的 artifact 类型: {kind}")
        target = root / kind
        size = _declared_size(item)
        done_before = done

        def _on_download(downloaded: int, file_total: int,
                         kind=kind, done_before=done_before, index=index) -> None:
            _emit({"event": "download", "kind": kind,
                   "downloaded": done_before + int(downloaded),
                   "total": planned, "current": int(downloaded),
                   "current_total": int(file_total or 0),
                   "done": done_before, "index": index, "count": count})

        zip_path = download_artifact(item, target,
                                     on_download=_on_download)
        _emit({"event": "extracting", "kind": kind, "index": index,
               "count": count, "downloaded": done_before + size,
               "total": planned, "done": done_before})
        unpacked = safe_extract_zip(zip_path, target / "unpacked")
        done = done_before + size
        _emit({"event": "extracted", "kind": kind, "index": index,
               "count": count, "downloaded": done, "total": planned,
               "done": done, "extracted": index})
        staged.append({"kind": kind, "id": item["id"],
                       "sha256": item["sha256"], "path": str(unpacked),
                       "size": item["size"]})
    installer_path = ""
    if installer:
        installer_size = _declared_size(installer)

        def _on_installer_download(downloaded: int, file_total: int) -> None:
            total = installer_size or int(file_total or 0)
            _emit({"event": "download", "kind": "installer",
                   "downloaded": int(downloaded), "total": total,
                   "current": int(downloaded),
                   "current_total": int(file_total or 0),
                   "done": 0, "index": 1, "count": 1})

        installer_path = str(stage_installer(
            installer, root / "installer",
            on_download=_on_installer_download))
    return {"txn": txn, "staging_dir": str(root),
            "artifacts": staged, "installer": installer_path}


__all__ = [
    "MAX_ARTIFACT_BYTES", "MAX_EXTRACTED_BYTES", "sha256_file",
    "download_file", "download_artifact", "safe_extract_zip", "stage_artifact",
    "stage_installer", "stage_update",
]
