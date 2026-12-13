# -*- coding: utf-8 -*-
"""旧版 Xuan 程序文件安全清理。

红线：
- 只在旧 Xuan 安装根内部操作；
- 只用 allowlist 删除已知旧版本路径；
- 不删除未知用户文件；
- 不跟随符号链接/junction；
- 不调用旧卸载器，不执行旧目录中的脚本。
"""
from __future__ import annotations

import logging
import shutil
from pathlib import Path

logger = logging.getLogger("LegacyCleanup")

#: V18 新目录/文件，任何情况下都不能被旧文件清理删除
PROTECTED_TOP_LEVEL = {
    "app", "runtime", "deps", "assets", "data", "state", "cache",
    "Xuan.exe", "_internal",
}

#: 旧版本中已知的程序目录（相对旧安装根）
LEGACY_DELETE_DIRS = (
    "backend",
    "ui",
    "bin",
    "src",
    "config",
    "log",
    "update_packages",
    ".update_backup",
    ".update_tmp",
    ".venv",
    ".venv-build",
    "build",
    "del",
    "archive",
    "node_modules",
    "venv",
    "docs",
    "test_scene",
    "scripts",
)

#: 旧版本中已知的程序文件
LEGACY_DELETE_FILES = (
    "setting.ini",
    "setting.ini.bak",
    "version.json",
    "_version.py",
    "_build_info.py",
    "MIN_RELEASE_TAG",
    "launcher.py",
    "start_backend.bat",
    "start_frontend.bat",
    "rollback.bat",
)

#: 旧 _internal 内可清理的目录（V18 bootstrap 自己的 _internal 要保留）
LEGACY_INTERNAL_DIRS = ("venv",)


def _is_linklike(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(is_junction and is_junction())
    except OSError:
        return True


def _safe_target(root: Path, path: Path,
                 allow_legacy_internal: bool = False) -> bool:
    """路径必须在旧根内，且不是保护项/链接。"""
    try:
        resolved_root = root.resolve()
        resolved = path.resolve()
    except OSError:
        return False
    if not (resolved == resolved_root or resolved.is_relative_to(resolved_root)):
        return False
    if resolved == resolved_root:
        return False
    try:
        rel = resolved.relative_to(resolved_root)
    except ValueError:
        return False
    first = rel.parts[0] if rel.parts else ""
    if first in PROTECTED_TOP_LEVEL:
        # 旧版 bootstrap 的 _internal/venv 是旧运行时；V18 的 _internal
        # 自身仍要保留，只允许清理这一层已知子目录。
        if allow_legacy_internal and rel.parts[:2] == ("_internal", "venv"):
            return True
        return False
    return True


def _remove(path: Path, root: Path,
            allow_legacy_internal: bool = False) -> bool:
    if not path.exists():
        return False
    if not _safe_target(root, path, allow_legacy_internal):
        logger.warning("拒绝清理越界/保护路径: %s", path)
        return False
    if _is_linklike(path):
        logger.warning("拒绝清理符号链接/junction: %s", path)
        return False
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
        logger.info("已清理旧版本文件: %s", path)
        return True
    except Exception as e:
        logger.warning("清理旧版本文件失败 %s: %s", path, e)
        return False


def cleanup_legacy(legacy_root: str | Path,
                   install_root: str | Path | None = None) -> dict:
    """按 allowlist 清理旧安装根中的程序文件。返回统计。"""
    root = Path(legacy_root)
    install = Path(install_root) if install_root else root
    if not root.is_dir():
        return {"ok": False, "removed": 0, "errors": ["legacy root 不存在"]}
    if root.resolve() != install.resolve():
        # 新布局和旧根不同：只允许清理传入的旧根
        pass
    removed = 0
    failed = 0
    removed_paths: list[str] = []
    for name in LEGACY_DELETE_DIRS:
        path = root / name
        if path.exists():
            if _remove(path, root):
                removed += 1
                removed_paths.append(name)
            else:
                failed += 1
    for name in LEGACY_DELETE_FILES:
        path = root / name
        if path.exists():
            if _remove(path, root):
                removed += 1
                removed_paths.append(name)
            else:
                failed += 1
    # 旧 bootstrap 内嵌 runtime 目录；V18 的 bootstrap 自己另有 runtime/
    internal = root / "_internal"
    if internal.is_dir() and not _is_linklike(internal):
        for name in LEGACY_INTERNAL_DIRS:
            path = internal / name
            if path.exists():
                if _remove(path, root, allow_legacy_internal=True):
                    removed += 1
                    removed_paths.append(f"_internal/{name}")
                else:
                    failed += 1
    return {
        "ok": failed == 0,
        "removed": removed,
        "failed": failed,
        "removed_paths": removed_paths,
        "legacy_root": str(root),
    }


__all__ = ["PROTECTED_TOP_LEVEL", "LEGACY_DELETE_DIRS",
           "LEGACY_DELETE_FILES", "cleanup_legacy"]
