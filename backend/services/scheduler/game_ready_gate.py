# -*- coding: utf-8 -*-
"""启动就绪门禁状态机（2026-12 重构批次 A）。

原实现把状态保存在 ``SchedulerService._ensure_game_ready()`` 的局部变量里
（state/last_name/confirm/clicked/announced_* 等）。本类把同一状态收进显式对象，
服务侧只提供设备/识别/生命周期回调。

不使用 wall-clock 失败预算：只按“前台 / 登录页 / 可操作场景”推进，用户取消才退出。
"""
from __future__ import annotations

import enum
import logging
import time
from dataclasses import dataclass
from typing import Callable, Optional

from backend.services.watchdog_service import is_playable_scene

#: 轮询间隔（秒）：只作为采样频率，不是等待/失败超时
GAME_READY_INTERVAL = 1.5
#: 同一已知场景连续多少帧才算稳定（防过渡动画/偶发误判）
GAME_READY_CONFIRM = 2
#: 登录页场景名与前缀（识别器返回 "登录界面-开始游戏" / "登录界面-xxx"）
GAME_LOGIN_SCENE = "登录界面-开始游戏"
GAME_LOGIN_SCENE_PREFIX = "登录界面"
#: 一次门禁里最多自动点几次「开始游戏」（防止点不动时无限点）
GAME_LOGIN_CLICK_LIMIT = 5
#: 两次「开始游戏」之间至少间隔多久（输入通道不稳时别连点浪费机会）
GAME_LOGIN_CLICK_INTERVAL = 4.0
#: 输入通道未就绪时主动重建控制实例的间隔（秒）
GAME_CONTROL_RECOVER_INTERVAL = 3.0


class GameReadyState(enum.Enum):
    """门禁内部相位（供日志/快照排查）。"""

    WAIT_FOREGROUND = "wait_foreground"
    LOGIN = "click_login"
    WAIT_SCENE = "wait_scene"
    READY = "ready"
    CANCELLED = "cancelled"


@dataclass
class GameReadyResult:
    ok: bool
    message: str = ""
    state: GameReadyState = GameReadyState.WAIT_SCENE
    clicks: int = 0

    def as_tuple(self) -> tuple[bool, str]:
        return self.ok, self.message


@dataclass
class GameReadyHooks:
    """门禁与外部世界的唯一接口（不持有 SchedulerService 回指）。"""

    read_scene_name: Callable[[], str]
    is_foreground: Callable[[], bool]
    control_ready: Callable[[], bool]
    recover_control: Callable[[], None]
    click_login_start: Callable[[], bool]
    app_start: Callable[[], None]
    set_phase: Callable[[str], None]
    should_cancel: Callable[[], bool]
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic


class GameReadyGate:
    """显式状态机：WAIT_FOREGROUND → LOGIN / WAIT_SCENE → READY。"""

    def __init__(self, hooks: GameReadyHooks,
                 logger: Optional[logging.Logger] = None) -> None:
        self.hooks = hooks
        self.logger = logger or logging.getLogger("GameReadyGate")
        self.state = GameReadyState.WAIT_SCENE
        self.last_name = ""
        self.confirm = 0
        self.clicks = 0
        self.last_login_click_at = -1e9
        self.announced_foreground = False
        self.announced_wait = False
        self.control_warned = False
        self.last_control_recover = 0.0
        self.app_start_attempted = False

    # ---------------------------------------------------------------- 快照
    def snapshot(self) -> dict:
        return {
            "state": self.state.value,
            "scene": self.last_name,
            "confirm": self.confirm,
            "clicks": self.clicks,
            "control_warned": self.control_warned,
        }

    # ---------------------------------------------------------------- 主流程
    def ensure_ready(self) -> GameReadyResult:
        self.state = GameReadyState.WAIT_FOREGROUND
        self.last_name = ""
        self.confirm = 0
        self.clicks = 0
        self.last_login_click_at = -1e9
        self.announced_foreground = False
        self.announced_wait = False
        self.control_warned = False
        self.last_control_recover = 0.0
        self.app_start_attempted = False

        self.hooks.set_phase("等待火影进入可识别画面…（登录页会自动点开始游戏）")
        while True:
            if self.hooks.should_cancel():
                self.state = GameReadyState.CANCELLED
                return GameReadyResult(False, "启动已被取消",
                                       GameReadyState.CANCELLED, self.clicks)

            now = self.hooks.clock()
            self._recover_control_if_needed(now)

            if not self.hooks.is_foreground():
                self._ensure_foreground()
                self.hooks.sleep(GAME_READY_INTERVAL)
                continue

            name = str(self.hooks.read_scene_name() or "")
            if name and name.startswith(GAME_LOGIN_SCENE_PREFIX):
                self._handle_login(name, now)
                self.hooks.sleep(GAME_READY_INTERVAL)
                continue

            if name and is_playable_scene(name):
                self._handle_known_scene(name)
                if self.confirm >= GAME_READY_CONFIRM:
                    self.state = GameReadyState.READY
                    self.logger.info("火影画面已就绪：%s（连续 %d 帧）",
                                     name, self.confirm)
                    return GameReadyResult(True, "", GameReadyState.READY,
                                           self.clicks)
            else:
                self._handle_unknown(name)
            self.hooks.sleep(GAME_READY_INTERVAL)

    # ---------------------------------------------------------------- 内部
    def _recover_control_if_needed(self, now: float) -> None:
        if self.hooks.control_ready():
            return
        if now - self.last_control_recover < GAME_CONTROL_RECOVER_INTERVAL:
            return
        self.last_control_recover = now
        self.logger.warning("启动门禁：输入通道未就绪，主动重建控制实例…")
        try:
            self.hooks.recover_control()
        except Exception as e:
            self.logger.warning("启动门禁：主动重建控制实例异常: %s", e)

    def _ensure_foreground(self) -> None:
        if not self.app_start_attempted:
            self.app_start_attempted = True
            try:
                self.hooks.app_start()
            except Exception as e:
                self.logger.warning("启动门禁：拉起游戏失败: %s", e)
        if self.state is not GameReadyState.WAIT_FOREGROUND:
            self.state = GameReadyState.WAIT_FOREGROUND
            self.hooks.set_phase("等待火影回到前台…")
        if not self.announced_foreground:
            self.announced_foreground = True
            self.logger.info("等待火影回到前台…")

    def _handle_login(self, name: str, now: float) -> None:
        self.confirm = 0
        self.last_name = name
        self.state = GameReadyState.LOGIN
        self.hooks.set_phase(f"检测到登录页（{name}），等待点击开始游戏…")
        if not self.hooks.control_ready():
            if not self.control_warned:
                self.control_warned = True
                self.logger.warning("检测到登录页，但输入通道尚未就绪，先等待恢复…")
            return
        self.control_warned = False
        if (self.clicks < GAME_LOGIN_CLICK_LIMIT
                and now - self.last_login_click_at >= GAME_LOGIN_CLICK_INTERVAL):
            self.clicks += 1
            self.last_login_click_at = now
            self.logger.info("检测到登录页（%s），点击「开始游戏」(%d/%d)",
                             name, self.clicks, GAME_LOGIN_CLICK_LIMIT)
            self.hooks.click_login_start()

    def _handle_known_scene(self, name: str) -> None:
        self.confirm = self.confirm + 1 if name == self.last_name else 1
        self.last_name = name
        self.state = GameReadyState.WAIT_SCENE
        self.hooks.set_phase(f"等待可操作画面（当前：{name}）")

    def _handle_unknown(self, name: str) -> None:
        self.confirm = 0
        self.last_name = name
        self.state = GameReadyState.WAIT_SCENE
        self.hooks.set_phase(f"等待可操作画面（当前：{name or '无法识别'}）")
        if not self.announced_wait:
            self.announced_wait = True
            self.logger.info("等待火影进入可识别画面（当前：%s）",
                             name or "无法识别/截图失败")


__all__ = [
    "GameReadyGate", "GameReadyHooks", "GameReadyResult", "GameReadyState",
    "GAME_READY_INTERVAL", "GAME_READY_CONFIRM", "GAME_LOGIN_SCENE",
    "GAME_LOGIN_SCENE_PREFIX", "GAME_LOGIN_CLICK_LIMIT",
    "GAME_LOGIN_CLICK_INTERVAL", "GAME_CONTROL_RECOVER_INTERVAL",
]
