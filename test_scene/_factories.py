# -*- coding: utf-8 -*-
"""测试对象工厂（批次 E6）。

以前测试直接用 ``object.__new__(Cls)`` 绕过重依赖的 ``__init__``，散落在 30+ 个脚本里，
无法统一默认属性、也难以静态检查。现在集中到本模块：

    from _factories import bare_new
    svc = bare_new(SchedulerService, logger=..., _life_lock=threading.Lock())

只做"构造 + 赋值"，不隐藏初始化语义：调用方仍需显式补齐依赖。
"""
from __future__ import annotations

from typing import Any, TypeVar

T = TypeVar("T")


def bare_new(cls: type[T], **attrs: Any) -> T:
    """绕过 __init__ 构造对象，并设置调用方给出的显式属性。"""
    obj = object.__new__(cls)
    for name, value in attrs.items():
        setattr(obj, name, value)
    return obj


__all__ = ["bare_new"]
