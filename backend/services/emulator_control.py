# -*- coding: utf-8 -*-
"""兼容门面：EmulatorController 已下沉到 ``backend.core.emulator_control``。

P3 模拟器权威层要求 core/legacy 不反向依赖 services；实现与测试的 monkeypatch
目标（``xp.run_hidden`` / ``run_mumu_manager_action``）转发到同一个 core 实现。

2026-12-28：不再在模块执行中把 ``sys.modules[__name__]`` 替换成 core 对象。
多个线程首次同时 import 时，旧写法会让其中一个线程拿到尚未完成替换的
门面模块（``cannot import name 'EmulatorController' ...``）。保留同名门面模块，
通过属性转发让读取与 monkeypatch 写入仍落到真正的 core 模块。
"""
from __future__ import annotations

import sys
import types

from backend.core import emulator_control as _core


class _ForwardingModule(types.ModuleType):
    """旧导入路径门面：属性读取/写入与 core 模块保持联动。"""

    def __getattr__(self, name: str):
        return getattr(_core, name)

    def __setattr__(self, name: str, value) -> None:
        super().__setattr__(name, value)
        if not (name.startswith("__") and name.endswith("__")):
            setattr(_core, name, value)

    def __delattr__(self, name: str) -> None:
        if name.startswith("__") and name.endswith("__"):
            super().__delattr__(name)
            return
        super().__delattr__(name)
        if hasattr(_core, name):
            delattr(_core, name)

    def __dir__(self):
        return sorted(set(super().__dir__()) | set(dir(_core)))


sys.modules[__name__].__class__ = _ForwardingModule
__all__ = list(getattr(_core, "__all__", ()))
