# -*- coding: utf-8 -*-
"""WebView2 启动参数回归（2026-12-06，内存专项第 1 档）

背景（docs/webview-memory-plan.md §2）：WebView2 的 305MB 是 Chromium 地基，
可动的只有启动参数。本机实测（XUAN SPA，14s 后统计全部 WebView2 进程）：

    基线                    ~402MB / 6 进程
    launcher 注入的这组参数   ~366MB / 5 进程   → −36MB（−9%）

本脚本钉住：
1. 参数常量包含实测有效的几项（in-process-gpu / 关音频服务 / 关遮挡计算 / 关备用渲染 /
   关后台网络与组件更新 / V8 堆上限）；
2. **不包含**实测无用的 `--disable-gpu`（只省 16MB 且仍留软件 GPU 进程）
   与默认不安全的 `--single-process`（崩溃即整窗白屏）；
3. `_apply_webview_memory_flags()` 会设置环境变量，且**已存在自定义值时保留不覆盖**
   （用户/调试可以自己设 `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS` 覆盖）；
4. 调用点在 `create_window` 之前（环境变量必须在 WebView2 环境创建前生效）。
"""
import os
import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

_ENV_KEY = "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"


class WebViewFlagsTest(unittest.TestCase):

    def setUp(self):
        import launcher
        self.launcher = launcher
        self._saved = os.environ.get(_ENV_KEY)
        os.environ.pop(_ENV_KEY, None)
        self.addCleanup(self._restore)

    def _restore(self):
        if self._saved is None:
            os.environ.pop(_ENV_KEY, None)
        else:
            os.environ[_ENV_KEY] = self._saved

    def test_required_flags_present(self):
        args = self.launcher.WEBVIEW2_MEMORY_ARGS
        for flag in ("--in-process-gpu", "AudioServiceOutOfProcess",
                     "CalculateNativeWinOcclusion", "SpareRendererForSitePerProcess",
                     "--disable-background-networking", "--disable-component-update",
                     "--disable-breakpad", "max-old-space-size"):
            with self.subTest(flag=flag):
                self.assertIn(flag, args, f"缺少实测有效的参数 {flag}")

    def test_dangerous_or_useless_flags_absent(self):
        args = self.launcher.WEBVIEW2_MEMORY_ARGS
        self.assertNotIn("--disable-gpu", args,
                         "--disable-gpu 实测只省 16MB（GPU 进程仍在），不值得关")
        self.assertNotIn("--single-process", args,
                         "--single-process 是 Chromium 不支持的模式，崩溃即整窗白屏，"
                         "只能作为用户可选的低内存模式")

    def test_apply_sets_env(self):
        self.assertTrue(callable(self.launcher._apply_webview_memory_flags))
        self.launcher._apply_webview_memory_flags()
        self.assertEqual(os.environ.get(_ENV_KEY), self.launcher.WEBVIEW2_MEMORY_ARGS)

    def test_custom_value_preserved(self):
        os.environ[_ENV_KEY] = "--my-custom-flag"
        self.launcher._apply_webview_memory_flags()
        self.assertEqual(os.environ.get(_ENV_KEY), "--my-custom-flag",
                         "已显式设置时必须保留，不能被默认值覆盖")

    def test_call_site_before_create_window(self):
        src = (_PROJECT_ROOT / "launcher.py").read_text(encoding="utf-8")
        call = src.index("_apply_webview_memory_flags()")
        define = src.index("def _apply_webview_memory_flags")
        create = src.index("webview.create_window(")
        self.assertLess(define, call, "函数定义必须在调用点之前")
        self.assertLess(call, create,
                        "必须在 create_window 之前设置（WebView2 环境创建时读取该变量）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
