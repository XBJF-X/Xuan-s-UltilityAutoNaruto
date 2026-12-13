# -*- coding: utf-8 -*-
"""批 1 回归：UI 分层守护（2026-12 架构审阅 B5）。

`ui/api/client.py` 的文件头声称有 `verify_qt_layering.py` 守护，但该文件
曾经不存在。这里补上 AST 不变量：

1. `ui/**` 不得 import `backend.*`（UI 只走 HTTP/WS）；
2. 网络地址字面量只允许出现在 `ui/api/client.py`；`config_page.py` 的
   "127.0.0.1:16384" 是用户提示文案，显式允许并注明理由。
"""
from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

UI_DIR = ROOT / "ui"
CLIENT = UI_DIR / "api" / "client.py"
#: 用户提示文案里的示例串，不是网络出口（允许名单必须写明理由）
TEXT_ONLY_ALLOW = {
    UI_DIR / "views" / "config_page.py",
    UI_DIR / "serial_format.py",          # 用户提示文案里的示例串
    UI_DIR / "dialogs" / "serial_list.py",  # 手动输入 placeholder
}


def _ui_files():
    return sorted(UI_DIR.rglob("*.py"))


class UiLayeringTest(unittest.TestCase):
    def test_ui_does_not_import_backend(self):
        offenders = []
        for path in _ui_files():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                else:
                    continue
                for name in names:
                    if name == "backend" or name.startswith("backend."):
                        offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}:{name}")
        self.assertEqual(offenders, [], "ui 不得 import backend（只能走 HTTP/WS）")

    def test_network_literals_only_in_client(self):
        offenders = []
        for path in _ui_files():
            if path == CLIENT or path in TEXT_ONLY_ALLOW:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if "127.0.0.1" in node.value or "ws://" in node.value:
                        offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
        self.assertEqual(offenders, [],
                         "网络地址字面量只允许在 ui/api/client.py（用户提示文案需显式登记）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
