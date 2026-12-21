"""配置管理服务 - 封装 Config 类（模块级单例）"""
import copy
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.utils import get_real_path
from backend.core.config_model import Config
from backend.core.settings_store import MASK

#: 配置级敏感字段（HTTP 接口必须掩码）：后端内部一律用 ``config.get_config`` 取明文，
#: 掩码只发生在 ``get_config_full`` 出口，避免 UI/API 读到一个以明文形式常驻的密码。
CONFIG_SENSITIVE_KEYS = frozenset({"二级密码"})


def is_sensitive_config_key(key: str) -> bool:
    """该配置字段是否属于敏感信息（接口层必须掩码）。"""
    return str(key or "").strip() in CONFIG_SENSITIVE_KEYS


def mask_secret_settings(setting_dics: dict) -> dict:
    """把配置级敏感字段替换成掩码（非空才掩码，空值保持空以区分已配置/未配置）。"""
    masked = dict(setting_dics or {})
    for key in CONFIG_SENSITIVE_KEYS:
        if masked.get(key):
            masked[key] = MASK
    return masked


def _family_from_config_dict(data: dict) -> str:
    """按模拟器类型/截图模式推断旧配置家族（仅用于一次性迁移过滤）。"""
    explicit = data.get("模拟器类型", 0)
    try:
        value = int(explicit or 0)
    except (TypeError, ValueError):
        value = 0
    if value == 1:
        return "ld"
    if value == 2:
        return "mumu"
    if value == 3:
        return "other"
    try:
        mode = int(data.get("截图模式", 0) or 0)
    except (TypeError, ValueError):
        mode = 0
    if mode == 3:
        return "mumu"
    if mode == 4:
        return "ld"
    return "other"


def clear_legacy_mumu_serials(config_dir, *, skip_names=(), logger_=None) -> list[str]:
    """一次性清空旧 MuMu 配置的残留非空 ``串口``，返回被迁移的配置 id 列表。

    背景：旧版本 MuMu 串口只读自动、UI 不开放手动填写，但历史配置可能残留旧
    串口值。新版本 MuMu 支持“手动兜底优先”后，这些残留值会被当成用户手填值
    压过自动解析；因此升级时（一次性）统一清空为自动。之后用户在新版本里手动
    填写的 MuMu 串口不会再被迁移触碰（由调用方的一次性标记保证）。
    """
    import os

    out: list[str] = []
    skip = set(skip_names or ())
    directory = Path(config_dir)
    if not directory.exists():
        return out
    for path in sorted(directory.glob("*.json")):
        if path.stem in skip:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception as e:
            if logger_ is not None:
                logger_.debug("读取配置失败（跳过旧 MuMu 串口迁移）%s: %s", path.name, e)
            continue
        if not isinstance(data, dict):
            continue
        if _family_from_config_dict(data) != "mumu":
            continue
        serial = str(data.get("串口", "") or "").strip()
        if not serial:
            continue
        data["串口"] = ""
        try:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=4),
                           encoding="utf-8")
            os.replace(tmp, path)
        except Exception as e:
            if logger_ is not None:
                logger_.warning("清空旧 MuMu 残留串口失败（保留原文件）%s: %s",
                                path.name, e)
            continue
        out.append(path.stem)
    return out


class ConfigService:
    """管理多个配置实例"""

    # 旧版（V1/早期 V2）遗留的"默认配置"文件名：新版不再自动创建，
    # 启动时清理历史残留（config/ 目录随安装/热更新保留），避免前端出现无用的"默认配置"
    _LEGACY_DEFAULT_CONFIG_NAMES = (
        "default-tasks.json",
        "config_defaults.json",
        "Config_defaults.json",
    )

    def __init__(self, config_dir: str | None = None):
        self.logger = logging.getLogger("ConfigService")
        if config_dir:
            self.config_dir = Path(config_dir)
        else:
            self.config_dir = Path(get_real_path("config"))
        self.config_dir.mkdir(exist_ok=True)
        self._clean_legacy_default_configs()
        self._instances: Dict[str, Config] = {}
        self._default_config_path = Path(get_real_path("src/DefaultConfig.json"))
        # v18 日志优化：历史配置的「调试模式」一次性关闭（DEBUG 只落文件）
        self._migrate_debug_default_once()
        # MuMu 支持手动兜底后：旧配置残留非空串口一次性清空为自动，避免历史值
        # 被误当成用户新填的手动兜底值。
        self._migrate_mumu_serial_auto_once()

    def _clean_legacy_default_configs(self):
        """清理旧版遗留的默认配置残留文件（default-tasks.json 等），新版不再自动创建。"""
        for name in self._LEGACY_DEFAULT_CONFIG_NAMES:
            p = self.config_dir / name
            if p.exists() and p.is_file():
                try:
                    p.unlink()
                    self.logger.info(f"已清理旧版默认配置残留: {p}")
                except OSError as e:
                    self.logger.warning(f"清理旧版默认配置残留失败 {p}: {e}")

    def _config_path(self, name: str) -> Path:
        return self.config_dir / f"{name}.json"

    def _is_legacy_default_name(self, name: str) -> bool:
        """判断是否为旧版遗留的『默认配置』文件名（新版不再创建，仅用于过滤/清理残留）。

        name 可能来自 item.stem（如 default-tasks）或完整文件名（如 default-tasks.json），
        两者都需命中，否则 Config 初始化时会把残留文件重新写回。
        """
        return (name in self._LEGACY_DEFAULT_CONFIG_NAMES
                or f"{name}.json" in self._LEGACY_DEFAULT_CONFIG_NAMES)

    def list_configs(self) -> List[dict]:
        results = []
        for item in sorted(self.config_dir.iterdir()):
            if item.is_file() and item.suffix.lower() == ".json" and item.name != "DefaultConfig.json":
                # 旧版遗留的默认配置（用户名=默认配置）：不展示，并顺带清理，避免误当普通配置加载
                if self._is_legacy_default_name(item.stem):
                    try:
                        item.unlink()
                        self.logger.info(f"已清理旧版默认配置残留: {item}")
                    except OSError as e:
                        self.logger.warning(f"清理旧版默认配置残留失败 {item}: {e}")
                    continue
                try:
                    cfg = self._load_or_create(item.stem)
                    results.append({
                        "id": item.stem,
                        "username": cfg.get_config("用户名", item.stem),
                        "path": str(item),
                        "config_type": cfg.config_type,
                        "preset_queue_count": self._preset_queue_count(cfg),
                        "load_state": getattr(
                            getattr(cfg, "load_state", None), "value", "ok"),
                        "load_error": str(getattr(cfg, "load_error", "") or ""),
                    })
                except Exception as e:
                    self.logger.warning(f"加载配置 {item.name} 失败: {e}")
        return results

    def _load_or_create(self, config_id: str) -> Config:
        # 拒绝加载旧版遗留默认配置名，防止 Config 初始化时把残留文件重新写回
        if self._is_legacy_default_name(config_id):
            return None
        if config_id not in self._instances:
            cfg_path = self._config_path(config_id)
            # 配置文件不存在：返回 None（上层报 404），绝不创建。
            # 否则任何对不存在配置 id 的请求（如旧会话残留的轮询）都会
            # 通过 Config.__init__ 的 save_config_to_file() 生成一个
            # 用户名为「默认配置」的残留文件。
            if not cfg_path.exists():
                self.logger.warning(f"配置 {config_id} 不存在（{cfg_path}），拒绝加载")
                return None
            self._instances[config_id] = Config(
                parent_logger=self.logger,
                config_path=cfg_path,
            )
            self._register_system_monitor(self._instances[config_id])
        return self._instances[config_id]

    # v18 日志优化：一次性把历史配置的「调试模式」关掉（DEBUG 只落文件）
    _DEBUG_OFF_MARKER = ".v18_debug_default_off"
    # MuMu 手动兜底上线：旧 MuMu 配置残留串口一次性清空为自动
    _MUMU_SERIAL_AUTO_MARKER = ".v18_mumu_serial_auto"

    def _migrate_debug_default_once(self) -> None:
        """历史配置的 调试模式=1 → 0（**只做一次**，写标记文件）。

        背景：0.18.1 及以前默认 调试模式=1，DEBUG 全量推给面板并在渲染进程累积
        （实测要塞争夺战 30 分钟产生 2.1 万行日志、renderer 157→450MB）。
        v18 起默认关闭，DEBUG 只写 Xuan.log；需要看调试输出时可在配置页重新开启
        （会弹出风险确认）。

        实现：**直接读改 JSON 文件**（此时还没有 Config 实例，避免递归加载），
        全部配置处理完才写标记，保证"要么全迁、要么下次再来"。
        """
        try:
            from backend.utils import get_real_path
            marker = Path(get_real_path("log")) / self._DEBUG_OFF_MARKER
            if marker.exists():
                return
            migrated = []
            for path in sorted(self.config_dir.glob("*.json")):
                if self._is_legacy_default_name(path.stem):
                    continue
                try:
                    data = json.loads(path.read_text(encoding="utf-8-sig"))
                except Exception as e:
                    self.logger.debug("读取配置失败（跳过迁移）%s: %s", path.name, e)
                    continue
                try:
                    enabled = int(data.get("调试模式", 0) or 0)
                except (TypeError, ValueError):
                    enabled = 0
                if not enabled:
                    continue
                data["调试模式"] = 0
                path.write_text(json.dumps(data, ensure_ascii=False, indent=4),
                                encoding="utf-8")
                migrated.append(path.stem)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("v18 debug default off\n", encoding="utf-8")
            if migrated:
                self.logger.info(
                    "调试模式已按 v18 新默认关闭（%s）：调试日志只写 Xuan.log；"
                    "需要时可在配置页重新开启（会提示内存代价）", "、".join(migrated))
        except Exception as e:
            self.logger.warning("调试模式默认值迁移失败（不影响运行）: %s", e)

    # MuMu 手动兜底上线：旧 MuMu 配置残留非空串口一次性清空为自动
    def _migrate_mumu_serial_auto_once(self) -> None:
        """旧 MuMu 配置残留串口 → 空（自动），**只做一次**并写标记文件。

        MuMu 现支持“串口非空=手动兜底优先”；旧版本 MuMu 串口框只读，残留值
        并非用户在当前语义下手动配置。升级首个进程启动时清空，避免残留值被
        当成手动兜底值压过自动解析。之后用户手动填写的 MuMu 串口不会再被清。
        """
        try:
            from backend.utils import get_real_path

            marker = Path(get_real_path("log")) / self._MUMU_SERIAL_AUTO_MARKER
            if marker.exists():
                return
            migrated = clear_legacy_mumu_serials(
                self.config_dir, skip_names=self._LEGACY_DEFAULT_CONFIG_NAMES,
                logger_=self.logger)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("v18 mumu legacy serial cleared to auto\n",
                              encoding="utf-8")
            if migrated:
                self.logger.warning(
                    "已按新版本规则清空旧 MuMu 配置的残留串口为自动解析（%s）："
                    "MuMu 现支持手动兜底，如需手动串口请在配置页重新填写",
                    "、".join(migrated))
            else:
                self.logger.debug("旧 MuMu 配置无残留串口，已记录一次性迁移标记")
        except Exception as e:
            self.logger.warning("旧 MuMu 串口自动迁移失败（不影响运行）: %s", e)

    def _register_system_monitor(self, cfg: Config) -> None:
        """把配置注册为 System.log 的写入目标（v0.18）。

        放在 services 层而不是 `Config` 内部：core 不得反向依赖 services
        （verify_layering_rules 会拦），而 System.log 的采样器属于 services。
        """
        try:
            from backend.services.system_monitor import get_system_monitor
            get_system_monitor().register_writer(
                cfg.config_path.stem,
                cfg.setting_dics.get("用户名") or "unknown")
        except Exception as e:
            self.logger.warning(f"注册 System.log 监控失败（不影响任务）: {e}")

    def get_config(self, config_id: str) -> Optional[Config]:
        try:
            return self._load_or_create(config_id)
        except Exception as e:
            self.logger.error(f"获取配置 {config_id} 失败: {e}")
            return None

    def get_config_full(self, config_id: str, *,
                        reveal_secrets: bool = False) -> Optional[dict]:
        """配置详情（默认**掩码**敏感字段；``reveal_secrets=True`` 只给进程内/测试用）。

        API 层永不传 ``reveal_secrets=True``：前端要看明文时走
        ``GET /api/configs/{id}/setting/{key}?reveal=true`` 单键接口。
        """
        cfg = self.get_config(config_id)
        if not cfg:
            return None
        # 安装路径键只认 setting.ini [助手设置] 的实际生效值（可能为空），
        # 直接覆盖 setting_dics，避免前端读到 config JSON 中残留的旧路径
        setting_dics = copy.deepcopy(cfg.setting_dics)
        for key in ("MuMu安装路径", "雷电安装路径"):
            setting_dics[key] = cfg.get_config(key) or ""
        if not reveal_secrets:
            setting_dics = mask_secret_settings(setting_dics)
        return {
            "id": config_id,
            "config_type": cfg.config_type,
            "setting_dics": setting_dics,
            "tasks": cfg.tasks,
            "username": cfg.get_config("用户名", config_id),
            "preset_queue": self.get_preset_queue(config_id) or [],
        }

    def get_task_schema(self) -> dict:
        try:
            with open(self._default_config_path, "r", encoding="utf-8") as f:
                return json.load(f).get("任务", {})
        except Exception:
            return {}

    def set_config_value(self, config_id: str, key: str, value: Any) -> bool:
        cfg = self.get_config(config_id)
        if not cfg:
            return False
        # 任务预设队列只能走专用 /preset-queue 接口（且仅临时预设可写），
        # 防止通用设置接口把它当成普通配置项写入。
        if key == "任务预设队列":
            return False
        from backend.core.config_schema import validate_config_setting
        try:
            value = validate_config_setting(key, value)
        except ValueError:
            return False
        cfg.set_config(key, value)
        return True

    def set_keymap(self, config_id: str, keymap: Any) -> Optional[List[List[int]]]:
        """保存键位（专用写入口；通用 /setting 拒绝键位）。

        校验失败抛 ValueError；配置不存在或写盘失败返回 None。写盘失败回滚
        内存值，保证运行中的 Config 与磁盘内容一致（同 set_preset_queue 语义）。
        """
        cfg = self.get_config(config_id)
        if not cfg:
            return None
        from backend.core.config_schema import validate_keymap
        normalized = validate_keymap(keymap)
        had_key = "键位" in cfg.setting_dics
        old_value = cfg.setting_dics.get("键位")
        cfg.setting_dics["键位"] = normalized
        if not cfg.save_config_to_file():
            if had_key:
                cfg.setting_dics["键位"] = old_value
            else:
                cfg.setting_dics.pop("键位", None)
            return None
        cfg.logger.info("已更新配置 %s 的键位（%d 个坐标）: %s",
                        config_id, len(normalized), normalized)
        return normalized

    def set_task_base(self, config_id: str, task_name: str, key: str, value: Any) -> bool:
        cfg = self.get_config(config_id)
        if not cfg:
            return False
        cfg.set_task_base_config(task_name, key, value)
        return True

    def set_task_exe_param(self, config_id: str, task_name: str, key: str, value: Any) -> bool:
        cfg = self.get_config(config_id)
        if not cfg:
            return False
        return bool(cfg.set_task_exe_param(task_name, key, value))

    def create_config(self, username: str, config_type: str = "持久") -> Optional[str]:
        existing = []
        for item in self.config_dir.iterdir():
            if item.is_file() and item.suffix.lower() == ".json":
                name = item.stem
                if name.startswith("Config_"):
                    num_str = name.split("_")[1]
                else:
                    num_str = name
                if num_str.isdigit():
                    existing.append(int(num_str))
        x = 1
        while x in existing:
            x += 1
        config_id = f"Config_{x}"
        cfg_path = self._config_path(config_id)
        try:
            with open(self._default_config_path, "r", encoding="utf-8") as f:
                config_data = json.load(f)
        except Exception:
            config_data = {"配置文件版本": "V3", "用户名": username, "任务": {}}
        config_data["用户名"] = username
        config_data["配置类型"] = config_type
        if config_type == "临时":
            # 任务预设：执行顺序只用「任务预设队列」，新配置默认空队列；
            # 旧「任务执行顺序」已移除，是否启用也不再控制预设执行。
            config_data["任务预设队列"] = []
            config_data.pop("任务执行顺序", None)
            for task in config_data.get("任务", {}).values():
                task["是否启用"] = False
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(config_data, f, ensure_ascii=False, indent=2)
        self._instances[config_id] = Config(parent_logger=self.logger, config_path=cfg_path)
        self._register_system_monitor(self._instances[config_id])
        return config_id

    def duplicate_config(self, config_id: str) -> Optional[str]:
        """复制配置：用户名加 _副本 后缀，任务/参数照抄，预约启动不复制。

        预约条目带全局唯一的任务计划任务名；若照抄会凭空多出重复唤醒。
        副本的「预约启动」一律清空，由用户在副本里重新预约。
        """
        cfg_path = self._config_path(config_id)
        if not cfg_path.exists():
            return None
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            self.logger.error(f"读取源配置 {config_id} 失败: {e}")
            return None

        # 生成不重名的副本配置 id（Config_N_副本 / Config_N_副本2 / ...）
        existing = set()
        for item in self.config_dir.iterdir():
            if item.is_file() and item.suffix.lower() == ".json":
                existing.add(item.stem)
        new_id = f"{config_id}_副本"
        n = 2
        while new_id in existing:
            new_id = f"{config_id}_副本{n}"
            n += 1

        username = str(data.get("用户名") or config_id)
        data["用户名"] = f"{username}_副本"
        # 预约启动绑定配置与 Windows 任务计划任务名，复制配置不应复制预约
        data["预约启动"] = []
        # 历史错误条幅属于原配置的运行记录，副本从干净状态开始
        data["任务错误记录"] = []
        new_path = self._config_path(new_id)
        try:
            with open(new_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.logger.error(f"写入副本配置失败: {e}")
            return None
        self._instances[new_id] = Config(parent_logger=self.logger, config_path=new_path)
        self._register_system_monitor(self._instances[new_id])
        self._instances[new_id].logger.info(f"已复制配置 {config_id} → {new_id}")
        return new_id

    @staticmethod
    def _preset_queue_count(cfg: Config) -> int:
        if getattr(cfg, "config_type", "持久") != "临时":
            return 0
        queue = cfg.get_config("任务预设队列", []) or []
        return len(queue) if isinstance(queue, (list, tuple)) else 0

    def get_preset_queue(self, config_id: str) -> Optional[list[str]]:
        """读取任务预设队列（原始顺序与重复项，不做去重/排序）。"""
        cfg = self.get_config(config_id)
        if not cfg:
            return None
        queue = cfg.get_config("任务预设队列", []) or []
        if not isinstance(queue, (list, tuple)):
            return []
        return [str(item) for item in queue if isinstance(item, str)]

    @staticmethod
    def validate_preset_queue(cfg: Config, queue: Any) -> list[str]:
        """校验任务预设队列：任务名列表，顺序保留、允许重复、允许空。

        只接受配置中真实存在的任务名；``是否启用`` 与 ``是否临时`` 不参与校验，
        预设执行只看队列。非法时抛 ValueError（API 转为 400）。
        """
        if not isinstance(queue, (list, tuple)):
            raise ValueError("任务预设队列必须是任务名列表")
        known = set((getattr(cfg, "tasks", None) or {}).keys())
        result: list[str] = []
        for item in queue:
            if not isinstance(item, str) or not item:
                raise ValueError("任务预设队列只能包含非空任务名字符串")
            if item not in known:
                raise ValueError(f"任务预设队列包含不存在的任务：{item}")
            result.append(item)
        return result

    def set_preset_queue(self, config_id: str, queue: list[str]) -> bool:
        """保存任务预设队列（仅临时预设；单次写当前配置，不重载所有配置）。

        校验失败抛 ValueError；配置不存在/类型不符/写盘失败返回 False。
        写盘失败时回滚内存队列，保证与磁盘一致。
        """
        cfg = self.get_config(config_id)
        if not cfg:
            return False
        if cfg.config_type != "临时":
            raise ValueError("只有任务预设配置可以写入任务预设队列")
        normalized = self.validate_preset_queue(cfg, queue)
        had_key = "任务预设队列" in cfg.setting_dics
        old_value = cfg.setting_dics.get("任务预设队列", [])
        cfg.setting_dics["任务预设队列"] = normalized
        if not cfg.save_config_to_file():
            if had_key:
                cfg.setting_dics["任务预设队列"] = old_value
            else:
                cfg.setting_dics.pop("任务预设队列", None)
            return False
        cfg.logger.debug(f"已更新配置 {config_id} 的任务预设队列: {normalized}")
        return True

    def validate_config(self, config_id: str) -> list[str] | None:
        """只读校验用户配置结构；配置不存在返回 None。"""
        cfg = self.get_config(config_id)
        if cfg is None:
            return None
        from backend.core.config_validation import validate_config as _validate
        return _validate(cfg.setting_dics)

    def rename_config(self, config_id: str, new_username: str) -> bool:
        cfg = self.get_config(config_id)
        if not cfg:
            return False
        cfg.set_config("用户名", new_username)
        return True

    def delete_config(self, config_id: str) -> bool:
        cfg_path = self._config_path(config_id)
        if cfg_path.exists():
            cfg_path.unlink()
        self._instances.pop(config_id, None)
        return True


# ===== 模块级单例（惰性） =====
# 直接 import 本模块不应创建 config/ 目录、清理旧文件或迁移用户 JSON。
# 需要实例时调用 get_config_service()；旧名 shared_config_service 通过模块
# __getattr__ 兼容，API 模块的 `from ... import shared_config_service` 仍可用。
_config_service: ConfigService | None = None


def get_config_service() -> ConfigService:
    global _config_service
    if _config_service is None:
        _config_service = ConfigService()
    return _config_service


def __getattr__(name: str):
    if name == "shared_config_service":
        return get_config_service()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")