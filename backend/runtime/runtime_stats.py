# -*- coding: utf-8 -*-
"""运行期计数器：为 System.log 的事件采样与 `breakdown=` 提供"只读内存、零扫描"的量化状态。

> **为什么放在 runtime/**：core / core.legacy 需要打点（Recognizer 记 OCR、OnnxOcr 记引擎构建），
> 而架构不变量禁止 core 依赖 services。实现放 runtime（内层可依赖），services 里只做再导出。

## 为什么需要（v0.18.1 内存优化 E 项）
`System.log` 原来只有 30s 一次的合计行。一次 +90MB 的 DML 探测、一次 +48MB 的 OCR，
在时间轴上就是"一格跳一格"，**没有因果标签** → 事后只能靠读代码猜时间点。

本模块只做**计数**（整数加法，成本可忽略），把"谁、做了什么、多大"记录在内存里；
出问题时由 `SystemMonitor.sample(tag, extra=...)` 拼进一行日志。

## 三个原则
1. **不在热路径里做 IO/扫描**：只累加整数，绝不调用 psutil；
2. **线程安全**：OCR 可能被多个配置的调度线程并发调用（引擎内部有锁，但计数器也要）；
3. **可清零**：`reset()` 供离线回归使用，不影响生产语义。

## 字段语义
| 计数 | 含义 |
|---|---|
| ocr_calls / ocr_pixels | 累计 OCR 次数 / 累计送检像素（W×H 之和） |
| ocr_max_roi / ocr_max_area | 见过的最大 ROI（"WxH"）与面积（决定 arena 高水位） |
| ocr_enhance | 增强级（expand/otsu/clahe）触发次数 |
| engine_builds / engine_built_at | OCR 引擎构建次数与最后一次时间戳 |
| probe_count / probe_last / probe_skipped | DirectML 真实探测次数 / 最后结果 / 因 CPU 模式跳过次数 |
| release_count / release_last / released_bytes | 资源释放次数 / 原因 / 释放前后 RSS 差（正数=回收量） |
| worker_state / worker_pid | OCR 子进程状态（F 项接入后由 client 更新） |
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Dict, Optional

logger = logging.getLogger(__name__)

_lock = threading.Lock()

_state: Dict[str, object] = {
    # OCR 调用
    "ocr_calls": 0,
    "ocr_pixels": 0,
    "ocr_max_w": 0,
    "ocr_max_h": 0,
    "ocr_max_area": 0,
    "ocr_enhance": 0,
    # 引擎
    "engine_builds": 0,
    "engine_built_at": 0.0,
    # 设备探测
    "probe_count": 0,
    "probe_last": "",
    "probe_skipped": 0,
    # 资源释放
    "release_count": 0,
    "release_last": "",
    "released_bytes": 0,
    # 子进程（F）
    "worker_state": "off",
    "worker_pid": 0,
}


def reset() -> None:
    """清零全部计数（仅供离线回归）。"""
    with _lock:
        _state.update({
            "ocr_calls": 0, "ocr_pixels": 0, "ocr_max_w": 0, "ocr_max_h": 0,
            "ocr_max_area": 0, "ocr_enhance": 0, "engine_builds": 0, "engine_built_at": 0.0,
            "probe_count": 0, "probe_last": "", "probe_skipped": 0,
            "release_count": 0, "release_last": "", "released_bytes": 0,
            "worker_state": "off", "worker_pid": 0,
        })


def note_ocr(width: object, height: object, enhance: int = 0) -> None:
    """记一次 OCR：累计次数/像素，并更新"最大 ROI"（决定 arena 高水位）。"""
    try:
        w = max(0, int(width or 0))
        h = max(0, int(height or 0))
    except (TypeError, ValueError):
        w = h = 0
    with _lock:
        _state["ocr_calls"] = int(_state["ocr_calls"]) + 1
        _state["ocr_pixels"] = int(_state["ocr_pixels"]) + w * h
        if w * h > int(_state["ocr_max_area"]):
            _state["ocr_max_area"] = w * h
            _state["ocr_max_w"] = w
            _state["ocr_max_h"] = h
        if enhance:
            _state["ocr_enhance"] = int(_state["ocr_enhance"]) + 1


def note_engine_build() -> None:
    """记一次 OCR 引擎构建/重建（含设备信息由调用方写日志）。"""
    with _lock:
        _state["engine_builds"] = int(_state["engine_builds"]) + 1
        _state["engine_built_at"] = time.time()


def note_probe(index: Optional[int] = None, ok: Optional[bool] = None,
               skipped: str = "") -> None:
    """记一次设备探测；`skipped` 非空表示"按策略没探"（如 CPU 模式），不增加真实探测数。"""
    with _lock:
        if skipped:
            _state["probe_skipped"] = int(_state["probe_skipped"]) + 1
            _state["probe_last"] = f"skipped:{skipped}"
            return
        _state["probe_count"] = int(_state["probe_count"]) + 1
        mark = "true" if ok else ("false" if ok is not None else "unknown")
        _state["probe_last"] = f"#{index}:{mark}" if index is not None else mark


def note_release(reason: str, freed_bytes: int = 0) -> None:
    """记一次资源释放（`freed_bytes` 为释放前后 RSS 差，正数表示回收了）。"""
    with _lock:
        _state["release_count"] = int(_state["release_count"]) + 1
        _state["release_last"] = str(reason or "")[:40]
        _state["released_bytes"] = int(_state["released_bytes"]) + max(0, int(freed_bytes or 0))


def note_worker(state: str, pid: int = 0) -> None:
    """记 OCR 子进程状态：off / starting / alive / restarting / circuit_open。"""
    with _lock:
        _state["worker_state"] = str(state or "off")
        _state["worker_pid"] = int(pid or 0)


def snapshot() -> Dict[str, object]:
    """取一份副本（避免调用方拿到锁内可变对象）。"""
    with _lock:
        return dict(_state)


def breakdown(prefix: str = "", **extra: object) -> str:
    """拼 `breakdown=` 的一行文本：`<prefix> calls=.. pixels=.. max_roi=.. engine=.. probes=.. released=.. worker=..`。

    Args:
        prefix: 前缀（如 `"sg=200/445 ocr=CPU"`），留空则不加
        extra: 额外/覆盖字段（同名键覆盖，避免同一行出现两个 `worker=`）
    """
    s = snapshot()
    max_area = int(s["ocr_max_area"])
    max_roi = f'{int(s["ocr_max_w"])}x{int(s["ocr_max_h"])}' if max_area else "-"
    fields: Dict[str, object] = {
        "calls": int(s["ocr_calls"]),
        "pixels": int(s["ocr_pixels"]),
        "max_roi": max_roi,
        "enhance": int(s["ocr_enhance"]),
        "engine": int(s["engine_builds"]),
        "probes": int(s["probe_count"]),
        "probe_skipped": int(s["probe_skipped"]),
        "released": int(s["release_count"]),
        "worker": s["worker_state"],
    }
    for key, value in extra.items():   # 覆盖（如 worker=alive、worker=circuit_open）
        fields[str(key)] = value
    body = " ".join(f"{k}={v}" for k, v in fields.items())
    return f"{prefix} {body}".strip() if prefix else body


def emit_event(tag: str, prefix: str = "", **extra: object) -> bool:
    """落一条事件采样到 System.log（惰性导入，避免与 system_monitor 循环依赖）。

    Args:
        tag: 事件标签（`ocr:init` / `probe:dml` / `resources:release` …）
        prefix: breakdown 前缀（如 `"sg=200场景/445元素"`）
        extra: breakdown 额外字段（如 `worker="alive"`）

    Returns:
        是否成功写入（失败只留 DEBUG，绝不影响主流程）
    """
    try:
        from backend.services.system_monitor import get_system_monitor
        text = breakdown(prefix, **extra)
        get_system_monitor().sample(tag, extra_text=text)
        return True
    except Exception as e:
        logger.debug("事件采样失败（忽略） tag=%s: %s", tag, e)
        return False


__all__ = [
    "reset", "note_ocr", "note_engine_build", "note_probe", "note_release",
    "note_worker", "snapshot", "breakdown", "emit_event",
]
