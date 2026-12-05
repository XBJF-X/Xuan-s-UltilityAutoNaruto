# -*- coding: utf-8 -*-
"""运行期计数器（**再导出**）。

实现位于 :mod:`backend.runtime.runtime_stats` —— 因为 `core/legacy` 需要打点
（Recognizer 记 OCR、OnnxOcr 记引擎构建），而架构不变量禁止 `core` 依赖 `services`。
本模块保留给 api / services / 回归脚本使用，符号与实现完全一致（同一批函数对象）。
"""
from backend.runtime.runtime_stats import (  # noqa: F401
    breakdown,
    emit_event,
    logger,
    note_engine_build,
    note_ocr,
    note_probe,
    note_release,
    note_worker,
    reset,
    snapshot,
)

__all__ = [
    "reset", "note_ocr", "note_engine_build", "note_probe", "note_release",
    "note_worker", "snapshot", "breakdown", "emit_event", "logger",
]
