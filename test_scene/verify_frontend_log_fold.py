# -*- coding: utf-8 -*-
"""v18 日志优化：前端"连续重复行折叠"源码级回归（无需浏览器）。

与 verify_frontend_log_memory.py 同风格：直接对 .vue 源码做结构断言，
防止后续重构把折叠/风险确认删掉（这些能力没有运行时单测覆盖，只能靠源码级门禁）。

覆盖：
1. LogPanel 有折叠计算（按 level+logger+去数字噪音的消息）与 ×N 徽标；
2. 折叠只合并**连续**行（records 上一行 key 比较）；
3. 渲染窗口基于**折叠后**行数；
4. "复制"仍用原始条目（foldedLogs 不参与复制）；
5. 开「调试模式」前必须出现风险确认（popconfirm，含"内存占用"字样）；
6. ConfigDetail 的调试开关同样有风险确认。
"""
import sys
import unittest
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
PANEL = ROOT / "frontend" / "src" / "components" / "LogPanel.vue"
DETAIL = ROOT / "frontend" / "src" / "views" / "ConfigDetail.vue"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class FoldTest(unittest.TestCase):
    def setUp(self):
        self.src = _read(PANEL)

    def test_fold_key_ignores_numbers(self):
        self.assertIn("function foldKeyOf", self.src)
        self.assertIn(r"replace(/\d+/g, '#')", self.src, "折叠键必须去掉数字噪音")

    def test_only_consecutive_lines_fold(self):
        self.assertIn("foldedLogs", self.src)
        self.assertIn("lastKey", self.src, "只比较上一行的 key（不跳行合并）")
        self.assertIn("foldCount += 1", self.src)

    def test_renders_fold_badge_and_detail(self):
        self.assertIn("×{{ line.foldCount }}", self.src, "折叠行必须显示 ×N")
        self.assertIn("expandedFolds", self.src, "点开后要能看到每一条")

    def test_render_window_uses_folded_rows(self):
        self.assertIn("const list = foldedLogs.value", self.src,
                      "渲染窗口必须按折叠后的行数计算")

    def test_copy_still_uses_raw_entries(self):
        self.assertIn("filteredLogs.value", self.src)
        # 复制路径里不应出现 foldedLogs
        copy_block = self.src[self.src.find("function copyLogs"):]
        self.assertNotIn("foldedLogs", copy_block[:2000],
                         "复制必须给展开后的原文，不能复制折叠摘要")

    def test_debug_mode_requires_warning(self):
        self.assertIn("n-popconfirm", self.src, "开调试模式前必须弹风险确认")
        self.assertIn("内存占用", self.src, "确认文案必须说明内存代价")
        self.assertIn("我了解，仍然开启", self.src)


class ConfigDetailWarningTest(unittest.TestCase):
    def test_switch_guarded(self):
        src = _read(DETAIL)
        self.assertIn("n-popconfirm", src)
        self.assertIn("调试模式仅建议开发者使用", src)
        self.assertIn("内存占用", src)


# v18：frontend/ 已停止跟踪（Qt-only，安装包不携带）；本地没有该目录时，
# 只跳过源码里真的读取 frontend/ 的旧前端接线用例（混合文件里的后端用例照常跑）。
_FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
if not _FRONTEND_DIR.is_dir():
    import inspect as _inspect_skip
    import unittest as _unittest_skip

    def _module_reads_frontend() -> bool:
        """模块级常量是否指向 frontend/（这类脚本在 setUpClass 就会读文件）。"""
        for _key, _value in globals().items():
            if _key.startswith("_"):
                continue
            if isinstance(_value, Path):
                if "frontend" in _value.parts:
                    return True
            elif isinstance(_value, str) and "frontend" in _value.lower():
                return True
        return False

    _all_legacy = _module_reads_frontend()
    for _name, _obj in list(globals().items()):
        if not (isinstance(_obj, type) and issubclass(_obj, _unittest_skip.TestCase)):
            continue
        try:
            _source = _inspect_skip.getsource(_obj).lower()
        except (OSError, TypeError):
            _source = ""
        if _all_legacy or "frontend" in _source:
            globals()[_name] = _unittest_skip.skipUnless(
                False, "frontend/ 已停止跟踪（v18 Qt-only）")(_obj)


if __name__ == "__main__":
    unittest.main(verbosity=2)
