# -*- coding: utf-8 -*-
"""Windows WMI 查询兜底（防 WMI 服务卡死导致后端/SQLAlchemy 导入挂起）。

## 背景（2026-12-08 本机实测）

本机 `wmic` / WMI 查询被安全软件（VaultPlugin 等）拖到无限阻塞。Python 3.12 的
``platform._win32_ver()`` 会优先调用内置 ``_wmi.exec_query`` 查 WMI；SQLAlchemy 在
``sqlalchemy/util/compat.py`` 里调 ``platform.machine()``，于是**导入 SQLAlchemy 直接卡死**：

    import backend.main → backend/api/resource → backend/tools/resource_db
        → import sqlalchemy → platform.machine() → _wmi_query → 阻塞

表现就是：``python launcher.py`` 依赖/Qt 自检都通过，但后端 60 秒内起不来
（``log/backend.log`` 0 字节），launcher 报"后端在 60 秒内未就绪"。

## 处理

把 ``platform._wmi_query`` 换成抛 ``OSError`` 的实现，``platform`` 会自动回退到
``sys.getwindowsversion()`` + ``ver`` 命令（不依赖 WMI），版本信息仍然可用。
仅在 Windows 上生效、且只影响当前进程；可用环境变量 ``XUAN_WMI_FALLBACK=0`` 关闭。
"""
from __future__ import annotations

import logging
import os
import sys

_installed = False

ENV_OPT_OUT = "XUAN_WMI_FALLBACK"


def install_wmi_fallback() -> bool:
    """安装 WMI 兜底（幂等）。返回是否已处于兜底状态。

    只在 Windows 上生效；``XUAN_WMI_FALLBACK=0`` 可关闭（排障用）。
    """
    global _installed
    if _installed:
        return True
    if sys.platform != "win32":
        return False
    if os.environ.get(ENV_OPT_OUT, "1").strip() == "0":
        return False
    try:
        import platform
    except Exception:                                # pragma: no cover - 理论不进入
        return False
    if not hasattr(platform, "_wmi_query"):
        return False                                 # 非 3.12+ 或已无 WMI 路径

    def _wmi_query_disabled(*_args, **_kwargs):
        raise OSError("WMI query disabled by wmi_compat (broken WMI service)")

    platform._wmi_query = _wmi_query_disabled
    _installed = True
    logging.getLogger("WMI").info(
        "WMI 查询已禁用（platform 回退到 getwindowsversion/ver）："
        "防止 WMI 卡死导致 SQLAlchemy/后端导入挂起；设置 %s=0 可关闭",
        ENV_OPT_OUT)
    return True


def wmi_fallback_active() -> bool:
    return _installed


__all__ = ["install_wmi_fallback", "wmi_fallback_active", "ENV_OPT_OUT"]
