"""任务错误条幅持久化（Config_N.json -> 「任务错误记录」）。

只负责配置字段的读取 / 清洗 / 写回：

- 运行期 ``active`` 标记不落盘；从 Config 读出的历史条目统一视为
  ``active=False``（只展示，不阻塞新一轮调度）；
- ``TaskFailureStore`` 负责本轮失败关闭与写回，API 在调度器未运行/已停止时
  直接通过本模块读取 / 移除 Config 中的历史条幅；
- 本模块不依赖 ``Config`` 具体类，对测试桩/无配置场景安全降级。
"""
from __future__ import annotations

import copy
import logging
from datetime import datetime
from typing import Any

CONFIG_KEY = "任务错误记录"
SYSTEM_SCOPE = "system"
TASK_SCOPE = "task"
SYSTEM_KEY = "system"

_MAX_RECORDS = 100
_MAX_TEXT = {
    "task_name": 120,
    "kind": 64,
    "label": 120,
    "reason": 1000,
    "detail": 1000,
    "first_at": 32,
    "last_at": 32,
}

logger = logging.getLogger("TaskFailurePersistence")


def now_text() -> str:
    """持久化条幅时间：完整日期时间，便于跨天排序/排查。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _clip(value: Any, limit: int) -> str:
    return str(value if value is not None else "").strip()[:limit]


def alert_entry_key(alert: Any) -> str:
    """条幅关闭键：系统条目固定 ``system``，任务条目为任务名。"""
    if not isinstance(alert, dict):
        return ""
    if str(alert.get("scope") or "") == SYSTEM_SCOPE:
        return SYSTEM_KEY
    return str(alert.get("task_name") or alert.get("key") or "").strip()


def normalize_alert_records(raw: Any) -> list[dict]:
    """清洗/去重/截断持久化条幅；非法条目丢弃，永不抛异常。"""
    if not isinstance(raw, (list, tuple)):
        return []
    by_key: dict[str, dict] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        scope = str(item.get("scope") or "").strip().lower()
        if scope not in (TASK_SCOPE, SYSTEM_SCOPE):
            if str(item.get("key") or "") == SYSTEM_KEY:
                scope = SYSTEM_SCOPE
            elif item.get("task_name"):
                scope = TASK_SCOPE
            else:
                continue
        task_name = _clip(item.get("task_name"), _MAX_TEXT["task_name"])
        if scope == SYSTEM_SCOPE:
            task_name = ""
            key = SYSTEM_KEY
        else:
            if not task_name:
                continue
            key = task_name
        try:
            count = max(1, int(item.get("count") or 1))
        except (TypeError, ValueError):
            count = 1
        last_at = _clip(item.get("last_at"), _MAX_TEXT["last_at"])
        first_at = _clip(item.get("first_at"), _MAX_TEXT["first_at"]) or last_at
        record = {
            "scope": scope,
            "key": key,
            "task_name": task_name,
            "kind": _clip(item.get("kind"), _MAX_TEXT["kind"]),
            "label": _clip(item.get("label"), _MAX_TEXT["label"]) or "执行失败",
            "reason": _clip(item.get("reason"), _MAX_TEXT["reason"]),
            "detail": _clip(item.get("detail"), _MAX_TEXT["detail"]),
            "count": count,
            "first_at": first_at,
            "last_at": last_at,
        }
        prev = by_key.get(key)
        if prev is None or (record["last_at"], record["count"]) >= (
                prev["last_at"], prev["count"]):
            by_key[key] = record
    system = by_key.pop(SYSTEM_KEY, None)
    tasks = sorted(by_key.values(),
                   key=lambda r: (r.get("last_at", ""), r.get("task_name", "")),
                   reverse=True)
    ordered = ([system] if system is not None else []) + tasks
    return ordered[:_MAX_RECORDS]


def load_saved_alerts(config: Any) -> list[dict]:
    """读取配置里的历史错误条幅；所有条目带 ``active=False``。

    配置对象缺失/读取异常时返回空列表（不影响 API/调度）。
    """
    if config is None:
        return []
    getter = getattr(config, "get_config", None)
    if not callable(getter):
        return []
    try:
        raw = getter(CONFIG_KEY, [])
    except Exception as e:
        logger.warning("读取任务错误记录失败（忽略）: %s", e)
        return []
    alerts = normalize_alert_records(raw)
    for alert in alerts:
        alert["active"] = False
    return alerts


def save_saved_alerts(config: Any, alerts: Any) -> bool:
    """把条幅（去掉运行时 ``active``）写回 Config 并原子保存。

    与磁盘已有内容一致时不写盘；失败记 warning 并返回 False，
    由调用方保持内存条幅、不阻断任务执行。
    """
    if config is None:
        return True
    normalized = normalize_alert_records(alerts)
    getter = getattr(config, "get_config", None)
    if callable(getter):
        try:
            current = normalize_alert_records(getter(CONFIG_KEY, []))
            if current == normalized:
                return True
        except Exception:
            pass
    setting_dics = getattr(config, "setting_dics", None)
    had_key = isinstance(setting_dics, dict) and CONFIG_KEY in setting_dics
    old_value = (copy.deepcopy(setting_dics.get(CONFIG_KEY))
                 if had_key else None)

    def restore_memory() -> None:
        """写失败时恢复旧内存（不能留下只改了一半的 Config 字段）。"""
        current = getattr(config, "setting_dics", None)
        if not isinstance(current, dict):
            return
        if had_key:
            current[CONFIG_KEY] = copy.deepcopy(old_value)
        else:
            current.pop(CONFIG_KEY, None)

    try:
        mutator = getattr(config, "mutate", None)
        if callable(mutator):
            payload = copy.deepcopy(normalized)
            try:
                ok = bool(mutator(lambda data: data.__setitem__(CONFIG_KEY, payload)))
            except Exception:
                restore_memory()
                raise
            if not ok:
                restore_memory()
                logger.warning("写入配置[%s]失败（事务写盘返回 False）", CONFIG_KEY)
            return ok
        setting_dics = getattr(config, "setting_dics", None)
        saver = getattr(config, "save_config_to_file", None)
        if isinstance(setting_dics, dict) and callable(saver):
            setting_dics[CONFIG_KEY] = copy.deepcopy(normalized)
            try:
                ok = bool(saver())
            except Exception:
                restore_memory()
                raise
            if not ok:
                restore_memory()
                logger.warning("写入配置[%s]失败（save_config_to_file 返回 False）",
                               CONFIG_KEY)
            return ok
        setter = getattr(config, "set_config", None)
        if callable(setter):
            try:
                ok = setter(CONFIG_KEY, copy.deepcopy(normalized))
            except Exception:
                restore_memory()
                raise
            if ok is False:
                restore_memory()
                return False
            return True
    except Exception as e:
        restore_memory()
        logger.warning("写入配置[%s]异常: %s", CONFIG_KEY, e)
        return False
    return False


def remove_saved_alert(config: Any, key: str) -> bool:
    """从 Config 历史条幅中移除指定 key（离线「关闭」按钮/离线重新启用）。"""
    target = str(key or "").strip()
    if not target or config is None:
        return False
    alerts = load_saved_alerts(config)
    remaining = [a for a in alerts if alert_entry_key(a) != target]
    if len(remaining) == len(alerts):
        return False
    return bool(save_saved_alerts(config, remaining))


__all__ = [
    "CONFIG_KEY", "SYSTEM_SCOPE", "TASK_SCOPE", "SYSTEM_KEY",
    "now_text", "alert_entry_key", "normalize_alert_records",
    "load_saved_alerts", "save_saved_alerts", "remove_saved_alert",
]
