# -*- coding: utf-8 -*-
"""pytest 收集入口：把 test_scene/verify_*.py 作为子进程逐个跑。

旧 `_run_verify_batch.py` 仍是兼容入口；这里只增加 pytest 的收集/报告能力：
- HEAVY 脚本默认被 `-m "not heavy"` 排除；
- KNOWN_STALE 用 xfail(strict=False)，修好后 XPASS 会提示；
- 每个脚本仍是独立子进程，保留原有隔离与退出码语义。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TEST_DIR = ROOT / "test_scene"
sys.path.insert(0, str(TEST_DIR))
from _run_verify_batch import HEAVY, KNOWN_STALE  # noqa: E402

SCRIPTS = sorted(p.name for p in TEST_DIR.glob("verify_*.py"))


def _params():
    params = []
    for name in SCRIPTS:
        marks = []
        if name in HEAVY:
            marks.append(pytest.mark.heavy)
        if name in KNOWN_STALE:
            marks.append(pytest.mark.xfail(reason="KNOWN_STALE：待修复", strict=False))
        params.append(pytest.param(name, marks=marks, id=name))
    return params


@pytest.mark.parametrize("script", _params())
def test_verify_script(script):
    env = dict(os.environ)
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    env.setdefault("XUAN_THEME_MODE", "light")
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(TEST_DIR / script)],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, (proc.stdout + proc.stderr)[-4000:]
