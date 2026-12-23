# -*- coding: utf-8 -*-
"""全局设置 schema（2026-12 重构批次 D）。

目标：设置键的“声明、默认值、类型、范围、候选、敏感标记、UI 文案”只写一次。
- `Setting.set()` 通过本模块做类型归一化/范围校验/未知键拒绝；
- API `/api/settings/schema` 直接返回 schema，UI 可据此生成控件；
- `DefaultSetting.ini` 与 schema 的键集合由回归断言保持一致。

本模块必须保持纯数据/纯函数，不 import services/UI，避免分层回退。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SECTION = "助手设置"

#: 字段类型
KIND_BOOL = "bool"
KIND_INT = "int"
KIND_CHOICE = "choice"
KIND_PATH = "path"
KIND_SECRET = "secret"
KIND_TEXT = "text"


@dataclass(frozen=True)
class SettingField:
    key: str
    label: str
    kind: str
    default: str
    choices: tuple[str, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    allow_empty: bool = False
    sensitive: bool = False
    hint: str = ""
    group: str = ""
    section: str = SECTION
    choice_labels: tuple[tuple[str, str], ...] = ()
    #: 内部 UI 状态（允许通过设置 API 读写并落盘到 setting.ini，但不在全局设置页显示）
    hidden: bool = False


#: 固定分组/顺序（UI 直接使用；后端校验不依赖分组）
SETTING_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("更新", ("自动更新", "更新源", "GithubPAT")),
    ("助手依赖", ("MuMu安装路径", "雷电安装路径", "连点间隔",
                  "每日截图上限", "任务通知")),
    ("OCR图像文字识别", ("OCR加速", "OCR加速设备", "OCR低内存模式", "OCR子进程")),
    ("程序行为", ("启动提示", "结束后执行")),
)

#: 唯一设置声明表（新增设置只改这里 + DefaultSetting.ini）
SETTING_FIELDS: tuple[SettingField, ...] = (
    SettingField("自动更新", "自动更新", KIND_BOOL, "False",
                 group="更新", hint="启动时自动检查签名 manifest，有更新时提示"),
    SettingField("更新源", "更新源", KIND_CHOICE, "auto",
                 choices=("auto", "github"), group="更新",
                 hint="auto=GitHub Pages 签名 manifest（V18 仅 stable 渠道）"),
    SettingField("GithubPAT", "GithubPAT", KIND_SECRET, "",
                 allow_empty=True, sensitive=True, group="更新",
                 hint="旧 GitHub API 兼容项；V18 签名 manifest 不需要，留空即可（敏感信息）"),
    SettingField("MuMu安装路径", "MuMu 安装路径", KIND_PATH, "",
                 allow_empty=True, group="助手依赖",
                 hint="填 MuMu 根目录（里面能找到 MuMuManager.exe）"),
    SettingField("雷电安装路径", "雷电 安装路径", KIND_PATH, "",
                 allow_empty=True, group="助手依赖",
                 hint="填雷电根目录（里面能找到 ldconsole.exe）"),
    SettingField("连点间隔", "连点间隔(ms)", KIND_INT, "230",
                 minimum=20, maximum=2000, group="助手依赖",
                 hint="连点器相邻两次点击的间隔（毫秒，20~2000）"),
    SettingField("每日截图上限", "每日截图上限", KIND_INT, "100",
                 minimum=100, maximum=100000, group="助手依赖",
                 hint="每个配置每天最多保留多少张自动截图，最小 100"),
    SettingField("任务通知", "任务通知", KIND_BOOL, "True", group="助手依赖",
                 hint="预设跑完/账号配置告一段落时弹系统通知"),
    SettingField("OCR加速", "OCR 加速", KIND_BOOL, "True", group="OCR图像文字识别",
                 hint="使用 DirectML GPU 推理；不可用时自动回退 CPU"),
    SettingField("OCR加速设备", "OCR 加速设备", KIND_CHOICE, "auto",
                 choices=("auto", "cpu", "0", "1", "2", "3", "4", "5", "6", "7"),
                 group="OCR图像文字识别",
                 hint="auto=自动优先独显；cpu=纯 CPU；数字=指定适配器"),
    SettingField("OCR低内存模式", "OCR 低内存模式", KIND_BOOL, "False",
                 group="OCR图像文字识别", hint="开启后 OCR 常驻内存更小，速度略慢"),
    SettingField("OCR子进程", "OCR 子进程", KIND_CHOICE, "auto",
                 choices=("auto", "on", "off"), group="OCR图像文字识别",
                 hint="auto=使用隔离子进程（推荐）；on=强制使用隔离子进程；off=进程内引擎"),
    SettingField("启动提示", "启动提示", KIND_BOOL, "True", group="程序行为",
                 hint="程序启动时弹出使用引导弹窗"),
    SettingField("结束后执行", "结束后执行", KIND_CHOICE, "none",
                 choices=("none", "close_program", "shutdown"),
                 group="程序行为",
                 hint="所有已启动配置运行结束后执行：关闭程序/关机；关机前会关闭所有模拟器",
                 choice_labels=(("无", "none"), ("关闭程序", "close_program"),
                                ("关机", "shutdown"))),
    # ---- 内部 UI 状态（2026-12-21 用户决策：放 DefaultSetting.ini 持久化，
    #      但**不在全局设置页面显示**；故不进 SETTING_GROUPS / 生成 UI schema）----
    SettingField("卡片大小", "卡片大小", KIND_CHOICE, "large",
                 choices=("large", "medium", "small"), group="界面状态",
                 hidden=True,
                 hint="首页卡片档位：large/medium/small（内部 UI 状态，仅持久化）"),
    SettingField("日志折叠", "日志折叠", KIND_BOOL, "False", group="界面状态",
                 hidden=True,
                 hint="主程序日志面板是否折叠（内部 UI 状态，仅持久化）"),
    SettingField("日志高度", "日志高度", KIND_INT, "270",
                 minimum=100, maximum=2000, group="界面状态", hidden=True,
                 hint="主程序日志面板展开高度（内部 UI 状态，仅持久化）"),
)

SETTING_SCHEMA: dict[str, SettingField] = {f.key: f for f in SETTING_FIELDS}

_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}


def get_field(key: str) -> SettingField:
    try:
        return SETTING_SCHEMA[str(key)]
    except KeyError:
        raise ValueError(f"未知设置项：{SECTION}.{key}") from None


def normalize_value(field: SettingField, value: Any) -> str:
    """按 schema 归一化；非法值抛 ValueError（带可展示原因）。"""
    text = "" if value is None else str(value).strip()
    if field.kind == KIND_BOOL:
        low = text.lower()
        if low in _TRUE:
            return "True"
        if low in _FALSE:
            return "False"
        raise ValueError(f"{field.key} 必须是布尔值（True/False）")
    if field.kind == KIND_INT:
        try:
            number = int(float(text))
        except (TypeError, ValueError):
            raise ValueError(f"{field.key} 必须是整数") from None
        if field.minimum is not None:
            number = max(int(field.minimum), number)
        if field.maximum is not None:
            number = min(int(field.maximum), number)
        return str(number)
    if field.kind == KIND_CHOICE:
        if text not in field.choices:
            raise ValueError(
                f"{field.key} 取值非法：{text!r}，可选：{', '.join(field.choices)}")
        return text
    if not text and not field.allow_empty:
        raise ValueError(f"{field.key} 不能为空")
    return text


def validate_setting(section: str, key: str, value: Any) -> tuple[str, SettingField]:
    """校验并归一化设置；未知 section/key 或非法值抛 ValueError。"""
    if str(section or "") != SECTION:
        raise ValueError(f"未知设置节：{section}")
    field = get_field(key)
    return normalize_value(field, value), field


def schema_payload() -> dict:
    """API/UI 可直接消费的 schema 表示。"""
    groups = []
    for title, keys in SETTING_GROUPS:
        groups.append({
            "title": title,
            "fields": [
                {
                    "section": field.section,
                    "key": field.key,
                    "label": field.label,
                    "kind": field.kind,
                    "default": field.default,
                    "choices": list(field.choices),
                    "minimum": field.minimum,
                    "maximum": field.maximum,
                    "allow_empty": field.allow_empty,
                    "sensitive": field.sensitive,
                    "hint": field.hint,
                    "choice_labels": [list(pair) for pair in field.choice_labels],
                }
                for key in keys
                for field in (SETTING_SCHEMA[key],)
            ],
        })
    return {"section": SECTION, "groups": groups}


# ================================================================
# 配置级 schema（DefaultConfig.json 顶层键）
# ================================================================
KIND_LIST = "list"
KIND_DICT = "dict"
KIND_SECRET = "secret"


@dataclass(frozen=True)
class ConfigField:
    key: str
    kind: str
    default: Any = ""
    choices: tuple[Any, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    allow_empty: bool = False
    sensitive: bool = False
    writable: bool = True
    label: str = ""


CONFIG_FIELDS: tuple[ConfigField, ...] = (
    ConfigField("配置文件版本", KIND_TEXT, "V3", writable=False),
    ConfigField("用户名", KIND_TEXT, "默认配置"),
    ConfigField("配置类型", KIND_CHOICE, "持久", choices=("持久", "临时")),
    ConfigField("调试模式", KIND_INT, 0, minimum=0, maximum=1),
    ConfigField("控制模式", KIND_INT, 0, minimum=0, maximum=1),
    ConfigField("串口", KIND_TEXT, "", allow_empty=True),
    ConfigField("截图模式", KIND_INT, 4, choices=(0, 2, 3, 4),
                minimum=0, maximum=4),
    ConfigField("模拟器类型", KIND_INT, 1, minimum=0, maximum=3),
    ConfigField("模拟器分辨率", KIND_INT, 2, minimum=0, maximum=10),
    ConfigField("窗口类名", KIND_LIST, (), writable=False),
    ConfigField("窗口标题", KIND_LIST, (), writable=False),
    ConfigField("MuMu实例索引", KIND_INT, 0, minimum=0, maximum=999),
    ConfigField("MuMu操作应用包名", KIND_TEXT, "com.tencent.KiHan"),
    ConfigField("雷电实例索引", KIND_INT, 0, minimum=0, maximum=9999),
    ConfigField("保存截图", KIND_INT, 0, minimum=0, maximum=1),
    ConfigField("结束后执行", KIND_CHOICE, "none",
                choices=("none", "close_scheduler", "close_emulator")),
    # 任务预设队列：每份临时预设配置独立的执行顺序（任务名列表，允许重复）。
    # 只能通过专用 /preset-queue 接口写入，通用设置接口拒绝。
    ConfigField("任务预设队列", KIND_LIST, (), writable=False, label="任务预设队列"),
    ConfigField("二级密码", KIND_SECRET, "", allow_empty=True, sensitive=True),
    # 键位：10 个 1600×900 参考系坐标，只能通过专用 /keymap 接口校验写入，
    # 通用 /setting 接口拒绝（专用校验见 validate_keymap）。
    ConfigField("键位", KIND_LIST, (), writable=False),
    # 预约启动：每配置独立的预约列表，只能走预约服务/专用 API 写入。
    # 条目 schema 见 backend/services/start_schedule.py 与
    # docs/schedule-start-windows-task-scheduler.md；不存任务计划状态。
    ConfigField("预约启动", KIND_LIST, (), writable=False, label="预约启动"),
    # 任务错误记录：持久化展示用的历史错误条幅（任务级/框架级），由
    # failure_persistence/TaskFailureStore 专用写入，通用设置接口拒绝。
    ConfigField("任务错误记录", KIND_LIST, (), writable=False,
                label="任务错误记录"),
    ConfigField("任务", KIND_DICT, {}, writable=False),
)

CONFIG_SCHEMA: dict[str, ConfigField] = {f.key: f for f in CONFIG_FIELDS}

#: 「预约启动」列表条目 schema（2026-12-15）。
#: 持久化在 Config_N.json 的「预约启动」字段；由预约服务校验/读写，
#: 任务计划名称与实时状态不落盘（任务名由 id 派生、状态实时查询）。
SCHEDULE_ENTRY_SCHEMA: dict[str, dict[str, Any]] = {
    "id": {
        "type": "string", "required": True,
        "note": "全局唯一 12 位 hex；任务计划名 = Xuan-ScheduleStart-<id>",
    },
    "mode": {
        "type": "choice", "choices": ("once", "daily"), "required": True,
        "note": "once=触发一次后删除；daily=每天触发并顺延到次日",
    },
    "at": {
        "type": "datetime", "format": "YYYY-MM-DD HH:MM", "required": True,
        "note": "本地时间：once=触发时刻；daily=下一次触发时刻",
    },
    "start_scheduler": {"type": "bool", "default": False,
                        "note": "启动火影后是否同时启动调度器"},
    "created_at": {"type": "datetime", "format": "YYYY-MM-DD HH:MM:SS",
                   "note": "登记时间（展示/排查）"},
}
SCHEDULE_ENTRY_FIELDS: tuple[str, ...] = tuple(SCHEDULE_ENTRY_SCHEMA)


def get_config_field(key: str) -> ConfigField:
    try:
        return CONFIG_SCHEMA[str(key)]
    except KeyError:
        raise ValueError(f"未知配置项：{key}") from None


def normalize_config_value(key: str, value: Any) -> Any:
    """校验并归一化配置级值；未知/非法值抛 ValueError。"""
    field = get_config_field(key)
    if not field.writable:
        raise ValueError(f"配置项 {key} 不能通过通用设置接口写入")
    if field.kind == KIND_INT:
        try:
            number = int(float(value))
        except (TypeError, ValueError):
            raise ValueError(f"{key} 必须是整数") from None
        if field.choices and number not in field.choices:
            allowed = "/".join(str(item) for item in field.choices)
            raise ValueError(f"{key} 取值非法：{number}（可选：{allowed}）")
        if field.minimum is not None:
            number = max(int(field.minimum), number)
        if field.maximum is not None:
            number = min(int(field.maximum), number)
        return number
    if field.kind == KIND_CHOICE:
        if value not in field.choices:
            raise ValueError(f"{key} 取值非法：{value!r}")
        return value
    if field.kind == KIND_LIST:
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"{key} 必须是列表")
        return list(value)
    if field.kind == KIND_DICT:
        if not isinstance(value, dict):
            raise ValueError(f"{key} 必须是对象")
        return dict(value)
    text = "" if value is None else str(value)
    if field.kind == KIND_SECRET and field.key == "二级密码":
        if text and (not text.isdigit() or len(text) != 6):
            raise ValueError("二级密码必须是六位数字（留空表示没有）")
    if not text and not field.allow_empty:
        raise ValueError(f"{key} 不能为空")
    return text


#: 键位坐标数量（KEY_INDEX 的 1~10 号键位）与参考系（与前端键位画布一致）
KEYMAP_POINT_COUNT = 10
KEYMAP_REF_WIDTH = 1600
KEYMAP_REF_HEIGHT = 900


def validate_keymap(value: Any) -> list[list[int]]:
    """校验专用键位写入：10 个 [x, y] 整数坐标，范围 0~1600 × 0~900。

    旧配置读取不受限制；只有经由 ``/api/configs/{id}/keymap`` 保存时必须满足
    该结构，保证任务按 KEY_INDEX 取 10 个坐标时不会越界/点到画布外。
    """
    if not isinstance(value, (list, tuple)):
        raise ValueError("键位必须是坐标列表")
    if len(value) != KEYMAP_POINT_COUNT:
        raise ValueError(
            f"键位必须包含 {KEYMAP_POINT_COUNT} 个坐标（1~{KEYMAP_POINT_COUNT} 号键位）")
    points: list[list[int]] = []
    for index, point in enumerate(value, 1):
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError(f"键位 {index} 必须是 [x, y] 整数坐标")
        x, y = point[0], point[1]
        if (isinstance(x, bool) or isinstance(y, bool)
                or not isinstance(x, int) or not isinstance(y, int)):
            raise ValueError(f"键位 {index} 必须是 [x, y] 整数坐标")
        if not (0 <= x <= KEYMAP_REF_WIDTH and 0 <= y <= KEYMAP_REF_HEIGHT):
            raise ValueError(
                f"键位 {index} 坐标超出 {KEYMAP_REF_WIDTH}×{KEYMAP_REF_HEIGHT} 参考系")
        points.append([int(x), int(y)])
    return points


def validate_config_setting(key: str, value: Any) -> Any:
    """API 通用配置写入口的校验（任务预设队列/键位走专用接口）。"""
    if key == "任务预设队列":
        raise ValueError("任务预设队列只能通过专用预设队列接口写入")
    if key == "键位":
        raise ValueError("键位只能通过专用 /keymap 接口写入")
    return normalize_config_value(key, value)


__all__ = [
    "SECTION", "KIND_BOOL", "KIND_INT", "KIND_CHOICE", "KIND_PATH",
    "KIND_SECRET", "KIND_TEXT", "KIND_LIST", "KIND_DICT",
    "SettingField", "SETTING_FIELDS", "SETTING_SCHEMA", "SETTING_GROUPS",
    "get_field", "normalize_value", "validate_setting", "schema_payload",
    "ConfigField", "CONFIG_FIELDS", "CONFIG_SCHEMA", "get_config_field",
    "normalize_config_value", "validate_config_setting",
    "KEYMAP_POINT_COUNT", "KEYMAP_REF_WIDTH", "KEYMAP_REF_HEIGHT",
    "validate_keymap",
    "SCHEDULE_ENTRY_SCHEMA", "SCHEDULE_ENTRY_FIELDS",
]
