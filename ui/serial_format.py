# -*- coding: utf-8 -*-
"""串口输入规范化与格式校验（UI 层，不依赖 backend）。

允许的串口形式只有两种（用户明确要求）：
- ``emulator-数字``
- ``127.0.0.1:端口``

全角冒号 ``：`` 自动替换为半角 ``:``。
"""

from __future__ import annotations

import re

EMULATOR_RE = re.compile(r"^emulator-\d+$", re.IGNORECASE)
LOOPBACK_RE = re.compile(r"^127\.0\.0\.1:(\d{1,5})$")
SERIAL_RE = re.compile(r"^(?:emulator-\d+|127\.0\.0\.1:\d+)$", re.IGNORECASE)
SERIAL_PLACEHOLDER = "接受emulator-xxxx 或 127.0.0.1:xxxxx格式"


def normalize_serial(value) -> str:
    """去空白 + 全角冒号转半角（不做其它猜测）。"""
    return str(value or "").strip().replace("：", ":")


def serial_error(value) -> str:
    """返回串口格式错误文案；空串表示格式合法（允许暂不填写）。"""
    text = normalize_serial(value)
    if not text:
        return ""
    if text.lower().startswith("emulator-"):
        if not EMULATOR_RE.match(text):
            return "emulator 串口格式不正确：应为 emulator-数字（如 emulator-5560）"
        return ""
    if text.startswith("127.0.0.1"):
        match = LOOPBACK_RE.match(text)
        if not match:
            return "127.0.0.1 串口格式不正确：应为 127.0.0.1:端口（如 127.0.0.1:16384）"
        port = int(match.group(1))
        if not 1 <= port <= 65535:
            return "串口端口必须是 1~65535"
        return ""
    return "串口必须以 emulator- 或 127.0.0.1: 开头"


def is_valid_serial(value) -> bool:
    return not serial_error(value)


__all__ = [
    "EMULATOR_RE", "LOOPBACK_RE", "SERIAL_RE", "normalize_serial",
    "SERIAL_PLACEHOLDER", "serial_error", "is_valid_serial",
]
