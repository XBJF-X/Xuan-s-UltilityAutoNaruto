# -*- coding: utf-8 -*-
"""兼容门面：EmulatorController 已下沉到 ``backend.core.emulator_control``。

P3 模拟器权威层要求 core/legacy 不反向依赖 services；实现与测试的 monkeypatch
目标（``xp.run_hidden`` / ``run_mumu_manager_action``）保留为同一个模块对象。
"""
from __future__ import annotations

import sys

from backend.core import emulator_control as _core

sys.modules[__name__] = _core
