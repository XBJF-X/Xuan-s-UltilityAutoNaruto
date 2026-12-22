# -*- coding: utf-8 -*-
"""日/夜主题管理器（跟随 Windows + 手动覆盖持久化）。

设计（2026-12-08 用户要求）：
* 默认 ``auto``：跟随 Windows 应用深浅色。优先用 Qt 6.5+ 的
  ``QGuiApplication.styleHints().colorScheme()``（Windows 上会自动跟随系统）；
  Qt 返回 Unknown 时回退注册表 ``AppsUseLightTheme``，并用 3s 定时器兜底轮询。
* 手动覆盖：顶栏按钮左键在浅/深之间切换即进入手动模式，写入
  ``QStandardPaths.AppConfigLocation/ui_theme.json``，重启后仍按手动值；
  右键菜单可切回"跟随系统"。
* 测试/截图：环境变量 ``XUAN_THEME_MODE=auto|light|dark`` 强制模式且不持久化；
  ``XUAN_UI_PREFS_FILE`` 可覆盖偏好文件路径（测试隔离）。
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QStandardPaths, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication

from ui.resources import theme

logger = logging.getLogger("UITheme")

MODE_AUTO = "auto"
MODE_LIGHT = "light"
MODE_DARK = "dark"
VALID_MODES = (MODE_AUTO, MODE_LIGHT, MODE_DARK)

_app: QApplication | None = None
_mode: str = MODE_AUTO
_initialized = False
_timer: QTimer | None = None
_subscribers: list[Callable[[str, str], None]] = []
_last_applied = ""


# ============================================================= 偏好持久化
def prefs_path() -> Path:
    """主题偏好文件路径（测试可用环境变量覆盖）。"""
    override = os.environ.get("XUAN_UI_PREFS_FILE", "").strip()
    if override:
        return Path(override)
    base = QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.AppConfigLocation)
    if not base:
        base = str(Path.home() / ".xuan")
    return Path(base) / "ui_theme.json"


def load_mode() -> str:
    """读取持久化模式；环境变量优先；文件缺失/损坏回退 auto。"""
    forced = os.environ.get("XUAN_THEME_MODE", "").strip().lower()
    if forced in VALID_MODES:
        return forced
    path = prefs_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        mode = str(data.get("mode") or MODE_AUTO).strip().lower()
        return mode if mode in VALID_MODES else MODE_AUTO
    except FileNotFoundError:
        return MODE_AUTO
    except (OSError, ValueError, TypeError) as e:
        logger.warning("读取主题偏好失败（回退 auto）：%s", e)
        return MODE_AUTO


def _force_mode() -> str:
    forced = os.environ.get("XUAN_THEME_MODE", "").strip().lower()
    return forced if forced in VALID_MODES else ""


def save_mode(mode: str) -> None:
    """保存模式；环境变量强制时跳过（测试/截图不污染用户偏好）。"""
    if _force_mode():
        return
    path = prefs_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps({"mode": mode}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        logger.warning("保存主题偏好失败（不影响本次切换）：%s", e)


# ============================================================= 系统主题
def _registry_uses_light() -> str:
    """Windows 注册表读取应用深浅色（Qt 返回 Unknown 时的兜底）。"""
    if sys.platform != "win32":
        return ""
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        )
        try:
            value, _kind = winreg.QueryValueEx(key, "AppsUseLightTheme")
        finally:
            winreg.CloseKey(key)
        return MODE_LIGHT if int(value) else MODE_DARK
    except (OSError, ValueError, TypeError):
        return ""


def system_theme() -> str:
    """系统当前应用主题：light / dark（无法判断时 light）。"""
    try:
        app = QGuiApplication.instance()
        if app is not None:
            scheme = app.styleHints().colorScheme()
            name = str(getattr(scheme, "name", scheme)).lower()
            if "dark" in name:
                return MODE_DARK
            if "light" in name:
                return MODE_LIGHT
    except (AttributeError, RuntimeError) as e:
        logger.debug("Qt colorScheme 不可用：%s", e)
    return _registry_uses_light() or MODE_LIGHT


def resolved_theme(mode: str | None = None) -> str:
    """模式 → 实际色板（auto 走系统；非法值回退 auto）。"""
    current = (mode or _mode).strip().lower()
    if current == MODE_LIGHT:
        return MODE_LIGHT
    if current == MODE_DARK:
        return MODE_DARK
    return system_theme()


def current_mode() -> str:
    return _mode


def is_following_system() -> bool:
    return _mode == MODE_AUTO


# ============================================================= 应用主题
def _build_palette() -> QPalette:
    c = theme.COLORS
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: "page_bg",
        QPalette.ColorRole.WindowText: "text",
        QPalette.ColorRole.Base: "card_bg",
        QPalette.ColorRole.AlternateBase: "surface_alt",
        QPalette.ColorRole.Text: "text",
        QPalette.ColorRole.Button: "card_bg",
        QPalette.ColorRole.ButtonText: "text",
        QPalette.ColorRole.Highlight: "primary",
        QPalette.ColorRole.HighlightedText: "on_primary",
        QPalette.ColorRole.ToolTipBase: "card_bg",
        QPalette.ColorRole.ToolTipText: "text",
        QPalette.ColorRole.PlaceholderText: "text_tertiary",
    }
    for role, token in roles.items():
        palette.setColor(role, QColor(c[token]))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText,
                 QPalette.ColorRole.WindowText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(c["disabled"]))
    return palette


def apply(resolved: str | None = None) -> str:
    """按当前模式（或指定解析结果）重建 QSS/Palette 并广播刷新。"""
    global _last_applied
    name = resolved if resolved in (MODE_LIGHT, MODE_DARK) else resolved_theme()
    theme.set_palette(name)
    app = _app or QApplication.instance()
    if app is not None:
        app.setStyleSheet(theme.qss())
        app.setPalette(_build_palette())
        for widget in app.allWidgets():
            try:
                refresh = getattr(widget, "refresh_theme", None)
                if callable(refresh):
                    refresh()
                widget.update()
            except (RuntimeError, AttributeError, TypeError) as e:
                logger.debug("主题刷新控件跳过（已销毁/不支持）: %s", e)
                continue
    if name != _last_applied:
        _last_applied = name
        for callback in list(_subscribers):
            try:
                callback(_mode, name)
            except Exception as e:  # noqa: BLE001 - 订阅者异常不影响主题应用
                logger.warning("主题订阅回调失败：%s", e)
    return name


def subscribe(callback: Callable[[str, str], None]) -> None:
    """注册主题变化回调 ``(mode, resolved)``；重复注册忽略。"""
    if callback not in _subscribers:
        _subscribers.append(callback)


def _on_system_scheme_changed(_scheme=None) -> None:
    if _mode == MODE_AUTO:
        apply()


def _poll_system_theme() -> None:
    """注册表兜底轮询（仅 auto 模式；Qt colorScheme Unknown 的机器也能跟随）。"""
    if _mode != MODE_AUTO:
        return
    if resolved_theme() != _last_applied:
        apply()


# ============================================================= 模式切换
def set_mode(mode: str, *, persist: bool = True) -> str:
    """设置模式并立即应用；persist=False 用于测试临时切换。"""
    global _mode
    normalized = str(mode or "").strip().lower()
    if normalized not in VALID_MODES:
        normalized = MODE_AUTO
    _mode = normalized
    if persist:
        save_mode(_mode)
    apply()
    return _mode


def toggle() -> str:
    """顶栏左键：跟随系统 → 切到系统相反色；手动模式 → 在浅/深之间切。"""
    target = MODE_DARK if resolved_theme() == MODE_LIGHT else MODE_LIGHT
    return set_mode(target)


def init(app: QApplication | None = None) -> None:
    """初始化（build_app 调用；幂等）：加载偏好、连接系统变化、应用主题。"""
    global _app, _mode, _initialized, _timer
    _app = app or QApplication.instance()
    if _initialized:
        apply()
        return
    _mode = load_mode()
    try:
        hints = _app.styleHints() if _app is not None else None
        if hints is not None:
            hints.colorSchemeChanged.connect(_on_system_scheme_changed)
    except (AttributeError, RuntimeError) as e:
        logger.debug("连接 colorSchemeChanged 失败：%s", e)
    if sys.platform == "win32" and _app is not None:
        _timer = QTimer(_app)
        _timer.setInterval(3000)
        _timer.timeout.connect(_poll_system_theme)
        _timer.start()
    _initialized = True
    apply()


__all__ = [
    "MODE_AUTO", "MODE_LIGHT", "MODE_DARK", "VALID_MODES",
    "init", "apply", "set_mode", "toggle", "subscribe",
    "current_mode", "resolved_theme", "system_theme", "is_following_system",
    "load_mode", "save_mode", "prefs_path",
]
