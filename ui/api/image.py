# -*- coding: utf-8 -*-
"""图片解码小工具（后端返回的截图既有 data URL，也有裸 base64）。

真实契约（``GET /api/device/{id}/screenshot``）::

    {"image": "data:image/png;base64,iVBORw0KGgo..."}

带 ``data:`` 前缀。直接 ``base64.b64decode(整串)`` 会抛
"Invalid base64-encoded string" → 界面显示"截图解码失败（base64 非法）"。
所以统一走这里：剥前缀、去空白、补 padding，两种形态都能吃。
"""

from __future__ import annotations

import base64
import binascii

try:
    from PySide6.QtGui import QPixmap
except ImportError:                                  # pragma: no cover
    QPixmap = None                                   # type: ignore[assignment]


def decode_base64_image(text: str) -> bytes | None:
    """把 data URL 或裸 base64 解成图片字节；非法输入返回 None。"""
    if not text:
        return None
    data = str(text).strip()
    if data.startswith("data:"):
        _header, _sep, data = data.partition(",")
    data = "".join(data.split())                     # 去换行/空格
    if not data:
        return None
    try:
        raw = base64.b64decode(data + "=" * (-len(data) % 4))
    except (binascii.Error, ValueError):
        return None
    return raw or None


def to_pixmap(text: str):
    """data URL / base64 → QPixmap；失败返回 None。"""
    if QPixmap is None:                              # pragma: no cover
        return None
    raw = decode_base64_image(text)
    if not raw:
        return None
    pixmap = QPixmap()
    if not pixmap.loadFromData(raw) or pixmap.isNull():
        return None
    return pixmap


__all__ = ["decode_base64_image", "to_pixmap"]
