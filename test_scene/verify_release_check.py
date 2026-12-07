# -*- coding: utf-8 -*-
"""回归：发布前自检脚本（U4/M8 打包收尾）。

`scripts/release_check.py` 是发版前在**任何**机器都能跑的静态检查：版本号、
requirements、Qt 源码/图标、构建脚本里的 M8 关键动作、OCR 模型、文档、git 状态、
构建环境（.venv-build 的 PySide6/PyInstaller）。

这里用临时假项目树验证：
* 完整假项目 → 全 PASS（跳过 .venv-build 探测）；
* 逐项破坏 → 对应 FAIL 被检出（缺 ui 源码 / 缺 PySide6 pin / 缺 OCR 模型 /
  缺 M8 构建动作 / 缺图标 / MIN_RELEASE_TAG 只有注释也能解析出版本）；
* WARN 不导致失败、`--strict` 才失败；`--json` 输出可解析。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

sys.path.insert(0, str(ROOT / "scripts"))
import release_check as rc  # noqa: E402


def _write(path: Path, content: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _make_project(root: Path) -> Path:
    """构造一个"看起来能发版"的假项目树。"""
    _write(root / "_version.py", '__version__ = "0.18.2"\n')
    _write(root / "MIN_RELEASE_TAG",
           "# 注释行\n# 更多注释\nv0.18.0\n")
    _write(root / "requirements.txt",
           "fastapi==1.0\nPySide6-Essentials==6.12.1\nshiboken6==6.12.1\n")
    _write(root / "backend" / "requirements.txt", "psutil==7.2.2\n")
    _write(root / "backend" / "main.py", "print('backend')\n")
    _write(root / "launcher.py",
           "print('launcher')\n"
           "def check_qt_ui(py_exe, base_dir, internal):\n"
           "    return True, ''\n")
    _write(root / "ui" / "main.py", "print('ui')\n")
    for index in range(12):
        _write(root / "ui" / "resources" / "icons" / f"Icon{index}.svg", "<svg/>")
    _write(root / "src" / "DefaultConfig.json", '{"任务": {"每日分享": {}}}')
    _write(root / "src" / "DefaultSetting.ini",
           "[助手设置]\n运行结束自动关闭模拟器 = False\n运行结束自动关闭程序 = False\n")
    _write(root / "src" / "ASDS.ico", "ico")
    _write(root / "src" / "database.db", "db")
    _write(root / "bin" / "ppocrv5" / "det.onnx", "onnx")
    _write(root / "bin" / "ppocrv5" / "rec.onnx", "onnx")
    _write(root / "bin" / "ppocrv5" / "keys.txt", "abc")
    _write(root / "docs" / "v18开发计划.md", "# plan")
    _write(root / "docs" / "ui-qt-full-rewrite-plan.md", "# ui")
    _write(root / "docs" / "refactor-plan-2026.md", "# refactor")
    _write(root / "docs" / "release-checklist.md", "# release")
    _write(root / "build" / "installer.iss", "[Setup]")
    _write(root / "build" / "launcher.spec",
           'excludes=[\n    "PySide6", "PySide6_Addons",\n]')
    build_script = (
        "# fake build script\n"
        "# 复制 ui 源码（Qt 界面）\n"
        "def _prune_pyside6(): ...\n"
        "def _check_runtime_pyside(): ...\n"
        "def _check_release_ui(): ...\n"
        "def _verify_qt_runtime(): ...\n"
        "def _verify_runtime_source_paths(): ...\n"
        'pth = "Lib\\nLib/site-packages\\nDLLs\\n..\\\\..\\nimport site\\n"\n'
    )
    _write(root / "build" / "build_release.py", build_script)
    return root


def _ids(results, status):
    return {item.id for item in results if item.status == status}


class FullProjectTest(unittest.TestCase):
    def setUp(self):
        self.root = _make_project(Path(tempfile.mkdtemp(prefix="xuan_release_ok_")))

    def tearDown(self):
        __import__("shutil").rmtree(self.root, ignore_errors=True)

    def test_all_pass_without_venv(self):
        results = rc.run_checks(self.root, skip_venv_check=True)
        fails = [item for item in results if item.status == rc.FAIL]
        self.assertEqual(fails, [], [item.to_dict() for item in fails])
        # git 检查在临时目录会 WARN（不是仓库）——允许
        self.assertEqual(rc.summarize(results)[rc.FAIL], 0)

    def test_min_release_tag_with_comments_parsed(self):
        results = rc.run_checks(self.root, skip_venv_check=True)
        check = next(item for item in results if item.id == "min-release-tag")
        self.assertEqual(check.status, rc.OK)
        self.assertIn("0.18.0", check.message)

    def test_strict_mode_makes_warnings_fail(self):
        results = rc.run_checks(self.root, skip_venv_check=True)
        has_warn = rc.summarize(results)[rc.WARN] > 0
        self.assertTrue(has_warn, "临时目录应至少有 git WARN")
        self.assertEqual(rc.main(["--root", str(self.root), "--skip-venv-check"]), 0)
        self.assertEqual(rc.main(["--root", str(self.root), "--skip-venv-check",
                                  "--strict"]), 1)

    def test_json_output(self):
        import io
        from contextlib import redirect_stdout

        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = rc.main(["--root", str(self.root), "--skip-venv-check", "--json"])
        data = json.loads(buffer.getvalue())
        self.assertEqual(code, 0)
        self.assertTrue(data["ok"])
        self.assertIn("checks", data)


class BrokenProjectTest(unittest.TestCase):
    def setUp(self):
        self.root = _make_project(Path(tempfile.mkdtemp(prefix="xuan_release_bad_")))

    def tearDown(self):
        __import__("shutil").rmtree(self.root, ignore_errors=True)

    def _fails(self):
        results = rc.run_checks(self.root, skip_venv_check=True)
        return {item.id for item in results if item.status == rc.FAIL}

    def test_missing_ui_entry(self):
        (self.root / "ui" / "main.py").unlink()
        self.assertIn("file:ui/main.py", self._fails())

    def test_missing_icons_dir(self):
        __import__("shutil").rmtree(self.root / "ui" / "resources" / "icons")
        self.assertIn("file:ui/resources/icons", self._fails())

    def test_too_few_icons(self):
        icons = self.root / "ui" / "resources" / "icons"
        for item in list(icons.glob("*.svg"))[2:]:
            item.unlink()
        self.assertIn("ui-icons", self._fails())

    def test_missing_pyside_pin(self):
        _write(self.root / "requirements.txt", "fastapi==1.0\n")
        self.assertIn("requirements-pyside6", self._fails())

    def test_legacy_pyside_line_detected(self):
        _write(self.root / "requirements.txt",
               "PySide6==6.9.1\nPySide6-Essentials==6.12.1\n")
        self.assertIn("requirements-pyside6-legacy", self._fails())

    def test_missing_ocr_model(self):
        (self.root / "bin" / "ppocrv5" / "det.onnx").unlink()
        self.assertIn("ocr:det.onnx", self._fails())

    def test_missing_build_marker(self):
        _write(self.root / "build" / "build_release.py", "# 什么都没做\n")
        fails = self._fails()
        self.assertIn("build-marker:_check_release_ui", fails)
        self.assertIn("build-marker:_check_runtime_pyside", fails)

    def test_invalid_default_config_json(self):
        _write(self.root / "src" / "DefaultConfig.json", "{ not json")
        self.assertIn("default-config-json", self._fails())

    def test_missing_docs(self):
        (self.root / "docs" / "v18开发计划.md").unlink()
        self.assertIn("docs", self._fails())

    def test_missing_build_venv_detected(self):
        results = rc.run_checks(self.root, skip_venv_check=False)
        self.assertIn("build-venv", {item.id for item in results if item.status == rc.FAIL})

    def test_vue_fallback_in_launcher_detected(self):
        (self.root / "launcher.py").write_text(
            "vue_ready = True\n", encoding="utf-8")
        self.assertIn("no-vue-fallback", self._fails())

    def test_frontend_carry_in_build_script_detected(self):
        _write(self.root / "build" / "build_release.py",
               "def step_frontend(): ...\n")
        self.assertIn("no-frontend-carry", self._fails())

    def test_frontend_entry_in_installer_detected(self):
        _write(self.root / "build" / "installer.iss",
               '[UninstallDelete]\nType: filesandordirs; Name: "{app}\\frontend"\n')
        self.assertIn("installer-no-frontend", self._fails())


if __name__ == "__main__":
    unittest.main(verbosity=2)
