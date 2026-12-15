# -*- coding: utf-8 -*-
"""预约启动的配置持久化（不建 state 新文件）。

每个配置的 ``预约启动`` 顶层字段（列表）就是该配置预约的唯一事实源：
- 读取：遍历 ConfigService 已加载的配置（V3 合并会自动为旧配置补默认 ``[]``）；
- 写入：只改目标配置的 ``预约启动`` 后原子保存（Config 自带 .bak + tmp/replace）；
- 不存任务计划状态（实时查 Task Scheduler），不存运行中状态（由实时时间计算）。
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("ScheduleStore")


class ScheduleStoreError(RuntimeError):
    """预约持久化失败（配置不存在/写盘失败）。"""


class ConfigScheduleStore:
    """把预约列表读写到各配置 JSON 的 ``预约启动`` 字段。"""

    def __init__(self, config_service=None):
        self._config_service = config_service
        self.logger = logging.getLogger("ScheduleStore")

    def _svc(self):
        if self._config_service is None:
            from backend.services.config_service import get_config_service

            self._config_service = get_config_service()
        return self._config_service

    def load(self) -> list[tuple[str, list[Any]]]:
        """返回 ``[(config_id, raw_entries), ...]``；单项损坏跳过并记 WARNING。"""
        svc = self._svc()
        try:
            infos = svc.list_configs()
        except Exception as e:
            raise ScheduleStoreError(f"读取配置列表失败：{e}") from e
        result: list[tuple[str, list[Any]]] = []
        for info in infos or []:
            if not isinstance(info, dict):
                continue
            config_id = str(info.get("id") or "").strip()
            if not config_id:
                continue
            cfg = svc.get_config(config_id)
            if cfg is None:
                continue
            raw = cfg.get_config("预约启动", [])
            if raw is None:
                raw = []
            if not isinstance(raw, list):
                self.logger.warning(
                    "配置 %s 的「预约启动」不是列表（%s），忽略",
                    config_id, type(raw).__name__)
                continue
            result.append((config_id, list(raw)))
        return result

    def save_config(self, config_id: str, entries: list[dict]) -> None:
        """覆盖保存某配置的预约列表；失败抛 ScheduleStoreError 并回滚内存旧值。"""
        svc = self._svc()
        cfg = svc.get_config(config_id)
        if cfg is None:
            raise ScheduleStoreError(f"配置不存在：{config_id}")
        if not isinstance(entries, list):
            raise ScheduleStoreError("预约列表必须是列表")
        old = cfg.setting_dics.get("预约启动", [])
        cfg.setting_dics["预约启动"] = [dict(item) for item in entries]
        try:
            ok = cfg.save_config_to_file()
        except Exception as e:
            cfg.setting_dics["预约启动"] = old
            raise ScheduleStoreError(f"保存配置失败：{e}") from e
        if not ok:
            cfg.setting_dics["预约启动"] = old
            raise ScheduleStoreError(f"保存配置失败：{config_id}")
        self.logger.debug("已保存配置 %s 的预约启动（%d 条）",
                          config_id, len(entries))


__all__ = ["ScheduleStoreError", "ConfigScheduleStore"]
