# -*- coding: utf-8 -*-
"""图标加载：``ui/resources/icons/*.svg`` → 按颜色染色的 ``QIcon``。

图标来源是前端现用的 ``@vicons/material``（Material Design），由
``scripts/extract_ui_icons.py`` 导出成 SVG，保证新旧界面"同一套图标"。

SVG 里写 ``fill="currentColor"``，Qt 的 SVG 渲染器不认这个关键字（会当黑色），
所以这里把 SVG 渲染成 QPixmap 后用 ``SourceIn`` 合成目标颜色——这样一套 SVG
可以出任意颜色的图标（常态 / 悬停 / 禁用），无需为每个颜色存一份文件。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

ICON_DIR = Path(__file__).resolve().parent / "icons"

#: 默认色素占位（运行期按当前主题 COLORS["text_secondary"] 解析，不冻结浅色值）
DEFAULT_COLOR = ""

_cache: dict[tuple[str, str, int], QIcon] = {}


def icon_path(name: str) -> Path:
    return ICON_DIR / f"{name}.svg"


def available(name: str) -> bool:
    return icon_path(name).exists()


def tinted_pixmap(name: str, color: str = DEFAULT_COLOR, size: int = 24,
                  scale: float = 1.0) -> QPixmap:
    """渲染指定颜色/尺寸的图标位图；图标缺失时返回空 QPixmap（调用方自行降级）。"""
    if not color:
        from ui.resources import theme
        color = theme.COLORS["text_secondary"]
    path = icon_path(name)
    px = int(round(size * scale))
    if not path.exists():
        return QPixmap()
    renderer = QSvgRenderer(str(path))
    if not renderer.isValid():
        return QPixmap()
    pm = QPixmap(px, px)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    renderer.render(painter, QRectF(0, 0, px, px))
    # 用源内合成把整片像素染成目标色（保留抗锯齿 alpha）
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(pm.rect(), QColor(color))
    painter.end()
    pm.setDevicePixelRatio(scale)
    return pm


def icon(name: str, color: str = DEFAULT_COLOR, size: int = 24) -> QIcon:
    """取一个按颜色染色的图标（带缓存）。

    高分屏：``tinted_pixmap`` 会按 devicePixelRatio 渲染多档位，这里按 1x/2x 各塞一份。
    """
    if not color:
        from ui.resources import theme
        color = theme.COLORS["text_secondary"]
    key = (name, color, size)
    cached = _cache.get(key)
    if cached is not None:
        return cached
    result = QIcon()
    for scale in (1.0, 2.0):
        pm = tinted_pixmap(name, color, size, scale)
        if pm.isNull():
            continue
        result.addPixmap(pm)
    _cache[key] = result
    return result


def icon_size(size: int) -> QSize:
    return QSize(size, size)
