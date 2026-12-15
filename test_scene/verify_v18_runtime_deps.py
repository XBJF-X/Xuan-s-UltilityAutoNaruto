# -*- coding: utf-8 -*-
"""v0.18 运行时依赖自检（psutil）—— 不需要设备/网络/模型。

为什么单独锁这一项：v0.18 的 System.log 依赖 psutil，而**热更新只替换代码、
不安装依赖**。一旦要求改了但构建运行时没装，用户升级后只会看到一个 ImportError。
所以这里锁死三处一致性：

1. ``backend/requirements.txt`` 里 psutil 有且仅有一个固定版本；
2. ``build/build_release.py`` 定义并**调用**了运行时自检（缺库直接构建失败）；
3. 当前解释器 / ``.venv-build``（存在时）的 psutil 版本与固定版本一致。
"""
import importlib.util
import re
import subprocess
import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
BACKEND_REQUIREMENTS = _PROJECT_ROOT / "backend" / "requirements.txt"
BUILD_SCRIPT = _PROJECT_ROOT / "build" / "build_release.py"
BUILD_VENV_PY = _PROJECT_ROOT / ".venv-build" / "Scripts" / "python.exe"

# 与 backend/requirements.txt 的固定版本保持一致（改版本要同步改这里，属于有意为之）
REQUIRED_PSUTIL = "7.2.2"


def _load_build_module():
    spec = importlib.util.spec_from_file_location("xuan_build_release", BUILD_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # 只执行模块级定义（底部有 __main__ 保护）
    return module


class PsutilRequirementTest(unittest.TestCase):
    def test_backend_requirements_pins_psutil_once(self):
        text = BACKEND_REQUIREMENTS.read_text(encoding="utf-8")
        matches = re.findall(r"(?m)^psutil==(\S+)\s*$", text)
        self.assertEqual(matches, [REQUIRED_PSUTIL],
                         "backend/requirements.txt 必须固定 psutil 版本（且只出现一次）")

    def test_build_script_parses_same_version(self):
        module = _load_build_module()
        self.assertEqual(module._pinned_psutil_version(), REQUIRED_PSUTIL,
                         "构建脚本解析出的 psutil 版本与文件不一致")

    def test_build_runtime_step_calls_psutil_check(self):
        module = _load_build_module()
        self.assertTrue(callable(getattr(module, "_check_runtime_psutil", None)),
                        "缺少 _check_runtime_psutil 自检函数")
        import inspect
        step_src = inspect.getsource(module.step_runtime)
        self.assertIn("_check_runtime_psutil()", step_src,
                      "构造可移植运行时后必须调用 psutil 自检（否则会发出缺库安装包）")

    def test_psutil_present_in_current_interpreter(self):
        try:
            import psutil  # noqa: PLC0415
        except ImportError:  # pragma: no cover - 开发环境未装时给出明确提示
            self.skipTest("当前解释器未安装 psutil（请 pip install -r backend/requirements.txt）")
        self.assertEqual(psutil.__version__, REQUIRED_PSUTIL,
                         "当前环境的 psutil 版本与固定版本不一致")

    def test_cryptography_is_runtime_dependency(self):
        """V18 manifest 验签依赖 cryptography，构建自检必须覆盖它。"""
        req = BACKEND_REQUIREMENTS.read_text(encoding="utf-8")
        self.assertRegex(req, r"(?m)^cryptography==\S+$")
        module = _load_build_module()
        self.assertIn("cryptography", module.RUNTIME_SMOKE_IMPORTS,
                      "构建 runtime 自检必须 import cryptography（否则安装包无法验签）")

    def test_legacy_webview_not_required_by_runtime(self):
        """Qt-only 发行包不能把已移除的 pywebview 当运行时依赖。"""
        module = _load_build_module()
        self.assertNotIn("webview", module.RUNTIME_SMOKE_IMPORTS,
                         "v0.18 Qt-only 运行时不依赖 pywebview")
        req = (_PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8")
        self.assertNotRegex(req, r"(?mi)^pywebview(?:\s|==|~=|>=)")

    def test_psutil_present_in_build_venv(self):
        if not BUILD_VENV_PY.exists():
            self.skipTest("没有 .venv-build（CI 只做代码级校验）")
        result = subprocess.run(
            [str(BUILD_VENV_PY), "-c", "import psutil; print(psutil.__version__)"],
            capture_output=True, text=True, encoding="utf-8", errors="ignore",
            cwd=str(_PROJECT_ROOT),
        )
        self.assertEqual(result.returncode, 0,
                         f".venv-build 缺少 psutil：{(result.stderr or '')[-800:]}")
        self.assertEqual((result.stdout or "").strip(), REQUIRED_PSUTIL,
                         ".venv-build 的 psutil 版本与 backend/requirements.txt 不一致")


if __name__ == "__main__":
    unittest.main(verbosity=2)
