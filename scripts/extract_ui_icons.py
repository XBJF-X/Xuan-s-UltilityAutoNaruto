# -*- coding: utf-8 -*-
"""从 ``@vicons/material``（前端现用图标集）导出 SVG，供 Qt 侧 ``QIcon`` 使用。

为什么不用图标字体：字形缺失/渲染不一致；为什么不用手绘：图标必须与现有 Vue 界面**同一套**
（用户要求风格尽量保持一致，见 docs/ui-qt-full-rewrite-plan.md §1.3）。

用法::

    python scripts/extract_ui_icons.py            # 导出内置清单
    python scripts/extract_ui_icons.py AddOutlined Delete

导出物：``ui/resources/icons/<名字>.svg``（24×24 viewBox，``fill="currentColor"``，
运行期由 ``ui/resources/icons.py`` 按需染色）。缺失的图标只告警、不中断（便于增量补图标）。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "frontend" / "node_modules" / "@vicons" / "material" / "es"
OUT = ROOT / "ui" / "resources" / "icons"

#: 内置清单：顶栏 7 个（对齐 frontend/src/views/Layout.vue）+ 卡片/弹窗常用
DEFAULT_ICONS = [
    # 顶栏（Layout.vue 原有顺序）
    "RefreshOutlined", "CameraOutlined", "FolderOpenOutlined", "HelpOutlineOutlined",
    "HubOutlined", "SystemUpdateOutlined", "SettingsOutlined",
    # 2026-12-18 顶栏：Q&A / 场景资源 / 检查更新（GitHub 品牌图标为手工维护的
    # ui/resources/icons/GitHub.svg，不在 @vicons/material 中）
    "QuestionAnswerOutlined", "AccountTreeOutlined", "CloudDownloadOutlined",
    # 卡片 / 右键菜单 / 弹窗
    "AddOutlined", "DeleteOutlined", "ContentCopyOutlined", "EditOutlined",
    "MoreVertOutlined", "PlayArrowOutlined", "PauseOutlined", "CloseOutlined",
    "CheckCircleOutlined", "ErrorOutlineOutlined", "ExpandMoreOutlined",
    "ExpandLessOutlined", "SearchOutlined", "VisibilityOutlined",
    "OpenInNewOutlined", "RestartAltOutlined", "MenuOutlined",
]

_VIEWBOX_RE = re.compile(r"viewBox:\s*'([^']+)'")
_PATH_RE = re.compile(r"d:\s*'([^']+)'")

_TEMPLATE = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="{viewbox}">\n'
    '{paths}\n'
    '</svg>\n'
)


def extract(name: str) -> str | None:
    """从单个图标模块源码里抽出 SVG 文本；模块不存在返回 None。"""
    src = SRC / f"{name}.js"
    if not src.exists():
        return None
    text = src.read_text(encoding="utf-8", errors="replace")
    viewbox_match = _VIEWBOX_RE.search(text)
    paths = _PATH_RE.findall(text)
    if not paths:
        return None
    viewbox = viewbox_match.group(1) if viewbox_match else "0 0 24 24"
    body = "\n".join(f'  <path d="{d}" fill="currentColor"/>' for d in paths)
    return _TEMPLATE.format(viewbox=viewbox, paths=body)


def main(argv: list[str]) -> int:
    names = argv[1:] or DEFAULT_ICONS
    if not SRC.exists():
        print(f"找不到图标源目录：{SRC}\n（先在前端目录执行一次依赖安装）")
        return 1
    OUT.mkdir(parents=True, exist_ok=True)
    ok, missing = [], []
    for name in names:
        svg = extract(name)
        if svg is None:
            missing.append(name)
            continue
        (OUT / f"{name}.svg").write_text(svg, encoding="utf-8")
        ok.append(name)
    print(f"导出 {len(ok)} 个 → {OUT}")
    if missing:
        print(f"源里不存在（已跳过）：{', '.join(missing)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
