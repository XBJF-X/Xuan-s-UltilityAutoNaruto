# -*- coding: utf-8 -*-
"""验证安装包瘦身改造（build/build_release.py + build/installer.iss）不破坏发布流程。

覆盖：
1. 运行时瘦身清单本身：
   - 清单条目对应的路径在「真实构建环境」里存在（.venv-build / .venv 有该依赖时），
     防止改名/升级依赖后清单悄悄失效（清单腐化）；
   - 清单**不得**覆盖运行期真的会被 import 的包（backend 的实际 import 集合与清单
     的顶层包名取交集，交集必须为空 —— 唯一的例外是 pythonwin：只删 IDE 附属物，
     保留 win32ui.pyd / mfc140u.dll）；
   - ``_prune_runtime()`` 在合成的临时运行时目录上真的删除目标、保留必需文件、
     释放字节数统计正确。
2. 构建脚本接线：``step_runtime()`` 必须在 ``_check_runtime_psutil()`` 之后调用
   ``_prune_runtime()`` 与 ``_verify_runtime()``（顺序错了会留下构建机产生的 .pyc）；
   两个自检子进程都必须带 ``-B``（否则导入自检又会造出十几 MB 字节码缓存）。
3. 安装包配置：``installer.iss`` 使用 lzma2/ultra64 + 固实压缩，且保留 UTF-8 BOM
   （Inno 编译含中文的脚本必须有 BOM）；``[Files]`` / 静默升级 ``/AUTOSTART`` 钩子
   仍在（安装、升级、热更新流程未变）。
4. 分析脚本 ``scripts/analyze_installer_size.py`` 仍在，并能对合成目录产出体积表。

不依赖 ``build/runtime`` / ``build/release`` / 安装包产物，CI 干净检出可跑。
"""
import ast
import contextlib
import importlib.util
import io
import re
import sys
import tempfile
import unittest
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

_BUILD_RELEASE = _PROJECT_ROOT / "build" / "build_release.py"
_INSTALLER_ISS = _PROJECT_ROOT / "build" / "installer.iss"
_ANALYZER = _PROJECT_ROOT / "scripts" / "analyze_installer_size.py"
_BACKEND = _PROJECT_ROOT / "backend"


def _load_build_release():
    """把 build/build_release.py 当模块加载（顶层只有定义，无副作用）。"""
    spec = importlib.util.spec_from_file_location("xuan_build_release", _BUILD_RELEASE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _backend_top_imports() -> set:
    """backend/ 里所有 import 的顶层模块名（AST，不执行代码）。"""
    names = set()
    for path in _BACKEND.rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    names.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    names.add(node.module.split(".")[0])
    return names


def _pruned_top_names(patterns) -> set:
    """瘦身清单 -> 被整体删掉的顶层包名集合。

    只统计「整个包连根删」的规则（如 ``Lib/site-packages/sympy``）：像
    ``cv2/data``、``pythonwin/scintilla.dll`` 这种只删包内附属物的规则不算，
    它们由 ``test_prune_keeps_runtime_must_haves`` 单独把关。
    """
    out = set()
    for pattern, _reason in patterns:
        m = re.match(r"Lib/site-packages/([^/*]+)$", pattern)
        if not m:
            continue
        name = m.group(1)
        if name.startswith("_"):  # _distutils_hack 之类
            out.add(name)
            continue
        out.add(name.split("-")[0].split(".")[0])
    return out


def _concrete_path(pattern: str) -> str:
    """把 glob 模式变成一个具体路径（用补位名字代替 *），用于合成测试目录。"""
    replacements = {
        "Lib/**/__pycache__": "Lib/somepkg/__pycache__",
        "Lib/site-packages/cv2/opencv_videoio_ffmpeg*.dll":
            "Lib/site-packages/cv2/opencv_videoio_ffmpeg4120_64.dll",
        "Lib/site-packages/pip-*.dist-info": "Lib/site-packages/pip-24.2.dist-info",
        "Lib/site-packages/setuptools-*.dist-info":
            "Lib/site-packages/setuptools-84.0.0.dist-info",
        "Lib/site-packages/pyinstaller-*.dist-info":
            "Lib/site-packages/pyinstaller-6.22.0.dist-info",
        "Lib/site-packages/pyinstaller_hooks_contrib-*.dist-info":
            "Lib/site-packages/pyinstaller_hooks_contrib-2026.6.dist-info",
        "Lib/site-packages/altgraph-*.dist-info":
            "Lib/site-packages/altgraph-0.17.5.dist-info",
        "Lib/site-packages/pefile-*.dist-info":
            "Lib/site-packages/pefile-2024.8.26.dist-info",
        "Lib/site-packages/sympy-*.dist-info": "Lib/site-packages/sympy-1.14.0.dist-info",
        "Lib/site-packages/mpmath-*.dist-info": "Lib/site-packages/mpmath-1.3.0.dist-info",
        "Lib/site-packages/pywin32_ctypes-*.dist-info":
            "Lib/site-packages/pywin32_ctypes-0.2.3.dist-info",
    }
    if pattern in replacements:
        return replacements[pattern]
    return pattern.replace("*", "x")


class PruneListTest(unittest.TestCase):
    """瘦身清单：不能删运行期需要的东西，且不能腐化。"""

    @classmethod
    def setUpClass(cls):
        cls.mod = _load_build_release()
        cls.patterns = list(cls.mod.RUNTIME_PRUNE_PATTERNS)
        cls.globs = list(cls.mod.RUNTIME_PRUNE_GLOBS)

    def test_patterns_are_unique_and_reasoned(self):
        self.assertGreater(len(self.patterns), 20, "瘦身清单过短，像被误删")
        seen = [p for p, _ in self.patterns]
        self.assertEqual(len(seen), len(set(seen)), "瘦身清单有重复项")
        for pattern, reason in self.patterns + self.globs:
            self.assertTrue(pattern.strip(), "瘦身清单出现空模式")
            self.assertGreaterEqual(len(reason.strip()), 4, f"{pattern} 缺原因说明")

    def test_prune_never_touches_backend_imports(self):
        """清单删的包不能出现在 backend 的 import 集合里（否则装完就 ImportError）。"""
        imports = _backend_top_imports()
        pruned = _pruned_top_names(self.patterns + self.globs)
        overlap = {n for n in pruned if n in imports}
        self.assertEqual(overlap, set(),
                         f"瘦身清单删掉了 backend 实际 import 的包: {sorted(overlap)}")

    def test_prune_keeps_runtime_must_haves(self):
        """必需件必须留在清单之外：cv2/onnxruntime/numpy/DirectML/win32ui。"""
        pruned = {p for p, _ in self.patterns} | {p for p, _ in self.globs}
        must_keep = {
            "Lib/site-packages/cv2/cv2.pyd",
            "Lib/site-packages/onnxruntime/capi/DirectML.dll",
            "Lib/site-packages/onnxruntime/capi/onnxruntime.dll",
            "Lib/site-packages/pythonwin/win32ui.pyd",
            "Lib/site-packages/pythonwin/mfc140u.dll",
            "Lib/site-packages/lxml",  # uiautomator2 依赖
            "DLLs/_ssl.pyd",
        }
        for path in must_keep:
            for pattern in pruned:
                self.assertFalse(
                    pattern == path or pattern.rstrip("*/") == path,
                    f"瘦身清单误删必需件: {path}（规则 {pattern}）")

    def test_prune_does_not_touch_ocr_models_or_release_assets(self):
        """OCR 模型 / src / backend / frontend 不归运行时瘦身管（另有专门方案）。"""
        for pattern, _ in self.patterns + self.globs:
            self.assertFalse(pattern.startswith(("bin/", "src/", "backend/", "frontend/")),
                             f"运行时瘦身清单不应包含 release 内容: {pattern}")

    def test_pyc_glob_is_registered(self):
        globs = {p for p, _ in self.globs}
        self.assertIn("Lib/**/__pycache__", globs,
                      "构建机产生的 .pyc 缓存必须纳入清理（十几 MB 的重复体积）")

    def test_prune_list_not_stale_when_deps_installed(self):
        """依赖真的在本地构建环境里时，清单条目指向的路径必须存在（防清单腐化）。"""
        site_packages = _PROJECT_ROOT / ".venv-build" / "Lib" / "site-packages"
        if not (site_packages / "onnxruntime").is_dir():
            self.skipTest("没有本地构建环境 .venv-build（CI 干净检出），跳过防腐检查")
        checked = 0
        for pattern, _reason in self.patterns + self.globs:
            if not pattern.startswith("Lib/site-packages/"):
                continue
            rel = pattern[len("Lib/site-packages/"):]
            if "*" in rel:
                # 版本号会变（pip/setuptools/PySide6 等），用 glob 而不是写死某个版本
                matches = list(site_packages.glob(rel))
                self.assertTrue(matches, f"瘦身清单 glob 没有匹配项: {pattern}")
            else:
                concrete = site_packages / rel
                self.assertTrue(concrete.exists(),
                                f"瘦身清单已腐化（路径不存在）: {pattern}")
            checked += 1
        self.assertGreater(checked, 5)


class PruneBehaviorTest(unittest.TestCase):
    """在合成运行时目录上跑 _prune_runtime()，验证删除/保留/统计。"""

    def setUp(self):
        self.mod = _load_build_release()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        # 目标：清单里的每一项都造出来
        targets = [c for c, _ in self.mod.RUNTIME_PRUNE_PATTERNS]
        targets += [c for c, _ in self.mod.RUNTIME_PRUNE_GLOBS]
        for pattern in targets:
            p = self.root / _concrete_path(pattern)
            if pattern.endswith("__pycache__"):
                p.mkdir(parents=True, exist_ok=True)
                (p / "mod.cpython-312.pyc").write_bytes(b"pyc" * 100)
            elif "." in p.name:  # 文件目标
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"x" * 1024)
            else:  # 目录目标
                p.mkdir(parents=True, exist_ok=True)
                (p / "f.py").write_bytes(b"y" * 2048)
        # 必需件：不能被误删
        self.keep = [
            "Lib/os.py",
            "Lib/site-packages/cv2/cv2.pyd",
            "Lib/site-packages/onnxruntime/capi/DirectML.dll",
            "Lib/site-packages/pythonwin/win32ui.pyd",
            "Lib/site-packages/pythonwin/mfc140u.dll",
            "DLLs/_ssl.pyd",
            "python.exe",
        ]
        for rel in self.keep:
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"keep" * 100)
        self.mod.RUNTIME = self.root

    def tearDown(self):
        self.tmp.cleanup()

    def test_prune_removes_targets_and_keeps_required(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.mod._prune_runtime()
        out = buf.getvalue()
        for pattern, _ in self.mod.RUNTIME_PRUNE_PATTERNS:
            self.assertFalse((self.root / _concrete_path(pattern)).exists(),
                             f"瘦身没删掉: {pattern}")
        for pattern, _ in self.mod.RUNTIME_PRUNE_GLOBS:
            self.assertFalse((self.root / _concrete_path(pattern)).exists(),
                             f"批量清理没删掉: {pattern}")
        for rel in self.keep:
            self.assertTrue((self.root / rel).exists(), f"瘦身误删必需件: {rel}")
        self.assertIn("瘦身完成", out)
        self.assertRegex(out, r"释放 \d+\.\d MB")

    def test_prune_is_idempotent(self):
        """重复执行不报错、不误删（重建 runtime 会整套覆盖，但幂等更安全）。"""
        with contextlib.redirect_stdout(io.StringIO()):
            self.mod._prune_runtime()
            self.mod._prune_runtime()
        for rel in self.keep:
            self.assertTrue((self.root / rel).exists())

    def test_verify_runtime_rejects_broken_tree(self):
        """导入自检必须真的能失败（否则瘦身删过头也不会被发现）。"""
        with tempfile.TemporaryDirectory() as empty:
            self.mod.RUNTIME = Path(empty)  # 里面没有 python.exe
            with self.assertRaises(SystemExit):
                self.mod._verify_runtime()


class BuildWiringTest(unittest.TestCase):
    """构建脚本接线与安装包配置。"""

    @classmethod
    def setUpClass(cls):
        cls.mod = _load_build_release()
        cls.src = _BUILD_RELEASE.read_text(encoding="utf-8", errors="ignore")

    def _called_names(self, func_name: str) -> list:
        """函数体里按顺序出现的被调用函数名。"""
        tree = ast.parse(self.src)
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == func_name:
                names = []
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name):
                        names.append((inner.lineno, inner.func.id))
                return [n for _, n in sorted(names)]
        self.fail(f"build_release.py 缺少函数 {func_name}")

    def test_step_runtime_calls_prune_after_checks(self):
        calls = self._called_names("step_runtime")
        for required in ("_check_runtime_psutil", "_prune_runtime", "_verify_runtime"):
            self.assertIn(required, calls, f"step_runtime 没有调用 {required}")
        self.assertLess(calls.index("_check_runtime_psutil"), calls.index("_prune_runtime"))
        self.assertLess(calls.index("_prune_runtime"), calls.index("_verify_runtime"))

    def _func_source(self, func_name: str) -> str:
        """函数体源码（用于检查自检子进程是否带 -B）。"""
        tree = ast.parse(self.src)
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == func_name:
                lines = self.src.splitlines()
                return "\n".join(lines[node.lineno - 1:node.end_lineno or node.lineno])
        self.fail(f"build_release.py 缺少函数 {func_name}")

    def test_self_checks_run_without_writing_pyc(self):
        """自检子进程都要带 -B，否则自检本身会把 .pyc 写回运行时。"""
        self.assertGreaterEqual(
            self.src.count('"-B"'), 2,
            "psutil 自检与导入自检都必须用 python -B 运行")
        for func_name in ("_check_runtime_psutil", "_check_runtime_pyside",
                          "_verify_runtime", "_verify_runtime_source_paths",
                          "_verify_qt_runtime", "_check_release_ui"):
            self.assertIn('"-B"', self._func_source(func_name),
                          f"{func_name} 的自检子进程缺少 -B（会把 .pyc 写回运行时）")

    def test_smoke_imports_cover_all_backend_heavy_deps(self):
        smoke = set(self.mod.RUNTIME_SMOKE_IMPORTS)
        roots = {m.split(".")[0] for m in smoke}
        for mod in ("cv2", "numpy", "onnxruntime", "PIL", "sqlalchemy", "sqlmodel",
                    "fastapi", "uvicorn", "adbutils", "uiautomator2", "psutil",
                    "shapely", "pyclipper", "win32ui", "win32gui", "win32com",
                    # v0.18 Qt-only：pywebview 已移除，不再要求 runtime 导入它
                    "lxml", "requests", "pydantic"):
            self.assertIn(mod, roots, f"导入自检缺少后端依赖 {mod}")

    def test_installer_uses_stronger_compression_and_keeps_flow(self):
        raw = _INSTALLER_ISS.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"),
                        "installer.iss 必须保留 UTF-8 BOM（含中文脚本的 Inno 编译要求）")
        text = raw.decode("utf-8-sig")
        m = re.search(r"^Compression=(.+)$", text, re.MULTILINE)
        self.assertIsNotNone(m, "installer.iss 缺少 Compression 设置")
        self.assertRegex(m.group(1).strip(), r"^lzma2/(ultra64|max)$")
        self.assertRegex(text, r"(?m)^SolidCompression=yes\r?$")
        # 流程不变：整目录递归安装 + 静默升级自启动钩子都还在（断言失败只报缺失项，
        # 不要把整份 .iss 打出来）
        for needle in ('Source: "{#ReleaseDir}\\Xuan.exe"',
                       'Source: "{#ReleaseDir}\\runtime\\*"',
                       "recursesubdirs createallsubdirs",
                       "/AUTOSTART",
                       "PrepareToInstall",
                       "InitializeUninstall",
                       "InitializeWizard"):
            self.assertTrue(needle in text, f"installer.iss 缺少流程必需项: {needle}")


class AnalyzerScriptTest(unittest.TestCase):
    """体积分析脚本：类目归类 + 能对合成目录产出结果。"""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("xuan_size_analyzer", _ANALYZER)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_classification_rules(self):
        c = self.mod.classify
        self.assertEqual(c("bin/ppocrv5/det.onnx"), "bin/ppocrv5/det.onnx")
        self.assertEqual(c("src/database.db"), "src/")
        self.assertEqual(c("_internal/venv/Lib/test/test_x.py"),
                         "_internal/venv/stdlib/test")
        self.assertEqual(c("_internal/venv/DLLs/_ssl.pyd"), "_internal/venv/DLLs")
        self.assertEqual(c("_internal/venv/Lib/site-packages/numpy.libs/a.dll"),
                         "_internal/venv/site-packages/numpy(+libs)")
        self.assertEqual(c("_internal/venv/Lib/site-packages/sympy/core/a.py"),
                         "_internal/venv/site-packages/sympy(+mpmath)")
        self.assertEqual(c("_internal/python312.dll"),
                         "_internal/(PyInstaller 根)/python312.dll")
        self.assertEqual(c("Xuan.exe"), "(release 根)/Xuan.exe")

    def test_analyze_on_synthetic_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin" / "ppocrv5").mkdir(parents=True)
            (root / "bin" / "ppocrv5" / "det.onnx").write_bytes(b"A" * 4096)
            (root / "src").mkdir()
            (root / "src" / "database.db").write_bytes(b"B" * 2048)
            rows = self.mod.analyze(root, preset=0)
            by_cat = {r["category"]: r for r in rows}
            self.assertEqual(by_cat["bin/ppocrv5/det.onnx"]["raw"], 4096)
            self.assertEqual(by_cat["src/"]["raw"], 2048)
            self.assertGreater(by_cat["src/"]["packed"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
