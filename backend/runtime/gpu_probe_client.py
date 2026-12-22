# -*- coding: utf-8 -*-
"""DirectML 探测客户端（A3）：把"建 DML 会话"这件事丢给子进程做。

## 为什么
DirectML 的 device / D3D12 堆是**进程级**的：进程内建一次探测会话，即使
`del session`，实测仍常驻 +66~91MB 且永不归还（本项目 2026-12-05 实测：
`probe_dml(#0)` = +90.8MB，#1 再 +34.1MB）。而设置页只是想"看看这块卡能不能用"。

## 做法
起一个短命子进程 `python -m backend.workers.ocr_worker --mode=probe --index N`，
它建会话、打印一行 JSON、立刻退出 → 设备/堆随进程销毁由系统回收，主进程 0 成本。
子进程启动 + 建会话约 0.2~0.8s（只发生在真正需要探测时）。

## 失败语义
超时 / 非零退出 / 输出无法解析 → 返回 `None`（= "未探测"），**绝不**返回 False
冒充"不可用"（那会把一块好卡判死）。调用方据 None 决定是否退回进程内探测。
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import xuan_process as xp

logger = logging.getLogger("OCRDevice")

DEFAULT_TIMEOUT = 20.0

def _project_root() -> Path:
    """L-10：dev/打包统一经 app_paths 的当前 app 根定位（不在打包时落盘）。"""
    from backend.runtime.app_paths import app_root
    return Path(app_root())


def _worker_cmd(index: int) -> list:
    # 用 -c 引导（不用 -m）：安装版解释器是便携式 Python + python312._pth，
    # 处于隔离模式，cwd/PYTHONPATH 都不进 sys.path，-m 会找不到 backend 包。
    from backend.runtime.worker_launch import worker_argv
    return worker_argv(sys.executable,
                       ["--mode=probe", "--index", str(int(index))])


def _worker_env() -> Dict[str, str]:
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    pythonpath = env.get("PYTHONPATH") or ""
    root = str(_project_root())
    if root not in pythonpath.split(os.pathsep):
        env["PYTHONPATH"] = root + (os.pathsep + pythonpath if pythonpath else "")
    return env


def _parse_payload(stdout: bytes) -> Optional[Dict[str, Any]]:
    """取最后一行可解析的 JSON（子进程可能打印初始化日志）。"""
    text = (stdout or b"").decode("utf-8", errors="replace")
    for line in reversed([ln.strip() for ln in text.splitlines() if ln.strip()]):
        try:
            data = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None


def probe_dml_isolated(index: int, timeout: float = DEFAULT_TIMEOUT) -> Optional[bool]:
    """在子进程里探测某一 DXGI 下标上的 DirectML；不可探测时返回 None。"""
    try:
        proc = xp.run_hidden(
            _worker_cmd(index),
            cwd=str(_project_root()),
            env=_worker_env(),
            capture_output=True,
            timeout=max(1.0, float(timeout)),
        )
    except xp.subprocess.TimeoutExpired:
        logger.warning("OCR 子进程探测超时（#%d，%.0fs），按未探测处理", index, timeout)
        return None
    except Exception as e:
        logger.debug("OCR 子进程探测启动失败（#%d）: %s", index, e)
        return None
    if proc.returncode != 0:
        logger.debug("OCR 子进程探测异常退出（#%d, code=%s）: %s", index,
                     proc.returncode, (proc.stderr or b"")[-400:])
        return None
    payload = _parse_payload(proc.stdout)
    if payload is None:
        logger.debug("OCR 子进程探测输出无法解析（#%d）: %s", index,
                     (proc.stdout or b"")[-400:])
        return None
    dml = payload.get("dml")
    return dml if isinstance(dml, bool) else None


__all__ = ["probe_dml_isolated", "DEFAULT_TIMEOUT"]
