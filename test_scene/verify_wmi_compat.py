# -*- coding: utf-8 -*-
"""回归：WMI 卡死兜底（2026-12-08 现场问题）。

背景：本机 WMI 查询被安全软件拖到无限阻塞，Python 3.12 ``platform._win32_ver``
优先调 ``_wmi.exec_query``；SQLAlchemy 导入期调 ``platform.machine()`` → 后端导入
卡死 → ``python launcher.py`` 后端 60 秒起不来（backend.log 0 字节）。

修复：``backend/core/wmi_compat.py`` 把 ``platform._wmi_query`` 换成抛 OSError 的
实现（平台自动回退 getwindowsversion/ver），并在 SQLAlchemy 导入前（main.py /
resource_db.py / models.py）安装。本脚本钉住：

1. 安装后 ``platform._wmi_query`` 立即抛 OSError、且幂等；
2. ``XUAN_WMI_FALLBACK=0`` 可关闭（排障用）；
3. 真实子进程里 ``import backend.tools.resource_db / backend.main`` 不再卡死
   （修复前在本机会挂起 >5 分钟）；
4. 代码顺序：resource_db/models 的安装调用必须在 ``from sqlalchemy`` 之前，
   main 在 API 模块导入前。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_ENV = "XUAN_WMI_FALLBACK"


def _run(argv: list[str], timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=str(ROOT), capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


class WmiFallbackStaticTest(unittest.TestCase):

    def _text(self, rel: str) -> str:
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_install_before_sqlalchemy(self):
        for rel in ("backend/tools/resource_db.py", "backend/tools/models.py"):
            text = self._text(rel)
            self.assertIn("install_wmi_fallback()", text, f"{rel} 未安装 WMI 兜底")
            self.assertLess(text.index("install_wmi_fallback()"),
                            text.index("from sqlalchemy"),
                            f"{rel} 兜底必须在 sqlalchemy 导入之前")

    def test_install_in_main_before_api_modules(self):
        text = self._text("backend/main.py")
        self.assertIn("install_wmi_fallback()", text)
        self.assertLess(text.index("install_wmi_fallback()"),
                        text.index("import importlib"),
                        "main.py 必须在导入 API 模块前安装兜底")

    def test_release_check_prelude(self):
        text = self._text("scripts/release_check.py")
        self.assertIn("install_wmi_fallback", text,
                      "构建环境导入自检也要先装兜底（PyInstaller 导入可能被 WMI 拖死）")


class WmiFallbackRuntimeTest(unittest.TestCase):

    def test_install_patches_and_is_idempotent(self):
        if sys.platform != "win32":
            self.skipTest("仅 Windows")
        from backend.core import wmi_compat

        active = wmi_compat.install_wmi_fallback()
        self.assertTrue(active)
        self.assertTrue(wmi_compat.wmi_fallback_active())
        import platform
        with self.assertRaises(OSError):
            platform._wmi_query("OS", "Version")
        # 幂等：第二次仍 True，不抛异常
        self.assertTrue(wmi_compat.install_wmi_fallback())

    def test_opt_out_env_disables(self):
        if sys.platform != "win32":
            self.skipTest("仅 Windows")
        env = dict(os.environ)
        env[_ENV] = "0"
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", "-c",
             "from backend.core.wmi_compat import install_wmi_fallback,"
             " wmi_fallback_active\n"
             "print(install_wmi_fallback(), wmi_fallback_active())"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=60,
            encoding="utf-8", errors="replace", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "False False")

    def test_backend_import_no_longer_hangs(self):
        """修复前本机 import backend.main 会卡在 WMI（>5 分钟）。"""
        if sys.platform != "win32":
            self.skipTest("仅 Windows")
        started = time.time()
        proc = _run([sys.executable, "-X", "utf8", "-B", "-c",
                     "import backend.main; print('IMPORT_OK')"], timeout=120)
        elapsed = time.time() - started
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertIn("IMPORT_OK", proc.stdout)
        self.assertLess(elapsed, 90, f"backend.main import 仍然过慢：{elapsed:.1f}s")

    def test_resource_db_import_fast(self):
        if sys.platform != "win32":
            self.skipTest("仅 Windows")
        started = time.time()
        proc = _run([sys.executable, "-X", "utf8", "-B", "-c",
                     "import backend.tools.resource_db; print('OK')"], timeout=60)
        elapsed = time.time() - started
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertLess(elapsed, 30, f"resource_db import 过慢：{elapsed:.1f}s")


if __name__ == "__main__":
    unittest.main(verbosity=2)
