# -*- coding: utf-8 -*-
"""OCR 资源生命周期（B+F 项）：谁在用、能不能放、放完怎么重建。

## 为什么
OCR 引擎（CPU +76~80MB、arena 最多 +257MB；DML 一次性 +113~298MB）一旦建好就活到进程结束：
停止调度器**只掉 20~45MB**（子进程退出），因为没人去释放它。方案 B 定的是
"零活跃调度器 + 30s 宽限 → 释放"，方案 F 进一步把推理搬进子进程，于是"释放"= 杀进程。

## 语义
- **acquire/release（引用计数）**：调度器 start / 资源页执行匹配或 OCR 期间持有；
- **note_scheduler(id, running)**：记录哪些调度器在跑（避免 runtime 反向依赖 api 层）；
- **maybe_release(reason, force)**：同时满足"无运行中调度器 + 无持有者 + 过宽限期"
  才动手：先杀 worker（DML 也回收），再 reset 进程内兜底引擎，最后 gc；
- **宽限期由 SystemMonitor 的 30s 采样驱动**（不新起线程），与周期采样同频。

## 观测
每次释放都落一条 `resources:release` 事件（含 worker/engine/rss 变化），
并用 runtime_stats.note_release 累计回收量。
"""
from __future__ import annotations

import enum
import gc
import logging
import sys
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Optional

logger = logging.getLogger("ocr_runtime")

GRACE_SECONDS = 30.0


class OcrRuntimeStatus(enum.Enum):
    """OCR 运行时是否仍被调度器/持有者占用（单一汇总状态）。"""

    IDLE = "idle"
    BUSY = "busy"

_lock = threading.RLock()
_owners: Dict[str, int] = {}
_running_schedulers: set = set()
_last_use = 0.0


def _now() -> float:
    return time.time()


def _mb(value: float) -> float:
    return round(float(value) / 1048576.0, 1)


def _rss_mb() -> Optional[float]:
    """当前进程 RSS（MB）；没有 psutil 时返回 None（不影响释放动作）。"""
    try:
        import os
        import psutil
        return psutil.Process(os.getpid()).memory_info().rss / 1048576.0
    except Exception as e:
        logger.debug("读取 RSS 失败（忽略）: %s", e)
        return None


# ---------------------------------------------------------------- 引用计数

def acquire(owner: str) -> None:
    """登记一个"正在用 OCR"的持有者（调度器 / 资源页）。"""
    global _last_use
    owner = str(owner or "unknown")
    with _lock:
        _owners[owner] = _owners.get(owner, 0) + 1
        _last_use = _now()


def release(owner: str) -> None:
    """与 acquire 配对（异常路径也要调用，建议 finally）。"""
    global _last_use
    owner = str(owner or "unknown")
    with _lock:
        count = _owners.get(owner, 0)
        if count <= 1:
            _owners.pop(owner, None)
        else:
            _owners[owner] = count - 1
        _last_use = _now()


def note_scheduler(config_id: str, running: bool) -> None:
    """记录调度器启停（用于"零活跃调度器"判定）。"""
    global _last_use
    config_id = str(config_id or "unknown")
    with _lock:
        if running:
            _running_schedulers.add(config_id)
        else:
            _running_schedulers.discard(config_id)
        _last_use = _now()


def has_running_scheduler() -> bool:
    with _lock:
        return bool(_running_schedulers)


def runtime_status() -> OcrRuntimeStatus:
    """汇总状态：有运行中调度器或持有者即 BUSY。"""
    with _lock:
        busy = bool(_running_schedulers) or any(v > 0 for v in _owners.values())
    return OcrRuntimeStatus.BUSY if busy else OcrRuntimeStatus.IDLE


@contextmanager
def scheduler_lease(config_id: str):
    """调度器启动/停止的 OCR 活跃租约（异常路径也保证释放）。"""
    note_scheduler(config_id, True)
    try:
        yield
    finally:
        note_scheduler(config_id, False)


def snapshot() -> Dict[str, Any]:
    with _lock:
        owners = dict(_owners)
        running = sorted(_running_schedulers)
        idle_for = (_now() - _last_use) if _last_use else None
    return {
        "owners": owners,
        "owners_total": sum(owners.values()),
        "running_schedulers": running,
        "status": ("busy" if (running or any(v > 0 for v in owners.values()))
                   else "idle"),
        "idle_seconds": None if idle_for is None else round(idle_for, 1),
        "grace_seconds": GRACE_SECONDS,
    }


def is_idle(grace: float = GRACE_SECONDS) -> bool:
    """无运行中调度器、无持有者、且已过宽限期。"""
    with _lock:
        if _running_schedulers or any(v > 0 for v in _owners.values()):
            return False
        if not _last_use:
            return True
        return (_now() - _last_use) >= max(0.0, float(grace))


# ---------------------------------------------------------------- 释放

def _drop_in_process_engine() -> bool:
    """丢掉进程内兜底 OCR 引擎（只有真的建过才动）。"""
    module = sys.modules.get("backend.core.legacy.OnnxOcr")
    if module is None:
        return False
    try:
        status = module.get_ocr_device_status()
    except Exception as e:
        logger.debug("读取 OCR 引擎状态失败（忽略）: %s", e)
        return False
    if not status.get("engine_loaded"):
        return False
    try:
        module.reset_shared_onnx_ocr()
        return True
    except Exception as e:
        logger.warning("释放进程内 OCR 引擎失败（忽略）: %s", e)
        return False


def maybe_release(reason: str = "manual", force: bool = False) -> Dict[str, Any]:
    """满足条件时释放 OCR 资源；force=True 忽略"忙碌/宽限期"判定（退出路径用）。"""
    state = snapshot()
    if not force:
        if state["owners_total"] > 0 or state["running_schedulers"]:
            return {**state, "released": False, "why": "busy", "reason": reason}
        idle = state["idle_seconds"]
        if idle is not None and idle < GRACE_SECONDS:
            return {**state, "released": False, "why": "grace",
                    "wait_seconds": round(GRACE_SECONDS - idle, 1), "reason": reason}

    before = _rss_mb()
    worker_stopped = False
    try:
        from backend.runtime.ocr_worker_client import shutdown_ocr_worker
        worker_stopped = bool(shutdown_ocr_worker())
    except Exception as e:
        logger.warning("停止 OCR 子进程失败（忽略）: %s", e)
    engine_dropped = _drop_in_process_engine()
    if not worker_stopped and not engine_dropped:
        # 没有任何可释放的东西：不落事件、不记回收量（否则每 30s 一条噪音）
        return {"released": False, "why": "nothing_to_release", "worker": False,
                "engine": False, "freed_mb": 0.0, "reason": reason,
                "rss_before_mb": _mb(before or 0), "rss_after_mb": _mb(before or 0)}
    freed_mb = 0.0
    after = before
    if worker_stopped or engine_dropped:
        gc.collect()
        after = _rss_mb()
        if before is not None and after is not None and before > after:
            freed_mb = round(before - after, 1)

    try:
        from backend.runtime import runtime_stats
        runtime_stats.note_release(reason, int(freed_mb * 1048576))
        runtime_stats.emit_event(
            "resources:release", f"reason={reason}",
            worker="stopped" if worker_stopped else "none",
            engine="reset" if engine_dropped else "none",
            freed_mb=freed_mb)
    except Exception as e:
        logger.debug("记录释放事件失败（忽略）: %s", e)

    released = bool(worker_stopped or engine_dropped)
    logger.info("OCR 资源释放（reason=%s）：worker=%s engine=%s rss=%s→%sMB（回收 %sMB）",
                reason, "stopped" if worker_stopped else "none",
                "reset" if engine_dropped else "none",
                _mb(before or 0), _mb(after or 0), freed_mb)
    return {"released": released, "worker": worker_stopped, "engine": engine_dropped,
            "rss_before_mb": _mb(before or 0), "rss_after_mb": _mb(after or 0),
            "freed_mb": freed_mb, "reason": reason}


def reset_for_tests() -> None:
    """清空计数（仅供离线回归）。"""
    global _last_use
    with _lock:
        _owners.clear()
        _running_schedulers.clear()
        _last_use = 0.0


__all__ = [
    "GRACE_SECONDS", "acquire", "release", "note_scheduler", "has_running_scheduler",
    "snapshot", "is_idle", "maybe_release", "reset_for_tests",
]
