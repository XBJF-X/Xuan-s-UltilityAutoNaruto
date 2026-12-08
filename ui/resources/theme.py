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
from pathlib import Path

from PySide6.QtGui import QFont

#: 图标目录（QSS 里 url() 用绝对路径，避免受工作目录影响）
ICON_DIR = (Path(__file__).resolve().parent / "icons").as_posix()

#: 全局缩放（字/图标/间距/行高一起放大）。默认 1.25 —— 用户在 1920×1080 上
#: 觉得原来的 15px 基准偏小。可用环境变量 ``XUAN_UI_SCALE`` 临时改（1.0~2.0）。
#: 说明：**所有像素尺寸都必须走 ``px()``**，否则缩放不彻底（delegate 里的
#: 硬编码像素最容易漏）。
SCALE = float(os.environ.get("XUAN_UI_SCALE") or 1.25)
SCALE = min(2.0, max(1.0, SCALE))


def px(value: float) -> int:
    """按 ``SCALE`` 缩放一个像素值（至少 1px）。"""
    return max(1, int(round(float(value) * SCALE)))


#: 颜色 token ｜ 括号内是它在现有前端源码里的出现次数
COLORS = {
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
}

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
    padding: 4px 12px;
    min-height: %(control_h)dpx;
    color: %(text)s;
}
QPushButton:hover { border-color: %(primary)s; color: %(primary)s; }
QPushButton:pressed { border-color: %(primary_active)s; color: %(primary_active)s; }
QPushButton:disabled { color: %(disabled)s; border-color: %(border)s; background: %(page_bg)s; }
QPushButton[variant="primary"] {
    background: %(primary)s; border: 1px solid %(primary)s; color: #ffffff;
}
QPushButton[variant="primary"]:hover { background: %(primary_hover)s; border-color: %(primary_hover)s; color: #ffffff; }
QPushButton[variant="primary"]:pressed { background: %(primary_active)s; border-color: %(primary_active)s; }
QPushButton[variant="primary"]:disabled {
    background: %(border_strong)s; border-color: %(border_strong)s; color: #ffffff;
}
QPushButton[variant="danger"] { color: %(danger)s; border-color: %(border_strong)s; }
QPushButton[variant="danger"]:hover { color: #ffffff; background: %(danger)s; border-color: %(danger)s; }
QPushButton[variant="text"] { border: none; background: transparent; padding: 4px 6px; }
QPushButton[variant="text"]:hover { background: %(surface)s; color: %(primary)s; }

/* 紧凑按钮（2026-12-08）：工具栏/属性面板不再使用 38~40px 的大按钮 */
QPushButton[variant="toolbar"] {
    padding: 0px 10px; min-height: 24px; font-size: 14px;
}
QPushButton[variant="compact"] {
    padding: 0px 8px; min-height: 22px; font-size: 13px;
}
QPushButton[variant="toolbar"]:hover, QPushButton[variant="compact"]:hover {
    border-color: %(primary)s; color: %(primary)s;
}
QPushButton[variant="toolbar"][accent="true"],
QPushButton[variant="compact"][accent="true"] {
    background: %(primary)s; border: 1px solid %(primary)s; color: #ffffff;
}
QPushButton[variant="toolbar"][accent="true"]:hover,
QPushButton[variant="compact"][accent="true"]:hover {
    background: %(primary_hover)s; border-color: %(primary_hover)s; color: #ffffff;
}
QPushButton[variant="toolbar"][accent="true"]:pressed,
QPushButton[variant="compact"][accent="true"]:pressed {
    background: %(primary_active)s; border-color: %(primary_active)s;
}
QPushButton[variant="toolbar"][accent="true"]:disabled,
QPushButton[variant="compact"][accent="true"]:disabled {
    background: %(border_strong)s; border-color: %(border_strong)s; color: #ffffff;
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

/* ===== 输入类 ===== */
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
    background: %(card_bg)s;
    border: 1px solid %(border_strong)s;
    border-radius: 4px;
    padding: 2px 8px;
    min-height: %(control_h)dpx;
    selection-background-color: %(primary_bg)s;
    selection-color: %(text)s;
}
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
QCheckBox { spacing: 6px; }
QCheckBox::indicator { width: 16px; height: 16px; border-radius: 3px; border: 1px solid %(border_strong)s; background: #ffffff; }
QCheckBox::indicator:checked { background: %(primary)s; border-color: %(primary)s; }

/* 数字框的上下按钮：不设会挤成一条竖杠（设置页实测） */
/* 任务树右侧的启用开关（小圆点，别用默认的大方块） */
QCheckBox[role="switch"] { spacing: 0px; }
QCheckBox[role="switch"]::indicator {
    width: 14px; height: 14px; border-radius: 7px;
    border: 1px solid #d9d9d9; background: #ffffff;
}
QCheckBox[role="switch"]::indicator:checked {
    background: #1677ff; border-color: #1677ff;
}
QCheckBox[role="switch"]::indicator:hover { border-color: #1677ff; }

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
QScrollBar::handle:vertical { background: #d9d9d9; border-radius: 5px; min-height: 30px; }
QScrollBar::handle:vertical:hover { background: %(border_strong)s; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 0; }
QScrollBar::handle:horizontal { background: #d9d9d9; border-radius: 5px; min-width: 30px; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }

/* ===== 弹窗 / 菜单 / 提示 ===== */
QDialog { background: %(card_bg)s; }
QMenu {
    background: %(card_bg)s;
    border: 1px solid %(border)s;
    border-radius: 6px;
    padding: 4px;
}
QMenu::item { padding: 6px 28px 6px 12px; border-radius: 4px; }
QMenu::item:selected { background: %(primary_bg)s; color: %(primary)s; }
QMenu::item:disabled { color: %(disabled)s; }
QMenu::separator { height: 1px; background: %(border)s; margin: 4px 8px; }
QToolTip {
    background: %(card_bg)s;
    color: %(text)s;
    border: 1px solid %(border)s;
    border-radius: 4px;
    padding: 4px 8px;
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
