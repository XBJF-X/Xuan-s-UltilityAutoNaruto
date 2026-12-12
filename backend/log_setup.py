"""
后端日志系统配置 - 分层日志 + 文件轮转 + WebSocket 推送

日志层级:
  1. Main.log（根）       — 程序全局日志，含启动/崩溃/退出，最大 10MB
  2. log/<用户名>/<日期>/Xuan.log — 每个 config 的日志，最大 100MB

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
from datetime import datetime, timedelta

from backend.utils import get_real_path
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

# config 专属文件处理器缓存（log/<用户>/<日期>/Xuan.log -> handler）
_config_file_handler_cache: dict[str, RotatingFileHandler] = {}
# 多线程首次并发创建会得到两个 handler（同文件双写、句柄泄漏），故加锁
_CONFIG_HANDLER_LOCK = threading.Lock()
# 过期 handler 缓存引用的保留天数：与 log/<用户>/<日期> 目录 3 天保留策略对齐
# （见 main._clean_old_logs）。只清缓存引用、不 close，避免误伤仍在写日志的 logger。
_CONFIG_HANDLER_KEEP_DAYS = 3


def setup_backend_logging():
    """
    初始化后端日志系统（由 lifespan 启动时调用一次）。
    返回 root logger，供后续添加 WebSocket handler。
    """
    log_root = Path(get_real_path("log"))
    log_root.mkdir(exist_ok=True)

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)

    # ---------- 1. Main.log：程序全局日志（10MB 轮转） ----------
    main_handler = RotatingFileHandler(
        filename=str(log_root / "Main.log"),
        maxBytes=10 * 1024 * 1024,   # 10MB
        backupCount=5,
        encoding="utf-8",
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


def get_config_file_handler(username: str) -> RotatingFileHandler:
    """获取/创建 config 专属的文件处理器（按日期缓存，同日同文件复用同一实例）。

    路径: log/<用户名>/<日期>/Xuan.log，100MB 轮转。
    缓存可避免 SchedulerService 重复实例化时向同一 logger 重复挂接 handler。

    用户名来自配置（可经 `PUT /api/configs/{id}/rename` 改动）→ 进路径前统一清洗，
    否则 `..\\..` 之类的名字会把日志写到 log/ 之外。
    """
    return get_config_log_handlers(username)[0]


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


def get_config_system_handler(username: str) -> RotatingFileHandler:
    """获取/创建 config 专属的 System.log 处理器（与 Xuan.log **完全同构**）。

    v0.18 起 System.log 记录 CPU/内存/进程采样：同目录、同 100MB×10 轮转、同日期目录，
    因此"有 Xuan.log 就有 System.log"，3 天目录清理（main._clean_old_logs）会一起删。
    """
    return get_config_log_handlers(username)[1]


def _get_rotating_handler(path: Path) -> RotatingFileHandler:
    """按绝对路径获取/创建 100MB×10 的轮转 handler（线程安全，同路径复用）。"""
    key = str(path)
    with _CONFIG_HANDLER_LOCK:
        _drop_stale_handler_refs_locked()
        handler = _config_file_handler_cache.get(key)
        if handler is None:
            handler = RotatingFileHandler(
                filename=key,
                maxBytes=100 * 1024 * 1024,  # 100MB
                backupCount=10,
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter(DEFAULT_FORMAT, DATE_FORMAT))
            handler.setLevel(logging.DEBUG)
            _config_file_handler_cache[key] = handler
    return handler


def _drop_stale_handler_refs_locked() -> int:
    """丢掉"日期目录已过保留期"的 handler 缓存引用（**不 close**）。

    缓存以 ``log/<用户名>/<日期>/Xuan.log`` 为键，用户改名/跨天后旧键只增不减 →
    进程活很多天时会一直持有早已没人写的文件句柄（每项 ≈ 一个句柄 + 8KB 缓冲）。

    这里只**移除缓存引用**、不 ``close()``：handler 可能仍挂在某个还在运行的
    `SchedulerService` logger 上，close 会让那个 logger 之后的每条日志都报
    "I/O operation on closed file"。移除引用后，只要没人再引用它，GC 会负责关文件。

    调用方必须持有 ``_CONFIG_HANDLER_LOCK``。
    """
    cutoff = datetime.now() - timedelta(days=_CONFIG_HANDLER_KEEP_DAYS)
    cutoff_date = cutoff.date()
    dropped = 0
    for key in list(_config_file_handler_cache):
        try:
            # key 形如 <log>/<用户名>/<YYYY-MM-DD>/Xuan.log（或 System.log）
            date_dir = Path(key).parent.name
            day = datetime.strptime(date_dir, "%Y-%m-%d").date()
        except (ValueError, OSError, TypeError):
            continue  # 非日期目录（自定义路径/测试）不动它
        if day >= cutoff_date:
            continue
        _config_file_handler_cache.pop(key, None)
        dropped += 1
    if dropped:
        logging.getLogger("LogSetup").debug(
            "已释放 %d 个过期日志 handler 缓存引用（保留最近 %d 天）",
            dropped, _CONFIG_HANDLER_KEEP_DAYS)
    return dropped


def get_config_log_handlers(username: str):
    """成对返回 ``(Xuan.log handler, System.log handler)``（同目录、同轮转参数）。

    两者一起创建，保证 "有 Xuan.log 就有 System.log"（用户的明确要求）。
    """
    log_root = Path(get_real_path("log"))
    user_dir = log_root / safe_component(username, fallback="unknown")
    date_str = datetime.now().strftime("%Y-%m-%d")
    date_dir = user_dir / date_str
    date_dir.mkdir(parents=True, exist_ok=True)
    return (_get_rotating_handler(date_dir / "Xuan.log"),
            _get_rotating_handler(date_dir / "System.log"))
