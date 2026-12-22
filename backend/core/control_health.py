# -*- coding: utf-8 -*-
"""输入通道健康总线（minitouch / 触控后端）。

## 为什么需要它

`MiniTouch.click()` 在"控制实例未就绪"时是**直接 return** 的：任务照旧一轮轮点，
屏幕上什么都不会发生；连接断开（WinError 10053）时同理（只是多一条重建日志）。
也就是说"点击器死了"这件事以前**没有任何人知道**，任务会一直空转。

用户要求把它纳入超时监视器，让 watchdog 成为"调度器还能不能推进"的唯一判断者：

    MiniTouch（每次点击/重建） → control_health（时间戳） → watchdog._check_once()
        → FreezeEvent(CONTROL_LOST) → RecoveryController：停任务 → 等重连 → 停调度器

层级：放在 ``core``，``core.legacy.Control``（写）与 ``services``（读）都能用，
不违反「services 不得 import api」。

## 为什么按串口分开记

同一个进程里可以并行跑多个配置（Config_1..Config_5），各自连不同模拟器。
如果只存一份全局状态，A 的 minitouch 挂了会把 B 的任务也判成"输入通道失效"。
因此按 ``serial`` 分桶（未给 serial 时落 ``""`` 桶，兼容单配置/测试）。

## 读取语义（v0.19.1 修复）

* ``snapshot(serial)``：**按串口**读取；生产路径必须传串口；
* ``snapshot()`` / ``snapshot("")``：**聚合**所有桶（任一桶失败即失败），
  仅用于兼容旧调用/诊断，不再把"空桶"当成"全局健康"；
* ``snapshot_all()``：全部串口快照，供 API/日志展示。

旧实现 ``snapshot()`` 读空串桶，而 MiniTouch 按串口写入 → 恢复流程永远看到
"健康"，327 次 CONTROL_LOST 全部立即"恢复（重建 0 次）"。聚合语义保证
空串读取至少不会漏掉真实失败。

## 语义

* ``ok``：该串口最近一次操作成功（或从未失败过）；
* ``since``：``monotonic()`` 时间戳，表示"从这一刻起处于当前状态"（watchdog 用它与宽限期比较）；
* ``streak``：连续失败次数（成功一次清零）；
* ``rebuilds``：累计重建次数（仅用于日志/排查）。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class ControlHealth:
    """一条健康快照（不可变，可放心跨线程传）。"""

    ok: bool
    reason: str
    since: float
    streak: int
    rebuilds: int

    def failed_for(self, now: float | None = None) -> float:
        """已经失效多久（秒）；健康时返回 0。"""
        if self.ok:
            return 0.0
        return max(0.0, (now if now is not None else time.monotonic()) - self.since)


class _Entry:
    __slots__ = ("ok", "reason", "since", "streak", "rebuilds")

    def __init__(self) -> None:
        self.ok = True
        self.reason = ""
        self.since = time.monotonic()
        self.streak = 0
        self.rebuilds = 0

    def snapshot(self) -> ControlHealth:
        return ControlHealth(ok=self.ok, reason=self.reason, since=self.since,
                             streak=self.streak, rebuilds=self.rebuilds)


class ControlHealthBus:
    """线程安全的健康登记处（只存时间戳与计数，开销可忽略）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, _Entry] = {}

    def _entry(self, serial: str) -> _Entry:
        key = str(serial or "")
        entry = self._entries.get(key)
        if entry is None:
            entry = self._entries[key] = _Entry()
        return entry

    # ---------------- 写入 ----------------
    def report_ok(self, source: str = "", serial: str = "") -> None:
        """一次操作成功（点击/批量投递/滑动）。"""
        with self._lock:
            entry = self._entry(serial)
            if entry.ok and entry.streak == 0:
                return                      # 已经健康，不做无谓写入
            entry.ok = True
            entry.reason = ""
            entry.since = time.monotonic()
            entry.streak = 0
            _ = source

    def report_fail(self, reason: str, source: str = "", serial: str = "") -> None:
        """一次操作失败（未就绪 / 连接断开 / 其它异常）。"""
        with self._lock:
            entry = self._entry(serial)
            now = time.monotonic()
            entry.streak += 1
            if entry.ok:
                entry.since = now           # 失效计时从第一次失败开始
            entry.ok = False
            entry.reason = f"{reason}" + (f"（{source}）" if source else "")

    def report_rebuild(self, ok: bool, detail: str = "", serial: str = "") -> None:
        """记录一次"重建控制实例"的结果（不改变健康状态，只补计数与原因）。"""
        with self._lock:
            entry = self._entry(serial)
            entry.rebuilds += 1
            if not ok:
                entry.ok = False
                entry.reason = f"重建失败：{detail}" if detail else "重建失败"
                if entry.streak == 0:
                    entry.since = time.monotonic()

    def reset(self, serial: str = "") -> None:
        """释放控制实例/调度器停止时清零，避免上一轮状态影响下一轮。

        ``serial`` 为空时清空**全部**串口（调试/测试用）。
        """
        with self._lock:
            if not serial:
                self._entries.clear()
                return
            entry = self._entries.get(str(serial))
            if entry is not None:
                entry.ok = True
                entry.reason = ""
                entry.since = time.monotonic()
                entry.streak = 0

    # ---------------- 读取 ----------------
    def snapshot(self, serial: str | None = None) -> ControlHealth:
        """读取健康快照。

        - ``serial`` 非空：只读该串口；
        - ``serial`` 为 ``None``/空：聚合所有串口（任一失败即失败）。

        生产路径（watchdog / recovery）应显式传串口；聚合只作为兼容与兜底。
        """
        key = str(serial or "")
        if not key:
            return self.aggregate()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                # 没有该串口的记录：健康（"从没失败过"）
                return ControlHealth(ok=True, reason="", since=time.monotonic(),
                                     streak=0, rebuilds=0)
            return entry.snapshot()

    def snapshot_all(self) -> dict[str, ControlHealth]:
        """所有串口的健康快照（串口 -> 快照）。"""
        with self._lock:
            entries = list(self._entries.items())
        return {serial: entry.snapshot() for serial, entry in entries}

    def aggregate(self) -> ControlHealth:
        """聚合所有串口：任一桶失败即失败。

        没有记录时视为健康（进程刚启动/单配置测试）。
        """
        with self._lock:
            entries = list(self._entries.items())
        if not entries:
            return ControlHealth(ok=True, reason="", since=time.monotonic(),
                                 streak=0, rebuilds=0)
        total_rebuilds = sum(entry.rebuilds for _serial, entry in entries)
        failing = [(serial, entry) for serial, entry in entries if not entry.ok]
        if not failing:
            return ControlHealth(ok=True, reason="", since=time.monotonic(),
                                 streak=0, rebuilds=total_rebuilds)
        # 以最早失败的时间作为聚合 since；原因带上串口，便于日志定位
        first = min(failing, key=lambda item: item[1].since)[1]
        reasons: list[str] = []
        for serial, entry in failing:
            reason = entry.reason or "输入通道不可用"
            reasons.append(f"{serial or '默认'}: {reason}")
        return ControlHealth(
            ok=False,
            reason="；".join(dict.fromkeys(reasons)),
            since=first.since,
            streak=max(entry.streak for _serial, entry in failing),
            rebuilds=total_rebuilds,
        )

    @property
    def ok(self) -> bool:
        return self.snapshot().ok

    def stats(self, serial: str = "") -> dict:
        snap = self.snapshot(serial)
        return {
            "ok": snap.ok, "reason": snap.reason,
            "failed_for": round(snap.failed_for(), 2),
            "streak": snap.streak, "rebuilds": snap.rebuilds,
        }


def resolve_control_serial(device) -> str:
    """解析设备当前控制通道的实际串口。

    优先控制实例自己的 serial（MuMu 端口 +1 时配置值可能已过时），
    回退 ``device.serial``。任何异常返回空串，由调用方决定聚合/失败。
    """
    try:
        manager = getattr(device, "control_manager", None)
        control = manager.get_current_control() if manager is not None else None
        serial = str(getattr(control, "serial", "") or "")
        if serial:
            return serial
    except Exception:
        pass
    try:
        return str(getattr(device, "serial", "") or "")
    except Exception:
        return ""


def stable_control_key(device=None, serial: str = "",
                       config=None) -> str:
    """连点引擎/触点的稳定控制身份：优先 config_id；否则回退别名规范键。

    串口只作为命令寻址与旧调用兼容，不再作为长驻引擎的唯一键：同一配置的
    控制通道从 emulator-5556 切到 127.0.0.1:5557 时仍命中同一稳定身份。
    """
    cfg = config if config is not None else getattr(device, "config", None)
    config_id = ""
    if cfg is not None:
        try:
            config_id = str(getattr(getattr(cfg, "config_path", None), "stem", "")
                            or getattr(cfg, "config_id", "") or "")
        except Exception:
            config_id = ""
    if config_id:
        return f"config:{config_id}"
    current = resolve_control_serial(device) if device is not None else ""
    current = str(current or serial or "").strip().replace("：", ":")
    if not current:
        return ""
    try:
        from backend.core.legacy.Control.adb_bootstrap import (
            normalize_serial, serial_aliases,
        )
        normalized = normalize_serial(current)
        aliases = sorted(serial_aliases(normalized))
        return aliases[0] if aliases else normalized
    except Exception:
        return current


#: 进程级单例（MiniTouch 写、watchdog 读）
control_health = ControlHealthBus()


__all__ = ["ControlHealth", "ControlHealthBus", "control_health",
           "resolve_control_serial", "stable_control_key"]
