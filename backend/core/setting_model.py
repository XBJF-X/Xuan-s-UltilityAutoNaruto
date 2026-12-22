"""设置管理模型 - 从 utils/Base/Setting.py 迁移，剥离 StaticFunctions 依赖"""
import configparser
import enum
import io
import logging
import os
import shutil
import threading
from pathlib import Path
from typing import Any, Optional

from backend.utils import get_real_path

# 写盘串行化：读路径绝不写盘（改前每次构造 Setting 都会整文件重写 setting.ini，
# 而 SettingsService() 每次调用都新建实例 → 一次读 = 一次全量重写；多线程并发写
# 会截断/交错文件，直接丢掉用户的全部助手设置）。
_WRITE_LOCK = threading.RLock()


class SettingLoadState(enum.Enum):
    """setting.ini 加载状态（批次 6：与配置同等的显式状态/备份）。"""

    OK = "ok"
    RECOVERED = "recovered"
    INVALID = "invalid"


class Setting:
    def __init__(self, parent_logger, setting_path: Path, *, readonly: bool = False):
        if isinstance(parent_logger, str):
            self.logger = logging.getLogger(self.__class__.__name__)
        else:
            self.logger = parent_logger.getChild(self.__class__.__name__)
        self.setting_path = Path(setting_path)
        self.default_setting_path = Path(get_real_path("src/DefaultSetting.ini"))
        # readonly=True：只读场景（探测/单测）构造时不写盘
        self.readonly = bool(readonly)
        self.config = self._new_parser()
        self._user_keys: set[tuple[str, str]] = set()
        # 批次 6：显式加载状态 + 备份（损坏时不再静默写默认值）
        self.load_state: SettingLoadState = SettingLoadState.OK
        self.load_error: str = ""
        self.backup_path: Path = self.setting_path.with_name(
            self.setting_path.name + ".bak")
        self.load_and_merge_config()
        if self.load_state is SettingLoadState.INVALID and self._restore_from_backup():
            self.load_state = SettingLoadState.RECOVERED
            self.logger.warning("已从备份恢复设置：%s", self.backup_path)
        self._normalize_legacy_keys()
        # 仅在"合并结果与磁盘不一致"时写盘（等价于 config_model 的免写盘优化）：
        # 正常读取不再是写操作，避免与 api/settings.py 的写路径并发损坏文件。
        if (not self.readonly
                and self.load_state is not SettingLoadState.INVALID
                and self._needs_write()):
            self.save_to_file()
        self.logger.debug("初始化完成...")

    # 历史遗留 key 别名：旧版 configparser 会把 MuMu安装路径 小写化为 mumu安装路径
    _LEGACY_ALIASES = {"mumu安装路径": "MuMu安装路径"}

    def _normalize_legacy_keys(self, parser=None):
        """迁移历史遗留的小写 option key 为标准 key。

        必须在 ``_merge_configs`` **之前**对用户配置调用：否则小写旧键会因与默认
        键大小写不一致被过滤掉，合并后再修正已看不到它（V17→V18.7 MuMu 截图故障）。
        """
        target = self.config if parser is None else parser
        for section in target.sections():
            for old_key, new_key in self._LEGACY_ALIASES.items():
                has_old = target.has_option(section, old_key)
                has_new = target.has_option(section, new_key)
                if has_old and not has_new:
                    target.set(section, new_key, target.get(section, old_key))
                    target.remove_option(section, old_key)
                    self.logger.info(f"迁移历史遗留配置键 [{section}] {old_key} -> {new_key}")
                elif has_old and has_new:
                    # 已有新键时删除冗余的小写键
                    target.remove_option(section, old_key)

    @staticmethod
    def _new_parser() -> "configparser.ConfigParser":
        """创建保留 option 原始大小写的 ConfigParser（configparser 默认会把 option key 小写化，
        导致 MuMu安装路径 被存成 mumu安装路径）"""
        parser = configparser.ConfigParser()
        parser.optionxform = str  # type: ignore[assignment]
        return parser

    def get(self, section: str, key: str, default: Optional[Any] = None) -> Any:
        if self.config.has_section(section) and self.config.has_option(section, key):
            return self.config.get(section, key)
        self.logger.warning(f"配置项 [{section}] {key} 不存在，返回默认值 {default}")
        return default

    def getint(self, section: str, key: str, default: int = 0) -> int:
        try:
            return self.config.getint(section, key)
        except (configparser.NoSectionError, configparser.NoOptionError):
            self.logger.warning(f"整数配置项 [{section}] {key} 不存在，返回默认值 {default}")
            return default

    def getboolean(self, section: str, key: str, default: bool = False) -> bool:
        try:
            return self.config.getboolean(section, key)
        except (configparser.NoSectionError, configparser.NoOptionError):
            self.logger.warning(f"布尔配置项 [{section}] {key} 不存在，返回默认值 {default}")
            return default

    def set(self, section: str, key: str, value: Any) -> bool:
        """写入设置；未知键/非法值抛 ValueError；写盘失败回滚内存并返回 False。"""
        from backend.core.config_schema import validate_setting
        normalized, field = validate_setting(section, key, value)
        with _WRITE_LOCK:
            if self.load_state is SettingLoadState.INVALID:
                self.logger.error("设置处于 INVALID 状态，拒绝修改")
                return False
            snapshot = self._serialize()
            try:
                if not self.config.has_section(section):
                    self.config.add_section(section)
                    self.logger.debug(f"新增配置节: [{section}]")
                self.config.set(section, key, normalized)
                if not self.save_to_file():
                    restored = self._new_parser()
                    restored.read_string(snapshot)
                    self.config = restored
                    return False
                self.logger.debug(f"设置 [{section}] {field.key} 为 {normalized}")
                return True
            except Exception:
                restored = self._new_parser()
                restored.read_string(snapshot)
                self.config = restored
                raise

    def _load_default_config(self) -> configparser.ConfigParser:
        default_config = self._new_parser()
        try:
            if default_config.read(self.default_setting_path, encoding='utf-8'):
                self.logger.info(f"成功加载默认配置: {self.default_setting_path}")
            else:
                self.logger.error(f"默认配置文件不存在: {self.default_setting_path}")
        except Exception as e:
            self.logger.error(f"加载默认配置失败: {str(e)}")
        return default_config

    def _load_user_config(self) -> configparser.ConfigParser:
        user_config = self._new_parser()
        if not os.path.exists(self.setting_path):
            return user_config
        try:
            if user_config.read(self.setting_path, encoding='utf-8'):
                self.logger.info(f"成功加载用户配置: {self.setting_path}")
            else:
                self.logger.warning(f"用户配置文件为空: {self.setting_path}")
        except Exception as e:
            self.load_state = SettingLoadState.INVALID
            self.load_error = f"{type(e).__name__}: {e}"
            self.logger.error(f"加载用户配置失败: {str(e)}")
        return user_config

    def _restore_from_backup(self) -> bool:
        """尝试从 ``setting.ini.bak`` 恢复；有效返回 True。"""
        try:
            if not self.backup_path.is_file():
                return False
            parser = self._new_parser()
            if not parser.read(self.backup_path, encoding="utf-8"):
                return False
            self._normalize_legacy_keys(parser)
            default_config = self._load_default_config()
            self.config = self._merge_configs(parser, default_config)
            self._user_keys = {
                (section, key)
                for section in parser.sections()
                for key in parser.options(section)
            }
            return True
        except Exception as e:
            self.logger.warning("从备份恢复设置失败: %s", e)
            return False

    def _backup_current_file(self) -> None:
        """保存前把**当前有效**设置复制为 .bak；损坏文件不覆盖好备份。"""
        try:
            if not self.setting_path.is_file():
                return
            parser = self._new_parser()
            if not parser.read(self.setting_path, encoding="utf-8"):
                return
            shutil.copy2(self.setting_path, self.backup_path)
        except Exception as e:
            self.logger.debug("设置备份失败（继续原子写）: %s", e)

    def _merge_configs(self, user_config: configparser.ConfigParser, default_config: configparser.ConfigParser) -> configparser.ConfigParser:
        """合并：仅保留 DefaultSetting.ini 中定义的 section/key。

        用户 setting.ini 的值覆盖默认值；DefaultSetting 中不存在而用户文件里
        多余的段/键一律剔除（用于清理迁移后的旧配置残留，如已废弃的 [Update] 段）。
        """
        merged = self._new_parser()

        for section in default_config.sections():
            merged.add_section(section)
            for key, value in default_config.items(section):
                merged.set(section, key, value)

        # 用户覆盖仅对默认存在的键生效；默认中不存在的 section/key 不进入 merged
        for section in default_config.sections():
            if user_config.has_section(section):
                for key in default_config.options(section):
                    if user_config.has_option(section, key):
                        merged.set(section, key, user_config.get(section, key))

        return merged

    def load_and_merge_config(self):
        config_dir = os.path.dirname(self.setting_path)
        if not os.path.exists(config_dir):
            os.makedirs(config_dir)

        default_config = self._load_default_config()
        user_config = self._load_user_config()
        # 先归一化旧键再合并：_merge_configs 按大小写精确匹配默认键
        self._normalize_legacy_keys(user_config)
        self._user_keys = {
            (section, key)
            for section in user_config.sections()
            for key in user_config.options(section)
        }
        self.config = self._merge_configs(user_config, default_config)
        self.logger.info(f"设置加载并合并完成，共 {len(self.config.sections())} 个节")

    def _serialize(self) -> str:
        """把当前配置序列化为 ini 文本（用于免写盘比对与原子写）"""
        buf = io.StringIO()
        self.config.write(buf)
        return buf.getvalue()

    def _needs_write(self) -> bool:
        """磁盘内容与内存配置是否不一致（读不了文件时视为需要写）"""
        try:
            current = self.setting_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return True
        return current != self._serialize()

    def has_user_option(self, section: str, key: str) -> bool:
        """用户 setting.ini 里是否显式写了该键（用于新键缺失时的旧值迁移）。"""
        return (str(section), str(key)) in self._user_keys

    def save_to_file(self) -> bool:
        """原子写回 setting.ini（tmp + os.replace），返回是否成功。

        旧实现 `open(path, 'w')` 先截断再写，进程被杀/并发写会留下半截文件；
        这里改为写同目录临时文件后原子替换，并用模块级锁串行化。
        """
        tmp_path = self.setting_path.with_name(self.setting_path.name + ".tmp")
        with _WRITE_LOCK:
            if self.load_state is SettingLoadState.INVALID:
                self.logger.error("设置处于 INVALID 状态，拒绝写盘（避免覆盖损坏文件）")
                return False
            try:
                config_dir = os.path.dirname(str(self.setting_path))
                if config_dir and not os.path.exists(config_dir):
                    os.makedirs(config_dir)
                payload = self._serialize()
                self._backup_current_file()
                with open(tmp_path, "w", encoding="utf-8") as f:
                    f.write(payload)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, self.setting_path)
                self.logger.debug(f"设置已保存到 {self.setting_path}")
                return True
            except Exception as e:
                # 原子写失败时清理临时文件，避免残留 .tmp 干扰下次启动
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError as cleanup_error:
                    self.logger.warning(f"清理临时设置文件失败: {cleanup_error}")
                self.logger.error(f"保存设置失败: {str(e)}")
                return False

    def sections(self):
        return self.config.sections()

    def items(self, section: str):
        if self.config.has_section(section):
            return self.config.items(section)
        return []
