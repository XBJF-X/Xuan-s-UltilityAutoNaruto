# -*- coding: utf-8 -*-
"""全局 ADB server 协调器：避免单配置恢复打断其他配置。

背景（2026-12-15 两个配置同时 MiniTouch 失效）：
- ADB server 是主机级共享进程（默认 5037），`adb kill-server` 会影响所有客户端；
- 旧 ``ensure_adb_device`` 允许任意配置在设备缺失时直接重扫 ADB server；
- 一台模拟器出问题，另一台正在运行的配置的 MiniTouch socket 也会被切断。

本模块提供进程内协调：
1. ``register`` / ``unregister``：登记当前活跃的 MiniTouch 设备（别名归一）；
2. ``can_rescan``：只有目标之外没有其他活跃设备、且 adb 设备列表里没有其他
   在线设备时，才允许重扫；
3. ``rescan``：在全局锁内执行一次 ``adb.server_kill()``，避免多个配置并发重扫；
4. 串口别名归一：``emulator-N`` 与 ``127.0.0.1:(N+1)`` 视为同一设备，
   防止同一台模拟器被误判成两个活跃配置。

注意：这是进程内协调；跨进程（人工 adb、其他工具）仍需通过“不要共享生产
ADB server”的测试/运行约定避免。显式用户操作（API 重启 ADB）走
``reset_server(force=True)``，只应由用户主动触发。
"""
from __future__ import annotations

import logging
import threading
from typing import Any

_logger = logging.getLogger("AdbSupervisor")


def _norm(serial: Any) -> str:
    return str(serial or "").strip().replace("：", ":")


class AdbSupervisor:
    """进程内 ADB server 重扫协调器。线程安全。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # 别名 key -> 活跃 owner 集合
        self._active: dict[str, set[str]] = {}

    @staticmethod
    def _aliases(serial: Any) -> set[str]:
        text = _norm(serial)
        if not text:
            return set()
        try:
            from backend.core.legacy.Control.adb_bootstrap import serial_aliases

            aliases = {_norm(s) for s in serial_aliases(text)}
        except Exception:
            aliases = {text}
        aliases.discard("")
        return aliases or {text}

    def _cleanup_owner(self, aliases: set[str], owner: str) -> None:
        for key in aliases:
            owners = self._active.get(key)
            if not owners:
                continue
            owners.discard(owner)
            if not owners:
                self._active.pop(key, None)

    def register(self, serial: Any, owner: str) -> None:
        """登记一个活跃 MiniTouch 会话；owner 应能唯一标识实例。"""
        owner = str(owner or "").strip()
        if not owner:
            return
        aliases = self._aliases(serial)
        with self._lock:
            for key in aliases:
                self._active.setdefault(key, set()).add(owner)

    def unregister(self, serial: Any, owner: str) -> None:
        """注销活跃会话（幂等；构造失败/释放/回滚都要调用）。"""
        owner = str(owner or "").strip()
        if not owner:
            return
        aliases = self._aliases(serial)
        with self._lock:
            self._cleanup_owner(aliases, owner)

    def active_owners(self) -> dict[str, set[str]]:
        with self._lock:
            return {key: set(owners) for key, owners in self._active.items()}

    def has_other_active(self, serial: Any) -> bool:
        """目标设备（含别名）之外是否还有活跃 MiniTouch 会话。"""
        aliases = self._aliases(serial)
        with self._lock:
            for key, owners in self._active.items():
                if key in aliases:
                    continue
                if owners:
                    return True
        return False

    def can_rescan(self, serial: Any, states: dict | None = None) -> bool:
        """是否允许目标配置触发全局 ADB 重扫。

        两个条件同时满足才允许：
        - 没有其他活跃 MiniTouch 会话；
        - ``states`` 中没有其他在线（device）设备（防止未登记的外部/人工设备
          也在使用同一个 server）。
        """
        if self.has_other_active(serial):
            return False
        aliases = self._aliases(serial)
        for device_serial, state in (states or {}).items():
            if str(state) != "device":
                continue
            if _norm(device_serial) in aliases:
                continue
            return False
        return True

    def rescan(self, serial: Any, adb: Any = None, logger=None,
               states: dict | None = None) -> bool:
        """受协调的 ADB server 重扫；返回是否真的执行了 server_kill。

        ``adb`` 默认取 adbutils.adb；调用方通常在 ``ensure_adb_device`` 中已
        取得它（测试可传假对象）。锁覆盖 kill 的整个窗口，避免两个配置同时重扫。
        """
        log = logger or _logger
        with self._lock:
            if not self.can_rescan(serial, states=states):
                log.info(
                    "检测到其他活跃/在线配置，跳过重启 adb server（避免打断其他配置；"
                    "串口=%s）", _norm(serial))
                return False
            log.info("adb 设备列表中暂未发现 %s，重启 adb server 重新扫描本机模拟器端口...",
                     _norm(serial))
            try:
                if adb is None:
                    from backend.runtime.adb_env import ensure_bundled_adb

                    ensure_bundled_adb()
                    from adbutils import adb as default_adb

                    adb = default_adb
                adb.server_kill()
                return True
            except Exception as e:
                log.debug("adb kill-server 失败（忽略，继续等待）: %s", e)
                return False

    def reset_server(self, adb: Any = None, *, force: bool = False,
                     reason: str = "", logger=None) -> bool:
        """显式重置 ADB server（仅用户主动操作/应用退出时使用）。

        ``force=False`` 时仍受其他活跃会话约束；API 的“重启 ADB 服务”是用户
        主动操作，传 ``force=True``，但会记录警告。
        """
        log = logger or _logger
        with self._lock:
            if not force:
                return self.rescan("", adb=adb, logger=log)
            if self._active:
                log.warning("显式重置 ADB server（%s）：仍有活跃会话 %s",
                            reason or "未说明", sorted(self._active))
            try:
                if adb is None:
                    from backend.runtime.adb_env import ensure_bundled_adb

                    ensure_bundled_adb()
                    from adbutils import adb as default_adb

                    adb = default_adb
                adb.server_kill()
                log.info("ADB server 已按显式请求重置（%s）", reason or "未说明")
                return True
            except Exception as e:
                log.warning("显式重置 ADB server 失败（%s）: %s", reason or "未说明", e)
                return False


_SUPERVISOR: AdbSupervisor | None = None
_SUPERVISOR_LOCK = threading.Lock()


def get_adb_supervisor() -> AdbSupervisor:
    global _SUPERVISOR
    with _SUPERVISOR_LOCK:
        if _SUPERVISOR is None:
            _SUPERVISOR = AdbSupervisor()
        return _SUPERVISOR


def reset_adb_supervisor() -> AdbSupervisor:
    """测试用：丢弃进程内注册状态（不得在运行中的生产流程调用）。"""
    global _SUPERVISOR
    with _SUPERVISOR_LOCK:
        _SUPERVISOR = AdbSupervisor()
        return _SUPERVISOR


__all__ = ["AdbSupervisor", "get_adb_supervisor", "reset_adb_supervisor"]
