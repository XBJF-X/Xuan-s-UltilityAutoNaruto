"""配置管理模型 - 从 utils/Base/Config.py 迁移，剥离 PySide6 依赖"""
import copy
import enum
import json
import logging
import os
import shutil
import threading
from pathlib import Path
from typing import Dict, Any

from backend.utils import get_real_path

# 写盘串行化：任务线程 / 扫描线程 / 事件循环三处都会写同一个 Config_N.json
_CONFIG_WRITE_LOCK = threading.Lock()


class ConfigLoadState(enum.Enum):
    """配置文件加载状态（批次 6：不再静默默认值/静默跳过）。"""

    OK = "ok"
    MIGRATED = "migrated"
    RECOVERED = "recovered"     # 主文件损坏，已从 .bak 恢复
    INVALID = "invalid"         # 主文件与备份都不可用，禁止启动


class Config:
    def __init__(self, parent_logger, config_path):
        # logger 名必须包含 Config_N（如 ConfigService.Config_1），
        # 供 WebSocketLogHandler 按 config_id 归类到前端对应配置
        config_id = config_path.stem
        if isinstance(parent_logger, str):
            self.logger = logging.getLogger(f"{self.__class__.__name__}.{config_id}")
        else:
            self.logger = parent_logger.getChild(config_id)
        self.config_path: Path = config_path
        self.default_config_path = get_real_path("src/DefaultConfig.json")
        self.setting_dics: Dict[str, Any] = {}
        self.tasks: Dict[str, Any] = {}
        #: 配置是否成功读入（False 时**绝不写盘**，避免用默认配置覆盖用户文件）
        self._load_ok = True
        #: 批次 6：显式加载状态/错误/备份路径
        self.load_state: ConfigLoadState = ConfigLoadState.OK
        self.load_error: str = ""
        self.backup_path: Path = self.config_path.with_name(
            self.config_path.name + ".bak")
        self.load_and_merge_config()
        if self._load_ok:
            self.save_config_to_file()
        else:
            self.logger.warning(
                "配置读取失败：本次不写盘，避免默认配置覆盖用户文件（%s）", self.config_path)
        self._attach_config_log_handler()
        self.logger.debug("初始化完成...")

    def _attach_config_log_handler(self):
        """为 Config 挂载 config 专属文件 handler + WebSocket handler，并切断向 root 的传播。

        配置对象的日志（加载/保存/设置参数等）应归入该配置专属日志
        （log/<用户名>/<日期>/Xuan.log），而非写入 Main.log。
        logger 名含 Config_N（parent_logger.getChild(config_id)），
        供 WebSocketLogHandler 按 config_id 归类。
        """
        from backend.log_setup import get_config_log_handlers, bind_config_id
        from backend.runtime.log_sinks import get_handlers

        # 显式绑定 config_id（副本配置 id 形如 Config_1_副本，靠 logger 名正则会被错判成
        # 源配置；绑定后 WebSocket 推送直接读 record.config_id，正则仅作兜底）
        bind_config_id(self.logger, self.config_path.stem)
        username = self.setting_dics.get("用户名") or "unknown"
        # v0.18：Xuan.log 与 System.log 成对创建（"有 Xuan.log 就有 System.log"）。
        # 写入注册由 services 层完成（core 不得反向依赖 services，见 verify_layering_rules）
        file_handler, _system_handler = get_config_log_handlers(username)
        if file_handler not in self.logger.handlers:
            self.logger.addHandler(file_handler)
        # 旁路 handler（前端实时日志推送）由组合根 main.py 注册到 runtime.log_sinks；
        # 领域层不再反向 import api.ws（阶段 3.4 分层修正）
        for sink in get_handlers():
            if sink not in self.logger.handlers:
                self.logger.addHandler(sink)
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False

    @property
    def config_type(self) -> str:
        """配置类型：持久（账号配置，跟踪进度）/ 临时（任务预设，只执行一遍不保存进度）"""
        return self.setting_dics.get("配置类型", "持久")

    # 安装路径相关键已迁移至 setting.ini [助手设置] 段
    _PATH_KEYS = ("MuMu安装路径", "雷电安装路径")
    # 全局布尔键：已迁移至 setting.ini [助手设置]，全局生效（不按配置隔离）
    _GLOBAL_BOOL_KEYS = ("错误自动截图",)

    def get_config(self, key: str, empty=None) -> Any:
        if empty is None:
            empty = {}
        if key in self._GLOBAL_BOOL_KEYS:
            # 全局键统一从 setting.ini [助手设置] 读取，不读 config JSON
            try:
                from backend.core.settings_store import SettingsService
                return SettingsService().getboolean("助手设置", key, default=bool(empty))
            except Exception as e:
                self.logger.warning(f"读取 setting.ini 中 {key} 失败: {e}")
                return empty
        if key in self._PATH_KEYS:
            # 安装路径只从 setting.ini [助手设置] 读取，不读 config JSON
            # （参数迁移后旧 JSON 参数不再支持，避免残留旧路径覆盖设置中的新路径）
            try:
                from backend.core.settings_store import SettingsService
                value = SettingsService().get("助手设置", key)
                return value if value else empty
            except Exception as e:
                self.logger.warning(f"读取 setting.ini 中 {key} 失败: {e}")
                return empty
        return self.setting_dics.get(key, empty)

    def set_config(self, key: str, value: Any):
        if key in self._GLOBAL_BOOL_KEYS:
            # 全局布尔键：只写 setting.ini，不落 config JSON
            try:
                from backend.core.settings_store import SettingsService
                SettingsService().set("助手设置", key, bool(value))
            except Exception as e:
                self.logger.warning(f"写入 setting.ini 中 {key} 失败: {e}")
            self.logger.debug(f"设置全局 {key} 为 {bool(value)}")
            return
        if key in self._PATH_KEYS:
            # 安装路径只写 setting.ini [助手设置]，不落 config JSON
            try:
                from backend.core.settings_store import SettingsService
                SettingsService().set("助手设置", key, value)
            except Exception as e:
                self.logger.warning(f"写入 setting.ini 中 {key} 失败: {e}")
            self.logger.debug(f"设置全局 {key} 为 {value}")
            return
        self.setting_dics[key] = value
        self.logger.debug(f"设置 {key} 为 {value}")
        self.save_config_to_file()

    def get_task_config(self, task_name: str):
        """获取任务所有的属性"""
        return self.tasks.get(task_name, {})

    def get_task_base_config(self, task_name: str, key: str, empty=None):
        """获取任务共有的属性"""
        return self.tasks.get(task_name, {}).get(key, empty)

    def get_task_exe_param(self, task_name: str, key: str, empty=None):
        """获取任务的执行参数"""
        return self.tasks.get(task_name, {}).get("执行参数", {}).get(key, {}).get("当前值", empty)

    def get_task_exe_prog(self, task_name: str, key: str, empty=None):
        """获取任务的执行进度"""
        return self.tasks.get(task_name, {}).get("执行进度", {}).get(key, empty)

    def set_task_base_config(self, task_name: str, key: str, value: Any):
        if task_name not in self.tasks:
            self.logger.warning(f"不存在[{task_name}]的配置信息")
            return
        task = self.tasks[task_name]
        if key not in task:
            self.logger.warning(f"[{task_name}]不存在配置 {key}")
            return
        task[key] = value
        self.logger.debug(f"设置[{task_name}] {key} 为 {value}")
        self.save_config_to_file()

    def set_task_exe_param(self, task_name: str, key: str, value: Any) -> bool:
        """写入任务执行参数，返回是否成功（旧实现失败时静默 return → API 假成功）。

        2026-12-08 用户反馈"任务参数改完返回又变回 0"：可能是该参数是后来新增到
        DefaultConfig、而用户配置 JSON 里还没有这一项。旧实现 key 不存在就静默
        丢弃，API 却返回 ok=True，界面回读后自然又变回默认 0。这里缺失时从
        DefaultConfig 补一份完整 schema 再写入，并返回真实结果。
        """
        if task_name not in self.tasks:
            self.logger.warning(f"不存在[{task_name}]的执行参数信息")
            return False
        task = self.tasks[task_name]
        params = task.setdefault("执行参数", {})
        if key not in params:
            default_spec = (self._load_default_config()
                            .get("任务", {}).get(task_name, {})
                            .get("执行参数", {}).get(key))
            if not isinstance(default_spec, dict):
                self.logger.warning(f"[{task_name}]不存在执行参数 {key}")
                return False
            params[key] = copy.deepcopy(default_spec)
            self.logger.info(f"[{task_name}] 补齐配置中缺失的执行参数 {key}")
        params[key]["当前值"] = value
        self.logger.debug(f"设置[{task_name}] {key} 为 {value}")
        self.save_config_to_file()
        return True

    def set_task_exe_prog(self, task_name: str, key: str, value: Any):
        if task_name not in self.tasks:
            self.logger.warning(f"不存在[{task_name}]的执行进度信息")
            return
        task = self.tasks[task_name]
        if key not in task["执行进度"]:
            self.logger.warning(f"[{task_name}]不存在执行进度 {key}")
            return
        task["执行进度"][key] = value
        self.logger.debug(f"设置[{task_name}] {key} 为 {value}")
        self.save_config_to_file()

    def _load_default_config(self) -> Dict[str, Any]:
        """加载默认配置"""
        try:
            with open(self.default_config_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            self.logger.error(f"加载默认配置失败: {str(e)}")
            return {
                "配置文件版本": "V3",
                "调试模式": 0,
                "控制模式": 0,
                "任务": {}
            }

    def _merge_v3_configs(self, user_config: Dict[str, Any], default_config: Dict[str, Any]) -> Dict[str, Any]:
        """递归合并V3配置：用户配置覆盖默认配置，缺失项用默认配置补充"""
        merged = copy.deepcopy(default_config)

        for key, value in user_config.items():
            if key != "任务":
                if isinstance(value, dict) and key in merged and isinstance(merged[key], dict):
                    merged[key] = self._merge_v3_configs(value, merged[key])
                else:
                    merged[key] = value

        if "任务" in user_config and "任务" in merged:
            user_tasks = user_config["任务"]
            default_tasks = merged["任务"]

            for task_name, user_task in user_tasks.items():
                if task_name in default_tasks:
                    default_task = default_tasks[task_name]
                    merged_task = copy.deepcopy(default_task)

                    if "是否启用" in user_task:
                        merged_task["是否启用"] = user_task["是否启用"]
                    if "下次执行时间" in user_task:
                        merged_task["下次执行时间"] = user_task["下次执行时间"]

                    if "执行参数" in user_task and "执行参数" in default_task:
                        for param_key, param_value in user_task["执行参数"].items():
                            if param_key in default_task["执行参数"]:
                                if "当前值" in param_value:
                                    merged_task["执行参数"][param_key]["当前值"] = param_value["当前值"]

                    if "执行进度" in user_task and "执行进度" in default_task:
                        for progress_key, progress_value in user_task["执行进度"].items():
                            if progress_key in default_task["执行进度"]:
                                merged_task["执行进度"][progress_key] = progress_value

                    default_tasks[task_name] = merged_task

        return merged

    def load_and_merge_config(self):
        """加载用户配置并与默认配置合并"""
        config_dir = os.path.dirname(self.config_path)
        if not os.path.exists(config_dir):
            os.makedirs(config_dir)

        default_config = self._load_default_config()

        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, 'r', encoding='utf-8') as f:
                    user_config = json.load(f)
                self.logger.debug(f"成功加载用户配置文件: {self.config_path}")

                if user_config.get("配置文件版本", None) == "V3":
                    self.setting_dics = self._merge_v3_configs(user_config, default_config)
                else:
                    self.logger.error("旧版本配置文件已不兼容，请删除旧版本配置文件并创建新配置文件")
                    return
            except Exception as e:
                import traceback

                self._load_ok = False
                self.load_error = f"{type(e).__name__}: {e}"
                self.logger.error(f"加载用户配置失败: {str(e)}")
                self.logger.error(traceback.format_exc())
                # 先尝试最近一次成功写盘前的 .bak；有效则恢复，不静默丢配置。
                if self._restore_from_backup(default_config):
                    self._load_ok = True
                    self.load_state = ConfigLoadState.RECOVERED
                    self.logger.warning(
                        "已从备份恢复配置：%s（主文件损坏，恢复内容将写回）",
                        self.backup_path)
                else:
                    # 无有效备份：用默认配置但标记 INVALID，禁止启动且不写盘。
                    self.load_state = ConfigLoadState.INVALID
                    self.logger.error(
                        "配置损坏且无有效备份，已标记 INVALID；不会用默认配置覆盖用户文件")
                    self.setting_dics = copy.deepcopy(default_config)
        else:
            self.setting_dics = default_config

        self.tasks = self.setting_dics.get("任务", {})
        # 安装路径键已迁移至 setting.ini [助手设置]，从内存/JSON 移除，
        # 避免旧 JSON 残留参数回写或经 setting_dics 被其他消费方读到
        for key in self._PATH_KEYS:
            self.setting_dics.pop(key, None)
        self.logger.debug("配置合并完成")

    def _restore_from_backup(self, default_config: dict) -> bool:
        """尝试从 ``Config_N.json.bak`` 恢复；有效返回 True。"""
        try:
            if not self.backup_path.is_file():
                return False
            with open(self.backup_path, "r", encoding="utf-8") as f:
                user_config = json.load(f)
            if not isinstance(user_config, dict):
                return False
            if user_config.get("配置文件版本") != "V3":
                return False
            self.setting_dics = self._merge_v3_configs(user_config, default_config)
            return True
        except Exception as e:
            self.logger.warning("从备份恢复配置失败: %s", e)
            return False

    def _backup_current_file(self) -> None:
        """保存前把**当前有效**配置复制为 .bak；损坏文件绝不覆盖好备份。"""
        try:
            if not self.config_path.is_file():
                return
            with open(self.config_path, "r", encoding="utf-8") as f:
                current = json.load(f)
            if not isinstance(current, dict) or current.get("配置文件版本") != "V3":
                return
            shutil.copy2(self.config_path, self.backup_path)
        except Exception as e:
            self.logger.debug("配置备份失败（继续原子写）: %s", e)

    def save_config_to_file(self) -> bool:
        """原子写回配置文件（tmp + os.replace），返回是否成功。

        旧实现 `open(path, 'w')` 先截断再写，而写入方有任务线程（`BaseTask` 写下次执行
        时间）、扫描线程与 FastAPI 事件循环三条路径 → 并发写会交错/截断，`Config_N.json`
        整体损坏（`ConfigService.list_configs` 遇坏 JSON 会静默跳过该配置，表现为
        "配置消失"）。这里改为同目录临时文件 + 原子替换，并用模块级锁串行化。
        """
        tmp_path = self.config_path.with_name(self.config_path.name + ".tmp")
        try:
            config_data = copy.deepcopy(self.setting_dics)
            new_content = json.dumps(config_data, ensure_ascii=False, indent=4)
            # 免写盘：内容与磁盘一致时不写文件，避免每次加载配置都触发磁盘 I/O
            if self.config_path.exists():
                try:
                    with open(self.config_path, 'r', encoding='utf-8') as f:
                        if f.read() == new_content:
                            return True
                except OSError as e:
                    self.logger.debug(f"读取配置失败（将重写）: {e}")
            self._backup_current_file()
            with _CONFIG_WRITE_LOCK:
                with open(tmp_path, 'w', encoding='utf-8') as f:
                    f.write(new_content)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, self.config_path)
            return True
        except Exception as e:
            # 原子写失败时清理临时文件，避免残留 .tmp
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError as cleanup_error:
                self.logger.warning(f"清理配置临时文件失败: {cleanup_error}")
            self.logger.error(f"保存配置失败: {str(e)}")
            return False
