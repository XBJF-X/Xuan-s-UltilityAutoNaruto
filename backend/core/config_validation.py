# -*- coding: utf-8 -*-
"""配置只读校验（2026-12 架构审阅 D1 第一步）。

不阻断加载：只报告 DefaultConfig 里有、用户配置缺失的键；供
``GET /api/configs/{id}/validate`` 诊断"静默默认值"类问题。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from backend.utils import get_real_path


def _default_config() -> dict:
    path = Path(get_real_path("src/DefaultConfig.json"))
    return json.loads(path.read_text(encoding="utf-8"))


def _walk(default: Any, actual: Any, path: str, issues: list[str]) -> None:
    if isinstance(default, dict):
        if not isinstance(actual, dict):
            issues.append(f"{path}: 期望对象，实际 {type(actual).__name__}")
            return
        for key, value in default.items():
            child = f"{path}.{key}" if path else str(key)
            if key not in actual:
                issues.append(f"{child}: 缺失")
            else:
                _walk(value, actual[key], child, issues)


def validate_config(setting_dics: dict | None,
                    default: dict | None = None) -> list[str]:
    """返回配置缺失/类型不一致的键路径（空列表=结构完整）。"""
    if not isinstance(setting_dics, dict):
        return ["<root>: 配置不是对象"]
    try:
        default = default if default is not None else _default_config()
    except Exception as e:
        return [f"<default>: 无法读取 DefaultConfig: {e}"]
    issues: list[str] = []
    _walk(default, setting_dics, "", issues)
    return issues


__all__ = ["validate_config"]
