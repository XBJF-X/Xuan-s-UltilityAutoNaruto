"""
后端日志系统配置 - 分层日志 + 文件轮转 + WebSocket 推送

日志层级:
  1. log/<日期>/Main.log   — 程序全局日志，含启动/崩溃/退出，最大 10MB
  2. log/<日期>/<config_id>/Xuan.log — 每个配置的日志，最大 100MB
  3. log/<日期>/System.log — 程序级资源/内存采样（唯一一份）

传播规则:
  - SchedulerService_Config_* / Config_* → **仅**写 config 专属文件（propagate=False），
    不再混入 Main.log；配置级操作全部归该配置日志
  - 其他（WebSocket, API, 全局设置等）→ 仅写入 Main.log
  - 前端 LogPanel 通过 WebSocketLogHandler 接收（已按 config_id 隔离）
"""
import logging
import re
import threading
import time

logger = logging.getLogger(__name__)
from logging.handlers import RotatingFileHandler
from pathlib import Path

from backend.runtime.log_paths import (
    log_root as log_path_root, program_log_path, user_log_path, today_str,
)
from backend.runtime.paths import safe_component


# ===== 抑制嘈杂的第三方库日志 =====
SILENT_LOGGERS = ["comtypes", "uiautomator2", "adbutils", "urllib3", "requests"]

# ===== 日志格式 =====
DEFAULT_FORMAT = "%(asctime)s [%(levelname)s] %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# ===== config_id 显式绑定 =====
# 旧实现只靠 `re.search(r'(Config_\d+)', logger_name)` 从 logger 名**猜** config_id：
# 副本配置的 logger 名是 `SchedulerService_Config_1_副本`（config_service.duplicate_config
# 生成的 id 形如 Config_1_副本 / Config_1_副本2），非锚定正则会把副本日志错判成 Config_1
# → 副本日志面板永远空白、源面板混入副本日志。现在由创建 logger 的一方显式打标
# （`record.config_id`），WebSocket 推送优先读取该字段，正则仅作旧路径兜底。
CONFIG_ID_ATTR = "config_id"
# 兜底正则：Config_N 及其副本后缀（仅用于未打标的记录 / 历史日志文件解析）
CONFIG_ID_PATTERN = re.compile(r"(Config_\d+(?:_副本\d*)?)")


def extract_config_id(*, explicit: str = "", logger_name: str = "") -> str:
    """取 config_id：显式绑定优先，其次从 logger 名兜底解析。"""
    if explicit:
        return str(explicit)
    match = CONFIG_ID_PATTERN.search(logger_name or "")
    return match.group(1) if match else ""


class _DropConfigFromMainFilter(logging.Filter):
    """生产端隔离：配置级记录绝不写入 Main.log。

    配置 logger 正常已 ``propagate=False``；这里再加一道 handler 级保险，
    防止未来新增/误改 logger 时同一句配置日志同时进入 Main.log 与 Xuan.log。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, CONFIG_ID_ATTR, ""):
            return False
        return not extract_config_id(logger_name=record.name)


class _ConfigIdFilter(logging.Filter):
    """给经过该 logger 的记录打上 `config_id` 属性（供 WS 推送与日志归类使用）"""

    def __init__(self, config_id: str):
        super().__init__()
        self._config_id = config_id

    def filter(self, record: logging.LogRecord) -> bool:
        record.config_id = self._config_id
        return True


def bind_config_id(logger: logging.Logger, config_id: str) -> None:
    """把 config_id 显式绑定到 logger（幂等）。

    注意：只对该 logger 自身产生的记录生效；其子 logger（如 `.Device`）的记录会沿
    层级冒泡到父 logger 的 handler，不经过父 logger 的 filter —— 这类记录仍由
    `extract_config_id` 的正则兜底（logger 名包含 `Config_N`）。
    """
    if not config_id:
        return
    for existing in logger.filters:
        if isinstance(existing, _ConfigIdFilter) and existing._config_id == config_id:
            return
    logger.addFilter(_ConfigIdFilter(config_id))

# 配置 Xuan.log / 程序级日志 handler 缓存（按 config_id/文件名复用，日期由 handler 切换）
_config_file_handler_cache: dict[str, logging.Handler] = {}
_program_handler_cache: dict[str, logging.Handler] = {}
_path_handler_cache: dict[str, logging.Handler] = {}
# 多线程首次并发创建会得到两个 handler（同文件双写、句柄泄漏），故加锁
_CONFIG_HANDLER_LOCK = threading.Lock()
# 过期 handler 缓存引用的保留天数：与 log/<用户>/<日期> 目录 3 天保留策略对齐
# （见 main._clean_old_logs）。只清缓存引用、不 close，避免误伤仍在写日志的 logger。
_CONFIG_HANDLER_KEEP_DAYS = 3


class DailyFolderRotatingFileHandler(logging.Handler):
    """按日期目录自动切换的 RotatingFileHandler 包装。

    `path_factory(date)` 返回目标文件；每条日志写入前检查日期，跨天自动
    close 旧文件、打开 `log/<新日期>/<name>`。
    """

    def __init__(self, path_factory, max_bytes: int, backup_count: int,
                 level: int = logging.DEBUG) -> None:
        super().__init__(level=level)
        self._path_factory = path_factory
        self._max_bytes = int(max_bytes)
        self._backup_count = int(backup_count)
        self._date = ""
        self._delegate: RotatingFileHandler | None = None

    @property
    def baseFilename(self) -> str:  # 兼容 logging 常见 introspection
        self._ensure_delegate()
        return self._delegate.baseFilename if self._delegate else ""

    @property
    def maxBytes(self) -> int:
        return self._max_bytes

    @property
    def backupCount(self) -> int:
        return self._backup_count

    @property
    def encoding(self) -> str:
        return "utf-8"

    def _ensure_delegate(self) -> None:
        date = today_str()
        if self._delegate is not None and date == self._date:
            return
        if self._delegate is not None:
            try:
                self._delegate.close()
            except Exception:
                pass
        path = Path(self._path_factory(date))
        path.parent.mkdir(parents=True, exist_ok=True)
        delegate = RotatingFileHandler(
            filename=str(path), maxBytes=self._max_bytes,
            backupCount=self._backup_count, encoding="utf-8")
        delegate.setFormatter(self.formatter or logging.Formatter(
            DEFAULT_FORMAT, DATE_FORMAT))
        delegate.setLevel(self.level)
        self._delegate = delegate
        self._date = date

    def emit(self, record: logging.LogRecord) -> None:
        self.acquire()
        try:
            self._ensure_delegate()
            self._delegate.emit(record)
        finally:
            self.release()

    def flush(self) -> None:
        self.acquire()
        try:
            if self._delegate is not None:
                self._delegate.flush()
        finally:
            self.release()

    def close(self) -> None:
        self.acquire()
        try:
            if self._delegate is not None:
                self._delegate.close()
                self._delegate = None
        finally:
            self.release()
            super().close()


def setup_backend_logging():
    """
    初始化后端日志系统（由 lifespan 启动时调用一次）。
    返回 root logger，供后续添加 WebSocket handler。
    """
    log_path_root().mkdir(parents=True, exist_ok=True)

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)

    # ---------- 1. Main.log：程序全局日志（log/<日期>/Main.log，10MB 轮转） ----------
    main_handler = DailyFolderRotatingFileHandler(
        lambda date: program_log_path("Main.log", date),
        max_bytes=10 * 1024 * 1024, backup_count=5,
    )
    main_handler.setFormatter(logging.Formatter(DEFAULT_FORMAT, DATE_FORMAT))
    main_handler.setLevel(logging.DEBUG)
    # 生产端单写：配置级记录只进该配置的 Xuan.log，不允许在 Main.log 再写一份
    main_handler.addFilter(_DropConfigFromMainFilter())
    root_logger.addHandler(main_handler)

    # ---------- 2. 抑制第三方库的冗杂日志 ----------
    for name in SILENT_LOGGERS:
        lgr = logging.getLogger(name)
        lgr.setLevel(logging.WARNING)
        lgr.propagate = False

    return root_logger


def flush_all_handlers():
    """
    手动 flush 所有 logger 的文件 handler，确保缓冲中的日志写回磁盘。
    在反馈打包等需要完整落盘日志的场景前调用，避免实时日志遗漏。
    """
    # 遍历 root 与所有已注册 logger
    names = ["root"] + list(logging.root.manager.loggerDict.keys())
    for name in names:
        logger = logging.getLogger(name if name != "root" else "")
        for handler in logger.handlers:
            try:
                handler.flush()
            except Exception:
                pass


def get_config_file_handler(config_id: str) -> RotatingFileHandler:
    """获取/创建配置专属 Xuan.log 处理器（按 config_id 复用，日期自动切换）。

    路径: log/<日期>/<config_id>/Xuan.log，100MB 轮转。
    """
    return get_config_log_handlers(config_id)[0]


# ===== 「调试模式」配置集合（WS 出口判定用，2s 缓存）=====
_DEBUG_IDS_TTL_SECONDS = 2.0
_debug_ids_cache = {"at": 0.0, "ids": frozenset()}
_debug_ids_lock = threading.Lock()


def debug_config_ids() -> frozenset:
    """当前开启了 [配置] 调试模式 的 config_id 集合（2s 缓存）。

    用于 WS 日志出口：未开调试模式的配置，其 DEBUG **不进面板**（只落文件）。
    读配置失败时返回空集合（= 全部按"未开调试"处理，面板更干净而不是更吵）。
    """
    now = time.monotonic()
    with _debug_ids_lock:
        if now - _debug_ids_cache["at"] < _DEBUG_IDS_TTL_SECONDS:
            return _debug_ids_cache["ids"]
    ids = set()
    try:
        from backend.services.config_service import shared_config_service
        for item in shared_config_service.list_configs():
            config_id = str(item.get("id") or "")
            cfg = shared_config_service.get_config(config_id) if config_id else None
            if cfg is None:
                continue
            try:
                enabled = int(cfg.get_config("调试模式", 0) or 0)
            except (TypeError, ValueError):
                enabled = 0
            if enabled:
                ids.add(config_id)
    except Exception as e:
        logger.debug("读取调试模式配置集合失败（按全部关闭处理）: %s", e)
    frozen = frozenset(ids)
    with _debug_ids_lock:
        _debug_ids_cache.update({"at": now, "ids": frozen})
    return frozen


def reset_debug_config_cache() -> None:
    """清空缓存（设置变更后/单测用）。"""
    with _debug_ids_lock:
        _debug_ids_cache.update({"at": 0.0, "ids": frozenset()})


def get_program_file_handler(name: str, *, max_bytes: int = 100 * 1024 * 1024,
                             backup_count: int = 10) -> DailyFolderRotatingFileHandler:
    """获取/创建程序级日志处理器（log/<日期>/<name>）。"""
    safe_name = safe_component(name, fallback="program.log")
    with _CONFIG_HANDLER_LOCK:
        handler = _program_handler_cache.get(safe_name)
        if handler is None:
            handler = DailyFolderRotatingFileHandler(
                lambda date, n=safe_name: program_log_path(n, date),
                max_bytes=max_bytes, backup_count=backup_count)
            handler.setFormatter(logging.Formatter(DEFAULT_FORMAT, DATE_FORMAT))
            handler.setLevel(logging.DEBUG)
            _program_handler_cache[safe_name] = handler
    return handler


def get_config_system_handler(username: str) -> logging.Handler:  # noqa: ARG001
    """兼容旧调用：System.log 现在是程序级，返回同一个程序级 handler。"""
    return get_program_file_handler("System.log")


def get_config_log_handlers(config_id: str):
    """兼容旧 API：返回 (Xuan.log handler, 程序级 System.log handler)。

    新结构下 System.log 不再是配置级；第二个返回值仅供旧调用点过渡，
    不再按配置创建文件。日志路径按 config_id 而非展示用户名。
    """
    safe_name = safe_component(config_id, fallback="unknown")
    with _CONFIG_HANDLER_LOCK:
        handler = _config_file_handler_cache.get(safe_name)
        if handler is None:
            handler = DailyFolderRotatingFileHandler(
                lambda date, u=safe_name: user_log_path(u, date),
                max_bytes=100 * 1024 * 1024, backup_count=10)
            handler.setFormatter(logging.Formatter(DEFAULT_FORMAT, DATE_FORMAT))
            handler.setLevel(logging.DEBUG)
            _config_file_handler_cache[safe_name] = handler
    return handler, get_program_file_handler("System.log")


def close_config_log_handler(config_id: str) -> None:
    """配置删除归档前释放其 Xuan.log 句柄并从相关 logger 摘除（Windows 重命名需要）。"""
    safe_name = safe_component(config_id, fallback="unknown")
    with _CONFIG_HANDLER_LOCK:
        handler = _config_file_handler_cache.pop(safe_name, None)
    if handler is None:
        return
    try:
        handler.flush()
    except Exception:
        pass
    for obj in list(logging.root.manager.loggerDict.values()):
        if isinstance(obj, logging.Logger) and handler in obj.handlers:
            obj.removeHandler(handler)
    try:
        handler.close()
    except Exception:
        pass


def _get_rotating_handler(path: Path) -> logging.Handler:
    """旧测试/兼容入口：按完整路径返回一个每日目录 handler。

    新代码不应再直接使用它；保留是为了逐步迁移。
    """
    return _get_handler_for_path(Path(path))


def _get_handler_for_path(path: Path) -> logging.Handler:
    with _CONFIG_HANDLER_LOCK:
        key = str(path)
        handler = _path_handler_cache.get(key)
        if handler is None:
            # 固定路径：使用普通 RotatingFileHandler，不跨日期切换
            Path(key).parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                filename=key, maxBytes=100 * 1024 * 1024,
                backupCount=10, encoding="utf-8")
            handler.setFormatter(logging.Formatter(DEFAULT_FORMAT, DATE_FORMAT))
            handler.setLevel(logging.DEBUG)
            _path_handler_cache[key] = handler
    return handler


def _drop_stale_handler_refs_locked() -> int:
    """旧缓存清理兼容函数；新结构按用户名缓存，不再按日期累积。"""
    return 0
