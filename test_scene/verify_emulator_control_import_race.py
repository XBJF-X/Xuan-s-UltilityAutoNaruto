# -*- coding: utf-8 -*-
"""回归：emulator_control 兼容门面在并发首次导入时不得丢失 EmulatorController。

2026-12-28 日志：三个 launch-chain 并发首次导入
``from backend.services.emulator_control import EmulatorController``，Config_2
在 11:11:24 报 ImportError；模块缓存后重试成功。旧门面在模块执行中替换
``sys.modules[__name__]``，另一线程可拿到未完成替换的旧模块对象。
"""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

_PROBE = r'''
import gc
import os
import sys
import threading
import time

sys.path.insert(0, os.getcwd())
import backend
import backend.core
import backend.services


def unload():
    for name in ("backend.services.emulator_control", "backend.core.emulator_control"):
        sys.modules.pop(name, None)
    for pkg, attr in ((backend.services, "emulator_control"), (backend.core, "emulator_control")):
        try:
            delattr(pkg, attr)
        except AttributeError:
            pass
    gc.collect()


fails = []
for trial in range(400):
    unload()
    barrier = threading.Barrier(3)
    results = [None] * 3

    def work(i):
        try:
            barrier.wait()
            from backend.services.emulator_control import EmulatorController
            if EmulatorController is None:
                raise AssertionError("EmulatorController is None")
            results[i] = "ok"
        except Exception as e:
            results[i] = f"{type(e).__name__}: {e}"

    threads = [threading.Thread(target=work, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if any(r != "ok" for r in results):
        fails.append((trial, results))
        break

if fails:
    print("FAIL", fails)
    sys.exit(1)
print("OK 400 concurrent cold-import trials")
'''


class EmulatorControlFacadeTest(unittest.TestCase):
    def test_forwarded_attributes_and_monkeypatch_reach_core(self):
        from unittest import mock
        from backend.core import emulator_control as core
        from backend.services import emulator_control as ec

        self.assertIs(ec.EmulatorController, core.EmulatorController)
        self.assertIs(ec.EmulatorTarget, core.EmulatorTarget)
        self.assertIs(ec.xp, core.xp)
        marker = object()
        with mock.patch.object(ec, "run_mumu_manager_action", marker):
            self.assertIs(core.run_mumu_manager_action, marker)
        self.assertIs(core.run_mumu_manager_action, ec.run_mumu_manager_action)
        self.assertIsNot(core.run_mumu_manager_action, marker)

    def test_concurrent_cold_import_never_returns_half_facade(self):
        """子进程内反复卸载后 3 线程冷导入；旧 shim 约 11% 单轮必现。"""
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", _PROBE],
            cwd=str(_PROJECT_ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(
            proc.returncode, 0,
            f"并发冷导入兼容门面失败:\nSTDOUT:\n{proc.stdout[-2000:]}\nSTDERR:\n{proc.stderr[-2000:]}")
        self.assertIn("OK 400 concurrent cold-import trials", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
