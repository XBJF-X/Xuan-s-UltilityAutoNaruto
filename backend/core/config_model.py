"""配置管理模型 - 从 utils/Base/Config.py 迁移，剥离 PySide6 依赖"""
import copy
import enum
import json
import logging
import os
import shutil
import threading
from pathlib import Path
from typing import Dict, Any, Callable

from backend.utils import get_real_path

# 写盘串行化：任务线程 / 扫描线程 / 事件循环三处都会写同一个 Config_N.json
_CONFIG_WRITE_LOCK = threading.RLock()


def config_write_lock():
    """配置写事务全局可重入锁（供 ConfigService 原子创建/重置复用）。"""
    return _CONFIG_WRITE_LOCK


def write_config_data_atomic(path, config_data: dict, *, logger_=None,
                             backup_current: bool = False) -> bool:
    """将完整配置字典原子写到指定路径（tmp+fsync+replace，全程持锁）。"""
    path = Path(path)
    log = logger_ or logging.getLogger(__name__)
    tmp_path = path.with_name(path.name + ".tmp")
    try:
        content = json.dumps(copy.deepcopy(config_data), ensure_ascii=False, indent=4)
    except Exception as e:
        log.error("序列化配置失败: %s", e)
        return False
    with _CONFIG_WRITE_LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        if f.read() == content:
                            return True
                except (OSError, UnicodeDecodeError):
                    pass
                if backup_current:
                    shutil.copy2(path, path.with_name(path.name + ".bak"))
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
            return True
        except Exception as e:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError as ce:
                log.warning("清理配置临时文件失败: %s", ce)
            log.error("写入配置失败: %s", e)
            return False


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
        config_path = Path(config_path)
        config_id = config_path.stem
        self.config_id: str = config_id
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
        （log/<日期>/<config_id>/Xuan.log），而非写入 Main.log；用户名只展示。
        logger 名含 Config_N（parent_logger.getChild(config_id)），
        供 WebSocketLogHandler 按 config_id 归类。
        """
        from backend.log_setup import get_config_log_handlers, bind_config_id
        from backend.runtime.log_sinks import get_handlers

        # 显式绑定 config_id（副本配置 id 形如 Config_1_副本，靠 logger 名正则会被错判成
        # 源配置；绑定后 WebSocket 推送直接读 record.config_id，正则仅作兜底）
        config_id = self.config_path.stem
        bind_config_id(self.logger, config_id)
        # System.log 是程序级唯一文件，不再随配置创建。
        file_handler, _program_system_handler = get_config_log_handlers(config_id)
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

    def get_config(self, key: str, empty=None) -> Any:
        if empty is None:
            empty = {}
        if key in self._PATH_KEYS:
            # 安装路径只从 setting.ini [助手设置] 读取，不读 config JSON
            # （参数迁移后旧 JSON 参数不再支持，避免残留旧路径覆盖设置中的新路径）
            try:
                from backend.core.settings_store import SettingsService
                value = SettingsService().get("助手设置", key)
                if value:
                    return str(value)
            except Exception as e:
                self.logger.warning(f"读取 setting.ini 中 {key} 失败: {e}")
            # 路径键必须是 str：默认 empty={} 是给非路径 dict 配置用的，不能传给
            # os.path.join / 模拟器控制（V18.7 MuMu 截图 TypeError 的直接触发点）。
            return empty if isinstance(empty, str) else ""
        return self.setting_dics.get(key, empty)

    def mutate(self, mutator: Callable[[Dict[str, Any]], Any]) -> bool:
        """事务化修改配置：读当前状态→修改→备份→原子写整体持锁。

        mutator 原地修改传入 dict（也可以返回新的 dict 替换）。写盘失败/异常时
        恢复修改前的内存快照；INVALID 配置直接拒绝，不触碰内存与磁盘。
        """
        with _CONFIG_WRITE_LOCK:
            if self.load_state is ConfigLoadState.INVALID:
                self.logger.error("配置处于 INVALID 状态，拒绝任何修改: %s", self.config_path)
                return False
            backup = copy.deepcopy(self.setting_dics)
            try:
                result = mutator(self.setting_dics)
                new_data = result if isinstance(result, dict) else self.setting_dics
                self.setting_dics = new_data
                self.tasks = self.setting_dics.get("任务", {})
                if not self.save_config_to_file():
                    self.setting_dics = backup
                    self.tasks = backup.get("任务", {})
                    return False
                return True
            except Exception:
                self.setting_dics = backup
                self.tasks = backup.get("任务", {})
                raise

    def set_config(self, key: str, value: Any) -> bool:
        if key in self._PATH_KEYS:
            # 安装路径只写 setting.ini [助手设置]，不落 config JSON
            try:
                from backend.core.settings_store import SettingsService
                ok = bool(SettingsService().set("助手设置", key, value))
            except Exception as e:
                self.logger.warning(f"写入 setting.ini 中 {key} 失败: {e}")
                return False
            if not ok:
                self.logger.warning(f"写入 setting.ini 中 {key} 失败")
                return False
            self.logger.debug(f"设置全局 {key} 为 {value}")
            return True
        ok = self.mutate(lambda data: data.__setitem__(key, value))
        if ok:
            self.logger.debug(f"设置 {key} 为 {value}")
        return ok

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

    def set_task_base_config(self, task_name: str, key: str, value: Any) -> bool:
        if task_name not in self.tasks:
            self.logger.warning(f"不存在[{task_name}]的配置信息")
            return False
        task = self.tasks[task_name]
        if key not in task:
            self.logger.warning(f"[{task_name}]不存在配置 {key}")
            return False

        def _mut(data: dict) -> None:
            data["任务"][task_name][key] = value

        ok = self.mutate(_mut)
        if ok:
            self.logger.debug(f"设置[{task_name}] {key} 为 {value}")
        return ok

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
        params = task.get("执行参数") or {}
        default_spec = None
        if key not in params:
            default_spec = (self._load_default_config()
                            .get("任务", {}).get(task_name, {})
                            .get("执行参数", {}).get(key))
            if not isinstance(default_spec, dict):
                self.logger.warning(f"[{task_name}]不存在执行参数 {key}")
                return False
            self.logger.info(f"[{task_name}] 补齐配置中缺失的执行参数 {key}")

        def _mut(data: dict) -> None:
            target = data["任务"][task_name].setdefault("执行参数", {})
            if key not in target and default_spec is not None:
                target[key] = copy.deepcopy(default_spec)
            if key not in target:
                raise KeyError(f"[{task_name}]不存在执行参数 {key}")
            target[key]["当前值"] = value

        ok = self.mutate(_mut)
        if ok:
            self.logger.debug(f"设置[{task_name}] {key} 为 {value}")
        return ok

    def set_task_exe_prog(self, task_name: str, key: str, value: Any) -> bool:
        if task_name not in self.tasks:
            self.logger.warning(f"不存在[{task_name}]的执行进度信息")
            return False
        task = self.tasks[task_name]
        if key not in task["执行进度"]:
            self.logger.warning(f"[{task_name}]不存在执行进度 {key}")
            return False

        def _mut(data: dict) -> None:
            data["任务"][task_name]["执行进度"][key] = value

        ok = self.mutate(_mut)
        if ok:
            self.logger.debug(f"设置[{task_name}] {key} 为 {value}")
        return ok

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

    def _migrate_legacy_preset_queue(self, user_config: Dict[str, Any],
                                     default_config: Dict[str, Any]) -> Dict[str, Any]:
        """把旧临时预设的「任务执行顺序 + 是否启用」一次性迁移为「任务预设队列」。

        旧有效顺序 = 旧任务执行顺序中仍启用的任务（去重，保持原顺序）
                     + 其余启用任务（基础优先级升序、任务名升序）。
        已有 `任务预设队列` 键（即使是空列表）时不迁移，避免覆盖用户主动清空的队列。
        """
        if not isinstance(user_config, dict):
            return user_config
        if user_config.get("配置类型") != "临时":
            return user_config
        if "任务预设队列" in user_config:
            return user_config
        default_tasks = default_config.get("任务", {}) or {}
        user_tasks = user_config.get("任务", {}) or {}
        if not isinstance(default_tasks, dict):
            default_tasks = {}
        if not isinstance(user_tasks, dict):
            user_tasks = {}

        def _info(name: str) -> Dict[str, Any]:
            info = copy.deepcopy(default_tasks.get(name) or {})
            if not isinstance(info, dict):
                info = {}
            raw = user_tasks.get(name)
            if isinstance(raw, dict):
                for key in ("是否启用", "基础优先级"):
                    if key in raw:
                        info[key] = raw[key]
            return info

        all_names = list(default_tasks.keys())
        all_names.extend(name for name in user_tasks if name not in default_tasks)
        enabled = [name for name in all_names if bool(_info(name).get("是否启用", False))]

        def _priority_key(name: str) -> tuple:
            try:
                priority = int(_info(name).get("基础优先级") or 0)
            except (TypeError, ValueError):
                priority = 0
            return priority, name

        old_order = user_config.get("任务执行顺序", [])
        if not isinstance(old_order, (list, tuple)):
            old_order = []
        ordered: list[str] = []
        for name in old_order:
            name = str(name)
            if name in enabled and name not in ordered:
                ordered.append(name)
        ordered.extend(name for name in sorted(enabled, key=_priority_key)
                       if name not in ordered)

        migrated = copy.deepcopy(user_config)
        migrated["任务预设队列"] = ordered
        self.logger.info(
            "已将旧「任务执行顺序/是否启用」迁移为「任务预设队列」: %s",
            " -> ".join(ordered) or "空")
        return migrated

    def _merge_v3_configs(self, user_config: Dict[str, Any], default_config: Dict[str, Any]) -> Dict[str, Any]:
        """递归合并V3配置：用户配置覆盖默认配置，缺失项用默认配置补充"""
        user_config = self._migrate_legacy_preset_queue(user_config, default_config)
        merged = copy.deepcopy(default_config)
        # DefaultConfig 的新用户默认是明确雷电；V17/旧配置没有该键时保持
        # “自动按截图模式推断”，否则升级后会被默认值改成雷电而与 MuMu 截图冲突。
        if "模拟器类型" not in user_config:
            merged["模拟器类型"] = 0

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

        # 任务预设队列：保持列表顺序与重复项，仅收敛掉明显非法元素
        queue = merged.get("任务预设队列", [])
        if not isinstance(queue, (list, tuple)):
            queue = []
        merged["任务预设队列"] = [item for item in queue
                                 if isinstance(item, str) and item]
        # 任务错误记录：仅接受对象列表；字段级清洗/去重由持久化层负责
        records = merged.get("任务错误记录", [])
        if not isinstance(records, (list, tuple)):
            records = []
        merged["任务错误记录"] = [item for item in records if isinstance(item, dict)]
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
        # 配置项准入原则：只保留 DefaultConfig.json 声明的顶层键。
        # 旧版本/手工写入的隐藏键（如「启动就绪等待秒」「自动更新」「错误自动截图」）
        # 一律从内存和下一次写盘中清除，代码不得再读到未注册参数。
        self._prune_unregistered_keys(default_config)
        self._normalize_screen_mode_fields()
        self.logger.debug("配置合并完成")

    def _prune_unregistered_keys(self, default_config: dict) -> None:
        """删除 DefaultConfig 未声明的顶层键（防止历史残留继续影响运行）。"""
        allowed = set(default_config)
        removed = [key for key in self.setting_dics if key not in allowed]
        for key in removed:
            self.setting_dics.pop(key, None)
        if removed:
            self.logger.warning(
                "已移除未在 DefaultConfig.json 声明的配置项：%s", "、".join(removed))

    def _normalize_screen_mode_fields(self) -> None:
        """归一旧截图模式 / 其他手动串口的不合法截图模式。

        - WindowCapture（1）方案已移除：旧配置回退 DroidCastRaw（0）并写回；
        - 其他（手动串口，类型 3）不允许 LD(4)/MuMu(3) 截图模式：回退 0。
        """
        raw_mode = self.setting_dics.get("截图模式", 4)
        try:
            mode = int(float(raw_mode))
        except (TypeError, ValueError):
            mode = -1
        try:
            emulator_type = int(float(self.setting_dics.get("模拟器类型", 0) or 0))
        except (TypeError, ValueError):
            emulator_type = 0
        if mode not in (0, 2, 3, 4):
            reason = ("WindowCapture 截图方案已移除" if mode == 1
                      else f"截图模式 {raw_mode!r} 不受支持")
            self.setting_dics["截图模式"] = 0
            self.logger.warning("配置 %s %s，已回退 DroidCastRaw（0）",
                                reason, self.config_path)
            mode = 0
        if emulator_type == 3 and mode in (3, 4):
            self.setting_dics["截图模式"] = 0
            self.logger.warning(
                "配置 %s 为其他（手动串口），不支持截图模式 %s，已回退 DroidCastRaw（0）",
                self.config_path, "LD" if mode == 4 else "MuMu")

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
        with _CONFIG_WRITE_LOCK:
            if self.load_state is ConfigLoadState.INVALID:
                self.logger.error(
                    "配置处于 INVALID 状态，拒绝写盘（避免覆盖损坏文件）: %s",
                    self.config_path)
                return False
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
