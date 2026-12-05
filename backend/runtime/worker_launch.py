# -*- coding: utf-8 -*-
"""worker 子进程的统一启动方式（开发 / 打包 / 隔离模式都成立）。

## 为什么不用 -m
安装版解释器带 `python312._pth`（便携式 Python），**会进入隔离模式**：
`PYTHONPATH` 与 cwd 都不进 sys.path，于是 `python -m backend.workers.ocr_worker` 会报
`ModuleNotFoundError: No module named 'backend'`（已在 build/release 产物上实测）。

## 做法
用 `-c` 引导：先 `sys.path.insert(0, <项目根>)`，再调 worker 的 main(argv)。
这样与解释器是否隔离、cwd 在哪、是否改名副本都无关。
"""
from __future__ import annotations

from pathlib import Path
from typing import Sequence

_BOOTSTRAP = (
    "import sys; sys.path.insert(0, {root!r}); "
    "from backend.workers.ocr_worker import main; sys.exit(main({args!r}))"
)


def project_root() -> str:
    """项目根（backend/runtime/worker_launch.py → 上三级）。"""
    return str(Path(__file__).resolve().parents[2])


def worker_argv(exe: str, args: Sequence[str], root: str = "") -> list:
    """构造 worker 启动命令：`<exe> -c "<引导代码>"`。"""
    code = _BOOTSTRAP.format(root=str(root or project_root()), args=[str(a) for a in args])
    return [str(exe), "-c", code]


__all__ = ["worker_argv", "project_root"]
