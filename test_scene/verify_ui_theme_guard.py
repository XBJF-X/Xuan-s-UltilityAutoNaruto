# -*- coding: utf-8 -*-
"""P8 静态护栏：Qt UI 主题色不可在导入期冻结；图标/颜色资源必须存在且集中。"""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "ui"
THEME = UI / "resources" / "theme.py"
ICONS_DIR = UI / "resources" / "icons"
ICON_RE = re.compile(r"^[A-Z][A-Za-z0-9]*(Outlined|Filled|Round|Sharp|TwoTone|Bold)$")
HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}")


def _ui_files():
    return sorted(p for p in UI.rglob("*.py") if "__pycache__" not in p.parts)


def _uses_colors(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Subscript) and isinstance(child.value, ast.Name) \
                and child.value.id == "COLORS":
            return True
        if isinstance(child, ast.Attribute) and child.attr == "COLORS":
            return True
    return False


class UiThemeGuardTest(unittest.TestCase):
    def test_no_import_time_color_capture(self):
        bad = []
        for path in _ui_files():
            if path.name in ("theme.py", "theme_manager.py"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in tree.body:
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    if _uses_colors(node):
                        bad.append(f"{path.relative_to(ROOT)}:{node.lineno} 模块级捕获 COLORS")
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for default in list(node.args.defaults) + list(node.args.kw_defaults):
                        if default is not None and _uses_colors(default):
                            bad.append(
                                f"{path.relative_to(ROOT)}:{node.lineno} 默认参数捕获 COLORS")
        self.assertEqual(bad, [], f"主题色必须在运行期读取: {bad}")

    def test_theme_table_exports_are_dynamic(self):
        src = (UI / "resources" / "theme.py").read_text(encoding="utf-8")
        self.assertIn("class DynamicThemeMap", src)
        for rel in ("widgets/task_list.py", "widgets/cards.py",
                    "widgets/preset_queue.py", "widgets/toast.py",
                    "widgets/log_view.py"):
            text = (UI / rel).read_text(encoding="utf-8")
            self.assertIn("DynamicThemeMap", text, f"{rel} 主题表未运行期解析")

    def test_all_static_icon_literals_have_svg_resources(self):
        missing = {}
        for path in _ui_files():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                        and ICON_RE.match(node.value):
                    if not (ICONS_DIR / f"{node.value}.svg").is_file():
                        missing.setdefault(node.value, []).append(
                            f"{path.relative_to(ROOT)}:{node.lineno}")
        self.assertEqual(missing, {}, f"图标名缺少对应 SVG: {missing}")
        self.assertTrue((ICONS_DIR / "LinkOutlined.svg").is_file())

    def test_hardcoded_hex_colors_only_in_registry_or_resources(self):
        bad = []
        for path in _ui_files():
            if path == THEME or "resources" in path.relative_to(UI).parts:
                continue
            for lineno, line in enumerate(
                    path.read_text(encoding="utf-8").splitlines(), 1):
                if HEX_RE.search(line):
                    bad.append(f"{path.relative_to(ROOT)}:{lineno} {line.strip()}")
        self.assertEqual(bad, [], f"UI 代码中出现未登记的固定颜色: {bad}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
