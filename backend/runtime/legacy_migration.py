# -*- coding: utf-8 -*-
"""V17 -> V18 用户数据迁移（仅配置/设置）。

约束：
- 只读取旧 Xuan 安装根内的 ``config/Config_*.json`` 与 ``setting.ini``；
- 旧 database 不迁移（V18 自带 database 永远覆盖）；
- 旧截图/日志不迁移；
- 迁移失败的配置不清理旧文件；
- 所有写入都在 V18 的 ``data/`` 内；
- 清理由 legacy_cleanup 单独执行，且只允许旧安装根内部。
"""
from __future__ import annotations

import configparser
import json
import logging
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.runtime import app_paths

logger = logging.getLogger("LegacyMigration")

MIGRATION_DIR_NAME = "migration"
MIGRATION_FROM = "v17"
CONFIG_GLOB = "Config_*.json"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_json(path: Path, payload: dict) -> None:
    _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _load_legacy_config(path: Path) -> tuple[dict | None, str]:
    """读取主配置；损坏时尝试同名 .bak。返回 (data, error)。"""
    for candidate in (path, path.with_name(path.name + ".bak")):
        if not candidate.is_file():
            continue
        try:
            data = _read_json(candidate)
            if not isinstance(data, dict):
                raise ValueError("顶层不是对象")
            return data, ""
        except Exception as e:
            logger.warning("读取旧配置失败 %s: %s", candidate, e)
    return None, "配置无法解析，且没有可用的 .bak"


def find_legacy_root(install_root: Path | None = None,
                     explicit: str | Path | None = None) -> Path | None:
    """定位 V17 安装根（只看给定目录/注册表，不递归扫描磁盘）。"""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    base = Path(install_root) if install_root else app_paths.install_root()
    candidates.append(base)
    # 旧安装器注册表键（用户级）
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Xuan\Xuan") as key:
                value, _ = winreg.QueryValueEx(key, "InstallLocation")
                if value:
                    candidates.append(Path(str(value)))
        except OSError:
            pass
    seen: set[str] = set()
    for candidate in candidates:
        try:
            root = candidate.resolve()
        except OSError:
            continue
        key = os.path.normcase(str(root))
        if key in seen or not root.is_dir():
            continue
        seen.add(key)
        if (root / "config").is_dir() or (root / "setting.ini").is_file():
            return root
    return None


def _merge_setting(old_path: Path, default_path: Path, target: Path) -> dict:
    """旧设置优先，V18 默认值补齐；未知旧键保留。"""
    merged = configparser.ConfigParser()
    if default_path.is_file():
        merged.read(default_path, encoding="utf-8")
    if old_path.is_file():
        old = configparser.ConfigParser()
        old.read(old_path, encoding="utf-8")
        for section in old.sections():
            if not merged.has_section(section):
                merged.add_section(section)
            for key, value in old.items(section):
                merged.set(section, key, value)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        merged.write(f)
    os.replace(tmp, target)
    return {section: list(merged[section].keys()) for section in merged.sections()}


def _default_setting_path(root: Path) -> Path:
    """V18 默认 setting 在 active app slot；旧安装回退到 root/src。"""
    try:
        state = json.loads((root / "state" / "install.json").read_text(encoding="utf-8"))
        slot = str((state.get("active") or {}).get("app") or "")
        if slot:
            path = root / "app" / "versions" / slot / "src" / "DefaultSetting.ini"
            if path.is_file():
                return path
    except Exception:
        pass
    return root / "src" / "DefaultSetting.ini"


def _backup_tree(src: Path, dst: Path) -> int:
    if not src.exists():
        return 0
    if dst.exists():
        shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst)
    return sum(1 for p in dst.rglob("*") if p.is_file())


def migrate_legacy_data(install_root: Path | None = None,
                        legacy_root: str | Path | None = None) -> dict:
    """执行迁移（幂等）。返回状态字典。"""
    root = Path(install_root) if install_root else app_paths.install_root()
    migration_root = root / "data" / MIGRATION_DIR_NAME / MIGRATION_FROM
    state_dir = root / "state"
    state_file = state_dir / "migration.json"
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)

    old = find_legacy_root(root, legacy_root)
    if old is None:
        return {"ok": True, "status": "no_legacy", "legacy_root": ""}
    if old == root:
        # 同一根目录：旧 config/setting 已在新安装根下，继续迁移
        pass

    backup_dir = migration_root
    backup_dir.mkdir(parents=True, exist_ok=True)
    legacy_config_dir = old / "config"
    target_config_dir = data_dir / "config"
    target_config_dir.mkdir(parents=True, exist_ok=True)

    errors: list[str] = []
    migrated: list[str] = []
    unknown_configs: list[str] = []

    backup_config = backup_dir / "config"
    _backup_tree(legacy_config_dir, backup_config)
    if (old / "setting.ini").is_file():
        backup_dir.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(old / "setting.ini", backup_dir / "setting.ini")
        except OSError as e:
            errors.append(f"备份 setting.ini 失败: {e}")

    # 1. 旧配置
    if legacy_config_dir.is_dir():
        for src in sorted(legacy_config_dir.glob(CONFIG_GLOB)):
            if not src.is_file():
                continue
            data, err = _load_legacy_config(src)
            if data is None:
                errors.append(f"{src.name}: {err}")
                unknown_configs.append(str(src))
                continue
            dst = target_config_dir / src.name
            if dst.exists():
                # 已有 V18 配置：以新配置为准，旧文件只留在备份里
                logger.info("目标配置已存在，跳过覆盖: %s", dst)
                continue
            try:
                _atomic_write_json(dst, data)
                migrated.append(src.name)
            except Exception as e:
                errors.append(f"写入 {src.name} 失败: {e}")

    # 2. setting.ini
    default_setting = _default_setting_path(root)
    target_setting = data_dir / "setting.ini"
    setting_migrated = False
    if (old / "setting.ini").is_file():
        try:
            _merge_setting(old / "setting.ini", default_setting, target_setting)
            setting_migrated = True
        except Exception as e:
            errors.append(f"迁移 setting.ini 失败: {e}")

    # 任一配置迁移错误都阻断清理：用户配置优先，宁可保留旧文件
    status = "failed" if errors else "validated"
    payload = {
        "schema": 1,
        "from": MIGRATION_FROM,
        "status": status,
        "legacy_root": str(old),
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "config_files": len(migrated),
        "config_errors": errors,
        "setting_migrated": setting_migrated,
        "backup_dir": str(backup_dir),
        "database_migrated": False,
        "screenshots_migrated": False,
    }
    _atomic_write_json(state_file, payload)
    if status == "validated":
        logger.info("V17 配置迁移完成：%d 个配置，setting=%s",
                    len(migrated), setting_migrated)
    else:
        logger.error("V17 配置迁移存在错误：%s", errors)
    return {"ok": status == "validated", **payload}


def load_migration_state(install_root: Path | None = None) -> dict:
    root = Path(install_root) if install_root else app_paths.install_root()
    path = root / "state" / "migration.json"
    if not path.is_file():
        return {}
    try:
        data = _read_json(path)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def mark_cleaned(install_root: Path | None = None) -> None:
    root = Path(install_root) if install_root else app_paths.install_root()
    state = load_migration_state(root)
    if not state:
        return
    state["status"] = "cleaned"
    state["cleaned_at"] = datetime.now().isoformat(timespec="seconds")
    _atomic_write_json(root / "state" / "migration.json", state)


__all__ = [
    "MIGRATION_FROM", "find_legacy_root", "migrate_legacy_data",
    "load_migration_state", "mark_cleaned",
]
