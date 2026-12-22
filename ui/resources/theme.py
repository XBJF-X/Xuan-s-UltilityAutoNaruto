# -*- coding: utf-8 -*-
"""Xuan Qt UI 主题（设计 token → QSS 字符串）。

设计原则（见 docs/ui-qt-full-rewrite-plan.md §1.3）：
* **纯 Python**：不落地 ``.qss``、不用 Qt Designer、不加载 ``.ui``；
  QSS 由本模块用 ``%`` 模板生成，改样式只改这里的 token。
* **token 来自现有前端源码实测**，不是拍脑袋——颜色取自 ``frontend/src`` 的
  hex 统计（主色 #1677ff 出现 11 次、页面底 #fafafa 10 次、边框 #e8e8e8 10 次…），
  字号基准 15px 取自 ``App.vue`` 的 ``themeOverrides``。
* QSS 支持不了的三件事，这里写清楚：**没有 box-shadow**（用边框代替）、
  **没有 CSS 变量**（用本文件的 dict 代替）、**没有渐变文字**
  （由 ``ui/app.py`` 的 ``GradientLabel`` 用 QPainter 画）。
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

from PySide6.QtGui import QFont

#: 图标目录（QSS 里 url() 用绝对路径，避免受工作目录影响）
ICON_DIR = (Path(__file__).resolve().parent / "icons").as_posix()

#: 全局缩放（字/图标/间距/行高一起放大）。默认 1.25 —— 用户在 1920×1080 上
#: 觉得原来的 15px 基准偏小。可用环境变量 ``XUAN_UI_SCALE`` 覆盖（0.8~2.0）；
#: 2026-12-21 起正常启动由 ui/main.py 按屏幕可用区域自动选档（0.90~1.25），
#: 截图/离屏自动化保持默认 1.25 以便产物稳定。
#: 说明：**所有像素尺寸都必须走 ``px()``**，否则缩放不彻底（delegate 里的
#: 硬编码像素最容易漏）。
SCALE = float(os.environ.get("XUAN_UI_SCALE") or 1.25)
SCALE = min(2.0, max(0.8, SCALE))


def px(value: float) -> int:
    """按 ``SCALE`` 缩放一个像素值（至少 1px）。"""
    return max(1, int(round(float(value) * SCALE)))


#: 浅色 token（保持原有前端取色；括号内是它在现有前端源码里的出现次数）
LIGHT_COLORS = {
    "primary": "#1677ff",          # 主色（11）
    "primary_hover": "#4096ff",
    "primary_active": "#0958d9",
    "primary_bg": "#e6f4ff",       # 选中行/浅蓝底（8）
    "page_bg": "#fafafa",          # 页面底（10）
    "card_bg": "#ffffff",
    "border": "#e8e8e8",           # 常规边框（10）
    "border_strong": "#e0e0e0",    # 次级边框（7）
    "surface": "#f7f9fc",          # 次级底（4）
    "surface_alt": "#f0f1f3",      # 侧栏/表头底（2）
    "text": "#333639",             # 正文（Naive 默认）
    "text_secondary": "#666666",
    "text_tertiary": "#909399",
    "danger": "#e53935",           # 危险（8）
    "danger_bg": "#fff1f0",
    "warning": "#f0a020",          # 警告（4）
    "warning_bg": "#fffbe6",
    "success": "#52c41a",          # 成功（3）
    "success_bg": "#f6ffed",
    "info": "#2080f0",
    "disabled": "#c2c2c2",
    # 主题/自绘控件补充 token（2026-12-08 日夜主题）
    "on_primary": "#ffffff",       # 主色底上的文字/圆钮
    "switch_off": "#d9d9d9",       # 拨杆关闭轨道
    "canvas_bg": "#f7f9fc",        # 场景图/画布底
    "brand_grad_end": "#36ad6a",   # 品牌渐变尾色
    "cover_idle_start": "#f0f1f3", # 无截图卡片封面渐变起点
    "cover_idle_end": "#e6f4ff",   # 无截图卡片封面渐变终点
    "input_bg": "#ffffff",         # 复选框/输入控件底色
    "miku": "#39c5bb",             # 初音色（自定义勾选框对勾）
    "log_selected_bg": "#e6f4ff",  # 日志选中行底
    "node_border": "#222222",      # 场景图节点描边
}

#: 暗色 token（Naive UI 深色语义；主色/成功/警告/危险保持品牌色）
DARK_COLORS = {
    **LIGHT_COLORS,
    "page_bg": "#101014",
    "card_bg": "#18181c",
    "border": "#2a2a30",
    "border_strong": "#34343b",
    "surface": "#1d1d22",
    "surface_alt": "#242429",
    "text": "#e6e6e9",
    "text_secondary": "#a8a8b0",
    "text_tertiary": "#7c7c86",
    "primary_bg": "#112a45",
    "danger_bg": "#3a1b1b",
    "warning_bg": "#33260b",
    "success_bg": "#112b16",
    "disabled": "#55555d",
    "switch_off": "#3a3a42",
    "canvas_bg": "#131317",
    "brand_grad_end": "#4cd07d",
    "cover_idle_start": "#222228",
    "cover_idle_end": "#1c2430",
    "input_bg": "#18181c",
    "log_selected_bg": "#112a45",
    "node_border": "#e6e6e9",
}

PALETTES = {"light": LIGHT_COLORS, "dark": DARK_COLORS}

#: 固定语义色登记表（H-09/L-03）：仅用于画布节点/连线/业务分类/
#: 视频黑边等图形语义，不得用作普通文本或页面/卡片背景对比。
SEMANTIC_COLORS = {
    "graph_node_normal": "#4682B4",
    "graph_node_drag": "#39C5BB",
    "graph_node_highlight": "#f0a020",
    "graph_node_path": "#ff6d00",
    "graph_node_selected_text": "#2080f0",
    "graph_node_no_base_text": "#f5c518",
    "graph_node_text": "#ffffff",
    "graph_edge_nav": "#2e7d32",
    "graph_edge_jump": "#696969",
    "graph_edge_learned": "#2080f0",
    "graph_edge_selected": "#f5c518",
    "category_main": "#50688a",
    "category_duel": "#9a4938",
    "category_org": "#7a568f",
    "category_adv": "#3c7a5a",
    "category_task": "#47729a",
    "category_welfare": "#9a6b2f",
    "category_recruit": "#5e6f9e",
    "category_intel": "#3f7f8a",
    "category_guide": "#7a5a3c",
    "category_other": "#6a6a72",
    "cluster_mutual": "#5b6abf",
    "cluster_default": "#60708a",
    "video_letterbox": "#101418",
}

#: 固定透明度叠加层语义色（仅图形遮罩/提示底，不用于正文对比）
SEMANTIC_RGBA = {
    "scrim_cover": (0, 0, 0, 96),
    "scrim_heavy": (0, 0, 0, 120),
    "scrim_handle": (0, 0, 0, 34),
    "transparent": (0, 0, 0, 0),
    "roi_overlay": (255, 77, 79, 20),
}

#: 当前生效颜色（可变 dict：切主题时**原地更新**，自绘控件的 ``COLORS[...]`` 立即生效）
COLORS = dict(LIGHT_COLORS)


class DynamicThemeMap(Mapping):
    """按当前 ``COLORS`` 实时解析的只读样式表（H-09/L-03）。

    表里以 ``@token`` 开头的值在访问时从 ``COLORS`` 取色，普通字符串保持字面量
    （如状态文案）。禁止在模块导入期捕获 hex，切换主题后无需重建对象。
    """

    def __init__(self, table: dict[str, tuple]) -> None:
        self._table = {str(k): tuple(v) for k, v in table.items()}
        self._key: tuple | None = None
        self._resolved: dict[str, tuple] = {}

    def _sync(self) -> None:
        key = tuple(COLORS.items())
        if key == self._key:
            return
        self._key = key
        resolved: dict[str, tuple] = {}
        for name, values in self._table.items():
            resolved[name] = tuple(
                COLORS[value[1:]] if isinstance(value, str)
                and value.startswith("@") and value[1:] in COLORS else value
                for value in values)
        self._resolved = resolved

    def __getitem__(self, key: str):
        self._sync()
        return self._resolved[key]

    def __iter__(self):
        return iter(self._table)

    def __len__(self) -> int:
        return len(self._table)


def set_palette(name: str) -> str:
    """切换当前色板（不负责重设 QApplication 样式，theme_manager 负责）。

    Returns 实际生效的色板名（非法值回退 light）。
    """
    palette = PALETTES.get(str(name or "").strip().lower())
    if palette is None:
        palette = LIGHT_COLORS
        name = "light"
    COLORS.clear()
    COLORS.update(palette)
    return name


def current_palette() -> str:
    """当前色板名（``COLORS`` 与哪套 token 一致；用于测试/调试）。"""
    return "dark" if COLORS.get("page_bg") == DARK_COLORS["page_bg"] else "light"

#: 圆角（Naive UI 默认 4px；卡片 6~8px）
RADIUS = {"sm": px(4), "md": px(6), "lg": px(8)}

#: 间距
SPACE = {"xs": px(4), "sm": px(8), "md": px(12), "lg": px(16), "xl": px(24)}

#: 字号（对齐 App.vue themeOverrides，再整体乘 SCALE）
FONT_SIZE = {
    "mini": px(12), "tiny": px(13), "small": px(14), "medium": px(15),
    "large": px(17), "huge": px(20), "title": px(23),
}
FONT_FAMILY = "Microsoft YaHei UI"

#: 控件统一高度（Naive 的 medium 尺寸约 34px，这里取 30 更紧凑）
CONTROL_HEIGHT = px(30)

#: 图标默认尺寸
ICON_SIZE = px(20)


def app_font() -> QFont:
    """应用级字体（在 QApplication 上设置，QSS 只做兜底）。"""
    f = QFont(FONT_FAMILY, 10)  # 10pt ≈ 13.3px；实际像素由下面 setPixelSize 覆盖
    f.setPixelSize(FONT_SIZE["medium"])
    f.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    return f


_QSS = """
/* ===== 基础 ===== */
QWidget {
    font-family: "%(font_family)s";
    font-size: %(font_medium)dpx;
    color: %(text)s;
    background: transparent;
}
QMainWindow, QWidget#PageRoot { background: %(page_bg)s; }

/* ===== 顶栏 ===== */
QFrame#TopBar {
    background: %(card_bg)s;
    border: none;
    border-bottom: 1px solid %(border)s;
}
QLabel#BrandText { font-size: 23px; font-weight: bold; }
QLabel[role="title"] { font-size: 17px; font-weight: 600; }
QLabel[role="secondary"] { color: %(text_secondary)s; }
QLabel[role="tertiary"] { color: %(text_tertiary)s; font-size: 13px; }
QLabel[role="error_text"] { color: %(danger)s; font-size: 12px; }
QLabel[role="section"] { color: %(text_secondary)s; font-weight: 600; font-size: 14px; }
/* 面板标题（任务分类 / 任务队列 / 日志标题）：比正文大一号、加粗 */
QLabel[role="panel_title"] { color: %(text)s; font-weight: 700; font-size: 16px; }

/* ===== 状态标签（已连接 / 未连接 / 运行中 / 已暂停 / 错误）===== */
QLabel[tag="success"] {
    color: %(success)s; background: %(success_bg)s;
    border: 1px solid %(success)s; border-radius: 10px;
    padding: 1px 8px; font-size: 13px;
}
QLabel[tag="error"] {
    color: %(danger)s; background: %(danger_bg)s;
    border: 1px solid %(danger)s; border-radius: 10px;
    padding: 1px 8px; font-size: 13px;
}
QLabel[tag="warning"] {
    color: %(warning)s; background: %(warning_bg)s;
    border: 1px solid %(warning)s; border-radius: 10px;
    padding: 1px 8px; font-size: 13px;
}
QLabel[tag="info"] {
    color: %(primary)s; background: %(primary_bg)s;
    border: 1px solid %(primary)s; border-radius: 10px;
    padding: 1px 8px; font-size: 13px;
}
QLabel[tag="idle"] {
    color: %(text_tertiary)s; background: %(surface_alt)s;
    border: 1px solid %(border_strong)s; border-radius: 10px;
    padding: 1px 8px; font-size: 13px;
}

/* ===== 卡片 ===== */
QFrame#Card {
    background: %(card_bg)s;
    border: 1px solid %(border)s;
    border-radius: 8px;
}
QFrame#Card:hover { border: 1px solid %(primary)s; }
QFrame#Card[selected="true"] { border: 2px solid %(primary)s; }
QFrame#Card QLabel { background: transparent; }
QLabel#CardCover { border-radius: 8px; background: %(surface_alt)s; }
QLabel#CardName { font-size: 15px; font-weight: 600; }

/* ===== 按钮 ===== */
QPushButton {
    background: %(card_bg)s;
    border: 1px solid %(border_strong)s;
    border-radius: 4px;
    /* 2026-12-09：普通按钮与配置设置页统一为紧凑 26px / 13px */
    padding: 0px 8px;
    min-height: 24px;
    font-size: 13px;
    color: %(text)s;
}
QPushButton:hover { border-color: %(primary)s; color: %(primary)s; }
QPushButton:pressed { border-color: %(primary_active)s; color: %(primary_active)s; }
QPushButton:disabled { color: %(disabled)s; border-color: %(border)s; background: %(page_bg)s; }
QPushButton[variant="primary"] {
    background: %(primary)s; border: 1px solid %(primary)s; color: %(on_primary)s;
}
QPushButton[variant="primary"]:hover { background: %(primary_hover)s; border-color: %(primary_hover)s; color: %(on_primary)s; }
QPushButton[variant="primary"]:pressed { background: %(primary_active)s; border-color: %(primary_active)s; }
QPushButton[variant="primary"]:disabled {
    background: %(border_strong)s; border-color: %(border_strong)s; color: %(on_primary)s;
}
QPushButton[variant="danger"] { color: %(danger)s; border-color: %(border_strong)s; }
QPushButton[variant="danger"]:hover { color: %(on_primary)s; background: %(danger)s; border-color: %(danger)s; }
QPushButton[variant="text"] { border: none; background: transparent; padding: 1px 6px; }
QPushButton[variant="text"]:hover { background: %(surface)s; color: %(primary)s; }

/* 紧凑按钮（2026-12-08）：工具栏/属性面板不再使用 38~40px 的大按钮 */
QPushButton[variant="toolbar"] {
    padding: 0px 10px; min-height: 24px; font-size: 14px;
}
QPushButton[variant="compact"] {
    padding: 0px 8px; min-height: 24px; font-size: 13px;
}
QPushButton[variant="toolbar"]:hover, QPushButton[variant="compact"]:hover {
    border-color: %(primary)s; color: %(primary)s;
}
QPushButton[variant="toolbar"][accent="true"],
QPushButton[variant="compact"][accent="true"] {
    background: %(primary)s; border: 1px solid %(primary)s; color: %(on_primary)s;
}
QPushButton[variant="toolbar"][accent="true"]:hover,
QPushButton[variant="compact"][accent="true"]:hover {
    background: %(primary_hover)s; border-color: %(primary_hover)s; color: %(on_primary)s;
}
QPushButton[variant="toolbar"][accent="true"]:pressed,
QPushButton[variant="compact"][accent="true"]:pressed {
    background: %(primary_active)s; border-color: %(primary_active)s;
}
QPushButton[variant="toolbar"][accent="true"]:disabled,
QPushButton[variant="compact"][accent="true"]:disabled {
    background: %(border_strong)s; border-color: %(border_strong)s; color: %(on_primary)s;
}
/* 正方形图标按钮：padding 必须为 0，否则图标偏心（日志清空按钮实测） */
QPushButton[variant="square"] { border: none; background: transparent; padding: 0px; }
QPushButton[variant="square"]:hover { background: %(surface)s; border-radius: 4px; }
QPushButton[variant="tab"] {
    border: none; border-radius: 0; background: transparent;
    padding: 6px 14px; color: %(text_secondary)s;
}
QPushButton[variant="tab"]:hover { color: %(primary)s; }
QPushButton[variant="tab"][active="true"] {
    color: %(primary)s; font-weight: 600;
    border-bottom: 2px solid %(primary)s;
}

/* ===== 过滤 chips（日志级别 / 自动滚动）===== */
/* 单字母级别 chip（D/I/W/E）：横向 padding 必须为 0，否则字被挤没 */
QPushButton[variant="chipmini"] {
    background: %(card_bg)s;
    border: 1px solid %(border_strong)s;
    border-radius: 11px;
    padding: 2px 0px;
    min-width: 22px;
    min-height: 20px;
    font-size: 12px;
    color: %(text_secondary)s;
}
QPushButton[variant="chipmini"]:hover { border-color: %(primary)s; color: %(primary)s; }
QPushButton[variant="chipmini"]:checked {
    background: %(primary_bg)s;
    border-color: %(primary)s;
    color: %(primary)s;
    font-weight: 700;
}
QPushButton[variant="chip"] {
    background: %(card_bg)s;
    border: 1px solid %(border_strong)s;
    border-radius: 12px;
    padding: 2px 12px;
    min-height: 22px;
    font-size: 13px;
    color: %(text_secondary)s;
}
QPushButton[variant="chip"]:hover { border-color: %(primary)s; color: %(primary)s; }
QPushButton[variant="chip"]:checked {
    background: %(primary_bg)s;
    border-color: %(primary)s;
    color: %(primary)s;
    font-weight: 600;
}

/* ===== 卡片档位滑动分段（2026-12-21 方案 A）=====
   容器与滑块由 CardSizeSelector.paintEvent 自绘；三枚按钮保持透明，
   只负责文字/悬停/点击（键盘焦点环也由父控件绘制，避免 QSS 方框）。
   注意覆盖通用 QPushButton 的 padding/min-height。 */
QPushButton[variant="segment"] {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 13px;
    padding: 0px;
    min-height: 0px;
    font-size: 13px;
    color: %(text_secondary)s;
}
QPushButton[variant="segment"]:hover {
    background: transparent;
    border-color: transparent;
    color: %(primary)s;
}
QPushButton[variant="segment"]:pressed {
    background: transparent;
    border-color: transparent;
    color: %(primary_active)s;
}
QPushButton[variant="segment"]:checked {
    background: transparent;
    border-color: transparent;
    color: %(primary)s;
    font-weight: 600;
}
/* 注意：不要给 :focus 加 border——QSS 会画出方形蓝框且与滑块圆角描边重叠；
   键盘焦点环由 CardSizeSelector.paintEvent 按焦点来源自绘圆角描边。 */

/* ===== 输入类 ===== */
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox,
QDateTimeEdit, QTimeEdit {
    background: %(card_bg)s;
    border: 1px solid %(border_strong)s;
    border-radius: 4px;
    padding: 0px 6px;
    min-height: 24px;
    font-size: 13px;
    selection-background-color: %(primary_bg)s;
    selection-color: %(text)s;
}
/* 参数页密度统一（2026-12-08：与 compact 按钮同高 26px/字号 13px，
   控件自身通过 make_dense() 设 fixedHeight，QSS 这里只负责留白/字号） */
QLineEdit[dense="true"], QComboBox[dense="true"],
QSpinBox[dense="true"], QDoubleSpinBox[dense="true"],
QDateTimeEdit[dense="true"], QTimeEdit[dense="true"] {
    min-height: 20px;
    padding: 1px 6px;
    font-size: 13px;
}
QLineEdit[dense="true"]:hover, QComboBox[dense="true"]:hover { border-color: %(primary_hover)s; }
/* 日期/时间框带内部按钮，基础 min-height 需比普通输入框少 2px 才能同高 */
QDateTimeEdit, QTimeEdit { min-height: 21px; }
QLineEdit:hover, QComboBox:hover { border-color: %(primary_hover)s; }
QLineEdit:focus, QComboBox:focus, QSpinBox:focus { border: 1px solid %(primary)s; }
QLineEdit::placeholder { color: %(text_tertiary)s; }
QComboBox::drop-down { border: none; width: 20px; }
/* 下拉箭头必须自己给图：给 drop-down 设了样式后 Qt 就不再画默认箭头（设置页实测） */
QComboBox::down-arrow {
    image: url("%(icon_dir)s/chevron-down.svg");
    width: 12px;
    height: 12px;
}
QComboBox QAbstractItemView {
    background: %(card_bg)s; border: 1px solid %(border)s;
    selection-background-color: %(primary_bg)s; selection-color: %(text)s;
    outline: none;
}
/* 勾选框已由自绘 CheckMark 取代（方形 + 初音色对勾，2026-12-09 反馈 7） */

/* 数字框的上下按钮：不设会挤成一条竖杠（设置页实测） */

/* 数字框：直接隐藏上下按钮（Naive UI 风格；键盘输入/滚轮仍然可用），
   否则默认样式在 30px 高度里会被挤成一条竖杠（设置页实测）。 */
QSpinBox, QDoubleSpinBox { padding-right: 8px; }
QSpinBox::up-button, QSpinBox::down-button,
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {
    width: 0;
    height: 0;
    border: none;
}

/* ===== 表格（日志/任务列表，天然虚拟化）===== */
QTableView, QTreeView, QListView {
    background: %(card_bg)s;
    border: 1px solid %(border)s;
    border-radius: 4px;
    gridline-color: %(surface_alt)s;
    selection-background-color: %(primary_bg)s;
    selection-color: %(text)s;
    alternate-background-color: %(page_bg)s;
}
QTableView::item, QTreeView::item { padding: 2px 6px; }
QHeaderView::section {
    background: %(surface)s;
    border: none;
    border-bottom: 1px solid %(border)s;
    padding: 6px 8px;
    color: %(text_secondary)s;
    font-weight: 600;
}
QHeaderView::section:first { border-top-left-radius: 4px; }
QTableCornerButton::section { background: %(surface)s; border: none; }

/* ===== 卡片墙（QListView IconMode，卡片由 delegate 绘制）===== */
QListView#CardWall {
    background: transparent;
    border: none;
}
QListView#CardWall::item { background: transparent; }

/* ===== 滚动条（Naive 风格细条）===== */
QScrollBar:vertical { background: transparent; width: 10px; margin: 0; }
QScrollBar::handle:vertical { background: %(switch_off)s; border-radius: 5px; min-height: 30px; }
QScrollBar::handle:vertical:hover { background: %(border_strong)s; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 0; }
QScrollBar::handle:horizontal { background: %(switch_off)s; border-radius: 5px; min-width: 30px; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }

/* ===== 弹窗 / 菜单 / 提示 ===== */
QDialog { background: %(card_bg)s; }
QMenu {
    background: %(card_bg)s;
    border: 1px solid %(border)s;
    border-radius: 6px;
    padding: 2px;
}
QMenu::item { padding: 2px 24px 2px 10px; border-radius: 4px; }
QMenu::item:selected { background: %(primary_bg)s; color: %(primary)s; }
QMenu::item:disabled { color: %(disabled)s; }
QMenu::separator { height: 1px; background: %(border)s; margin: 2px 8px; }
QToolTip {
    background: %(card_bg)s;
    color: %(text)s;
    border: 1px solid %(border)s;
    border-radius: 4px;
    padding: 2px 6px;
    font-size: 12px;
}

/* ===== 其他容器 ===== */
QSplitter::handle { background: %(border)s; }
QSplitter::handle:horizontal { width: 1px; }
QScrollArea { border: none; }
QFrame#Divider { background: %(border)s; max-height: 1px; border: none; }
QFrame#Panel { background: %(card_bg)s; border: 1px solid %(border)s; border-radius: 6px; }
"""


def qss() -> str:
    """生成完整 QSS（token 变更后无需刷新步骤，重启 UI 即生效）。

    模板里按**基准像素**书写（15px/30px/10px…），最后统一用 ``_scale_px_css``
    乘 ``SCALE`` —— 这样不会漏掉某个 padding/radius（delegate 与 QSS 共用一套缩放）。
    """
    values = dict(COLORS)
    values["font_family"] = FONT_FAMILY
    values["font_medium"] = BASE_FONT_SIZE["medium"]
    values["control_h"] = BASE_CONTROL_HEIGHT
    values["icon_dir"] = ICON_DIR
    return _scale_px_css(_QSS % values)


#: QSS 模板里书写的基准值（真实值再乘 SCALE）
BASE_FONT_SIZE = {"medium": 15}
BASE_CONTROL_HEIGHT = 30

_PX_RE = re.compile(r"(?<![\w.%])(\d+)px")


def _scale_px_css(css: str) -> str:
    """把 QSS 里的 ``Npx`` 统一乘 ``SCALE``（1px 边框保持 1px，放大后更干净）。"""
    def _one(match: re.Match) -> str:
        value = int(match.group(1))
        if value <= 1:
            return f"{value}px"
        return f"{px(value)}px"

    return _PX_RE.sub(_one, css)
