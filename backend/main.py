"""
Xuan Backend - FastAPI 服务入口

以子进程方式启动，由 Electron 主进程管理生命周期。
开发阶段可直接通过 `uvicorn backend.main:app` 运行。
"""
import atexit
import hmac
import logging
import os
import signal
import sys
import threading
import traceback
from pathlib import Path

# 将项目根目录加入 sys.path，以便直接引用现有代码
_project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_project_root))

# WMI 卡死兜底：SQLAlchemy 导入期会调 platform.machine()，WMI 服务卡死的机器上
# 会无限阻塞（表现为"后端 60s 起不来"）。必须在导入 API 模块（间接导入 SQLAlchemy）
# 之前安装。详见 backend/core/wmi_compat.py。
from backend.core.wmi_compat import install_wmi_fallback  # noqa: E402

install_wmi_fallback()

# 必须在任何 adbutils / minidevice 导入之前固定 adb 路径：本机其他工具的 adb
# 会与依赖库自带的 adb 争用同一个 adb server（5037），导致 MiniTouch 初始化时
# socket 读不到内容。见 backend/runtime/adb_env.py。
from backend.runtime.adb_env import build_adb_command, ensure_bundled_adb  # noqa: E402

ensure_bundled_adb()

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.api.schemas import HealthResponse, ReadyResponse

# 逐个导入 API 路由模块并容错：任一模块因依赖缺失（如热更新后缺少新版安装包中的依赖）
# 导入失败时，跳过该模块并记录，保证应用仍能启动（前端界面可显示、检查更新可用）。
import importlib

# (模块名, 路由前缀, 标签)；顺序与原先一致
_API_ROUTERS_SPEC = [
    ("config", "/api/configs", "配置管理"),
    ("tasks", "/api/tasks", "任务管理"),
    ("scheduler", "/api/scheduler", "调度器"),
    ("settings", "/api/settings", "全局设置"),
    ("utils", "/api/utils", "工具"),
    ("validate", "/api/utils", "工具"),
    # 回滚入口独立注册：utils 包会连带导入 update.router，更新链路坏掉时整包失效，
    # 而回滚必须仍然可用（见 backend/api/recovery.py 顶部说明）
    ("recovery", "/api/utils", "工具"),
    ("update_v18", "/api/update", "V18 更新"),
    ("device", "/api/device", "设备"),
    ("resource", "/api/resource", "资源管理"),
    ("ws", "/ws", "WebSocket"),
]

# 各路由模块导入结果（导入失败为 None）
_API_MODULES: dict[str, object] = {}
# 导入失败的模块及原因：写入 runtime.module_registry 供 api 层读取
# （阶段 3.4：api 不再 `import backend.main` 来取这份清单，消除 api → main → api 隐式循环）
from backend.runtime import module_registry as _module_registry  # noqa: E402

for _mod_name, _prefix, _tag in _API_ROUTERS_SPEC:
    try:
        _API_MODULES[_mod_name] = importlib.import_module(f"backend.api.{_mod_name}")
    except Exception as _e:
        _API_MODULES[_mod_name] = None
        _module_registry.record_failed_module(f"{_mod_name}: {_e}")

# 兼容既有引用（历史名字，内容与登记表保持一致）
_FAILED_API_MODULES: list[str] = _module_registry.failed_modules()

# ===== 全局崩溃捕获 =====
# 将未捕获的异常也通过 logging 发送到 WebSocket（而不只是 stderr）
_original_excepthook = sys.excepthook


def _websocket_excepthook(exc_type, exc_value, exc_tb):
    """将未捕获异常通过 logging.error 发送（WebSocketLogHandler 会自动捕获）"""
    tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    logging.getLogger("CRASH").error(f"[程序异常退出] 未捕获的异常:\n{tb_text}")
    if _original_excepthook is not None:
        _original_excepthook(exc_type, exc_value, exc_tb)


sys.excepthook = _websocket_excepthook

# 捕获后台线程的未处理异常
_original_thread_excepthook = threading.excepthook if hasattr(threading, 'excepthook') else None


def _websocket_thread_excepthook(args):
    tb_text = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
    logging.getLogger("CRASH").error(f"[程序异常退出] 后台线程异常:\n{tb_text}")
    if _original_thread_excepthook:
        _original_thread_excepthook(args)


if hasattr(threading, 'excepthook'):
    threading.excepthook = _websocket_thread_excepthook

from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期：启动时初始化，关闭时清理"""
    import asyncio
    from backend.log_setup import setup_backend_logging

    # ---- 启动逻辑 ----
    # 1. 初始化文件日志系统（Main.log 10MB 轮转）
    setup_backend_logging()
    # 1-0. 阶段内存采样：基线从这里开始（后续设备/截图/停止阶段都相对它）
    from backend.runtime.memory_probe import memory_probe
    memory_probe.mark("backend:lifespan:ready")

    # 1-0. 系统资源监控（每 30s 写 log/<日期>/System.log，程序级唯一一份；
    #      只写文件、不进日志面板）
    from backend.services.system_monitor import get_system_monitor
    try:
        get_system_monitor().start()
    except Exception as e:
        logging.getLogger("WebSocket").warning("系统资源监控启动失败: %s", e)

    # 1-1. 记录启动横幅（启动时间/客户端版本/Commit/构建时间），
    #      写入 Main.log，并 print 到 stdout（生产环境由 launcher 重定向到 backend.log）
    from backend.runtime_info import build_start_banner
    root_logger = logging.getLogger()
    start_banner = build_start_banner("Xuan Backend")
    root_logger.info("\n" + start_banner)
    print(start_banner, flush=True)

    # 2. 添加 WebSocket 日志推送（全局共享实例，root 与 config logger 共用）
    #    模块导入失败时跳过，不阻塞应用启动（前端界面与检查更新仍可用）
    ws_module = _API_MODULES.get("ws")
    if ws_module is not None:
        try:
            ws_handler = ws_module.get_ws_log_handler()
            ws_handler.setFormatter(logging.Formatter("%(message)s"))
            ws_handler.set_loop(asyncio.get_running_loop())
            ws_handler.setLevel(logging.DEBUG)
            root_logger = logging.getLogger()
            if ws_handler not in root_logger.handlers:
                root_logger.addHandler(ws_handler)
            # 阶段 3.4：把 WS handler 注册到 runtime.log_sinks，供 core/services 的
            # config logger 自行挂载（它们不再反向 import api.ws）
            from backend.runtime.log_sinks import register_handler as _register_log_sink
            _register_log_sink(ws_handler)
            logging.getLogger("WebSocket").info("WebSocket 日志推送已启动")
        except Exception as e:
            logging.getLogger("WebSocket").warning("WebSocket 日志推送初始化失败: %s", e)
    else:
        logging.getLogger("WebSocket").warning("ws 模块导入失败，跳过 WebSocket 日志推送")

    # 2-1. v0.18：实时画面推送线程（WS 订阅才抓帧；无人订阅时空转 5Hz，零开销）
    try:
        from backend.api.preview import preview_stream
        preview_stream.start()
    except Exception as e:
        logging.getLogger("WebSocket").warning("实时画面推送启动失败: %s", e)

    # 2-0. adb server 预热（后台线程，不阻塞启动）：程序退出时会 adb kill-server
    #      （issue #4），下次首次访问 adb 要付 3~5.5s 冷启动；若等到用户点「启动调度器」
    #      才开始拉起，预检的 5s 预算常常不够 → 假报"串口未在 adb 设备列表中发现"。
    #      这里在用户操作之前先起 server + 触发端口扫描（见 backend/runtime/adb_keeper.py）。
    try:
        from backend.runtime.adb_keeper import warm_up_async
        if warm_up_async():
            logging.getLogger("WebSocket").info("adb server 预热已开始（后台）")
    except Exception as e:
        logging.getLogger("WebSocket").warning("adb 预热启动失败（忽略）: %s", e)

    # 2-1b. 场景资源图跳转注册表预热（后台线程）：TransitionManager 首次构建约 3.3s，
    #       不预热的话用户第一次打开场景图会白等 3 秒；预热后 /resource/graph 首请求 ~20ms。
    def _warm_resource_transitions() -> None:
        try:
            from backend.api.resource import _implemented_transitions
            total = len(_implemented_transitions())
            logging.getLogger("ResourceAPI").info(
                "场景跳转注册表预热完成（%d 条）", total)
        except Exception as e:                       # 预热失败不影响后端启动
            logging.getLogger("ResourceAPI").warning(
                "场景跳转注册表预热失败（忽略）: %s", e)

    threading.Thread(target=_warm_resource_transitions,
                     name="resource-graph-warmup", daemon=True).start()

    # 2-1. 把主事件循环注入调度器 API 层：阻塞型端点（start/stop/precheck…）改由
    #      FastAPI 线程池执行后，后台线程推送状态必须用显式注入的 loop，不能再靠
    #      `asyncio.get_event_loop()`（3.12 下工作线程会抛 RuntimeError 并丢推送）。
    #      同时注入进程内事件总线（runtime/events.py）：后台任务的协程订阅者
    #      （进度推送）也投递到同一个 loop。
    try:
        from backend.runtime.events import event_bus
        event_bus.bind_loop(asyncio.get_running_loop())
    except Exception as e:
        logging.getLogger("WebSocket").warning("事件总线事件循环注入失败: %s", e)
    scheduler_module = _API_MODULES.get("scheduler")
    bind_loop = getattr(scheduler_module, "bind_main_loop", None)
    if bind_loop is not None:
        try:
            bind_loop(asyncio.get_running_loop())
        except Exception as e:
            logging.getLogger("WebSocket").warning("调度器事件循环注入失败: %s", e)

    # 2-2. 预约启动：加载各配置的「预约启动」并启动内存定时器；
    #      任务计划只做唤醒，启动时后台对账（补缺失/清孤儿）。必须在事件循环与
    #      调度器绑定之后，避免到点回调里的 start_scheduler 拿不到 loop。
    _start_schedule_runtime()

    # 3. 清理过期日志
    _clean_old_logs()
    memory_probe.mark("backend:startup:done")

    yield  # 应用运行期间
    memory_probe.mark("backend:shutdown:begin")

    # ---- 关闭逻辑 ----
    # 先停预约启动线程（避免关闭过程中再触发启动链），再停预览/调度器。
    _stop_schedule_runtime()
    # 先停实时画面推送（它在抓 device.screen_cap，必须先于调度器停止，否则会和
    # 释放设备的动作抢同一个连接）
    try:
        from backend.api.preview import preview_stream
        preview_stream.stop()
    except Exception as e:
        logging.getLogger("WebSocket").warning("实时画面推送停止失败: %s", e)
    # 先停调度器（停任务 → 等连点/任务线程收尾 → 释放设备并清残留触点），
    # 再释放数据库引擎；否则任务线程会被硬杀在连点批次中途，设备端 evdev MT slot
    # 停在按下态（表现为"之后点一下屏幕就同时触发所有预设坐标"）。
    _shutdown_schedulers()
    _release_ocr_resources()
    # v0.18：退出前落一条资源快照并停掉监控线程（flush 所有 System.log）
    try:
        _monitor = get_system_monitor()
        _monitor.sample("app:stop")
        _monitor.stop()
    except Exception as e:
        logging.getLogger("WebSocket").warning("系统资源监控停止失败: %s", e)
    _dispose_resource_db()
    # 记录退出横幅（退出时间/原因），写入 Main.log 并 print 到 stdout（backend.log）
    from backend.runtime_info import build_exit_banner
    exit_banner = build_exit_banner("Xuan Backend", reason="正常退出")
    logging.getLogger("WebSocket").info("\n" + exit_banner)
    print(exit_banner, flush=True)
    logging.getLogger("WebSocket").info("应用关闭")
    # 程序退出时清理 adb server（issue #4：避免退出后残留 adb 进程）
    _shutdown_adb_server()


def _start_schedule_runtime() -> None:
    """加载配置里的预约启动并启动检查线程；任务计划在后台对账。

    注意：
    - 必须在 device API 模块成功导入（fire 回调已注入）后调用；
    - 任务计划状态/注册失败不影响后端启动；预约条目仍保留在配置里；
    - 测试隔离下 get_task_scheduler_service() 返回内存 fake，不触碰真实任务计划。
    """
    log = logging.getLogger("StartSchedule")
    if _API_MODULES.get("device") is None:
        log.warning("device API 模块导入失败，跳过预约启动运行时初始化")
        return
    try:
        from backend.services.schedule_store import ConfigScheduleStore
        from backend.services.start_schedule import start_schedule
        from backend.services.task_scheduler import get_task_scheduler_service

        scheduler = get_task_scheduler_service()
        start_schedule.configure_backing(
            store=ConfigScheduleStore(), task_scheduler=scheduler)
        loaded = start_schedule.load_from_store()
        start_schedule.start()
        log.info("预约启动运行时已启动：加载 %d 条，后台对账任务计划", loaded)

        def _reconcile_schedule_tasks() -> None:
            try:
                report = start_schedule.reconcile_tasks()
                if report.get("created") or report.get("deleted") or report.get("errors"):
                    log.info("预约启动任务计划对账完成：created=%s deleted=%s errors=%s",
                             report.get("created"), report.get("deleted"),
                             report.get("errors"))
            except Exception as e:
                log.warning("预约启动任务计划对账失败（不影响运行）: %s", e)

        threading.Thread(target=_reconcile_schedule_tasks,
                         name="schedule-task-reconcile", daemon=True).start()
    except Exception as e:
        log.warning("预约启动运行时初始化失败（不影响其它功能）: %s", e, exc_info=True)


def _stop_schedule_runtime() -> None:
    """关闭预约启动检查线程；不删除持久化预约或任务计划（下次启动继续）。"""
    try:
        from backend.services.start_schedule import start_schedule
        start_schedule.stop()
    except Exception as e:
        logging.getLogger("Shutdown").warning("停止预约启动线程失败: %s", e)


def _release_ocr_resources() -> None:
    """退出前强制释放 OCR 资源（worker 进程 / 进程内引擎），避免"关程序前还挂着 300MB"。"""
    try:
        from backend.runtime import ocr_runtime
        result = ocr_runtime.maybe_release("exit", force=True)
        if result.get("released"):
            print(f"OCR 资源已释放：{result}")
    except Exception as e:
        print(f"释放 OCR 资源失败（忽略）: {e}")


def _shutdown_schedulers():
    """停止全部调度器实例，返回未能正常收尾的 config_id 列表。

    兜底逻辑：launcher 关窗口时用 terminate 强杀后端，此处仅在优雅退出时生效。
    """
    from backend.services.scheduler_manager import get_scheduler_manager
    try:
        failed = get_scheduler_manager().shutdown_all("程序退出")
        if failed:
            logging.getLogger("Shutdown").warning("未完成收尾的调度器: %s", failed)
        return failed
    except Exception as e:
        logging.getLogger("Shutdown").warning("停止调度器失败: %s", e, exc_info=e)
        return []


def _dispose_resource_db():
    """释放资源库 SQLAlchemy 引擎（否则热更新覆盖 src/database.db 时文件被占用）。

    过去这刀是在热更新流程里手工补的（见 api/utils.py 的 ResourceDBManager.engine
    释放），说明生命周期缺少统一出口。
    """
    try:
        from backend.tools.resource_db import ResourceDBManager
        if ResourceDBManager.dispose_engine():
            logging.getLogger("Shutdown").info("资源库数据库引擎已释放")
    except Exception as e:
        logging.getLogger("Shutdown").warning("释放资源库引擎失败: %s", e)



def _shutdown_adb_server():
    """程序退出时停止全局 adb server，避免退出后残留 adb 进程（issue #4）。

    兜底逻辑：launcher 关闭窗口时用 terminate 强杀后端，atexit/lifespan
    仅在优雅退出时触发；主清理已由 launcher.stop_adb_server() 承担。
    清理失败不阻塞退出，但记录日志供排查。

    例外：`XUAN_SKIP_ADB_CLEANUP=1` 时跳过。用途是**测试/工具/临时实例**——
    它们退出时不应该杀掉用户正在运行的那个实例所依赖的 adb server
    （本会话的端到端冒烟就踩到过：临时实例退出把 adb server 带走了）。
    """
    if os.environ.get("XUAN_SKIP_ADB_CLEANUP"):
        logging.getLogger("Shutdown").info(
            "已按 XUAN_SKIP_ADB_CLEANUP 跳过 adb server 清理")
        return
    try:
        import xuan_process as xp
        argv = build_adb_command("kill-server")
        if not argv:
            logging.getLogger("Shutdown").info("adb 不可用，跳过 adb server 清理")
            return
        result = xp.run_hidden(
            argv, capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="ignore",
        )
        if result.returncode == 0:
            logging.getLogger("Shutdown").info("adb server 已停止（adb kill-server）")
        else:
            logging.getLogger("Shutdown").warning(
                "adb kill-server 返回非零（%s）：%s", result.returncode,
                ((result.stdout or "") + (result.stderr or "")).strip()[:300],
            )
    except FileNotFoundError:
        logging.getLogger("Shutdown").info("未找到 adb，跳过 adb server 清理")
    except Exception as e:
        logging.getLogger("Shutdown").warning("adb kill-server 执行异常: %s", e)


# 进程退出兜底清理（覆盖开发模式等 launcher 不参与的场景）
atexit.register(_shutdown_adb_server)


app = FastAPI(
    title="Xuan Backend",
    version="2.0.0",
    description="火影忍者日常助手 - 后端 API 服务",
    lifespan=lifespan,
)

# ===== 全局 API 异常日志 =====
# 此前 API 中 raise 的 HTTPException / 未处理异常只返回 JSON 给前端、不落日志，
# 排查用户前端交互导致的错误时需要从日志回查，因此在此统一记录
# （含请求方法 / 路径 / 状态码 / 详情，按级别区分 4xx 与 5xx）。
_api_logger = logging.getLogger("API")


@app.exception_handler(StarletteHTTPException)
async def _api_http_exception_handler(request: Request, exc: StarletteHTTPException):
    # 仅记录 API/WebSocket 路径（前端交互产生）；静态资源 404 由 SPA 回退中间件接管，避免刷屏
    path = request.url.path
    if path.startswith("/api/") or path.startswith("/ws/"):
        if exc.status_code >= 500:
            _api_logger.error("API 错误: %s %s -> %d %s", request.method, path, exc.status_code, exc.detail)
        else:
            _api_logger.warning("API 错误: %s %s -> %d %s", request.method, path, exc.status_code, exc.detail)
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def _api_validation_exception_handler(request: Request, exc: RequestValidationError):
    # 前端发送非法请求体/参数时 FastAPI 返回 422，默认同样不落日志
    _api_logger.warning("API 参数校验失败: %s %s -> %s", request.method, request.url.path, exc.errors())
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


@app.exception_handler(Exception)
async def _api_unhandled_exception_handler(request: Request, exc: Exception):
    # 端点未捕获异常：默认只由 uvicorn 写入 backend.log，这里补写 Main.log（含完整 traceback）
    _api_logger.error("API 未处理异常: %s %s", request.method, request.url.path, exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": f"服务器内部错误: {exc}"})


def _clean_old_logs():
    """清理日志及第一类截图：删除过期日期目录（含配置目录内 screenshot/）+ 删除旧结构日志。

    新结构只认 log/<YYYY-MM-DD>/；旧结构（log/<用户名>/<日期>/）直接视为不存在，
    启动时删除。旧根目录 Main.log / launcher.log / backend.log 等也一并删除。
    ``screen_shot/<用户名>/战力截图/`` 不在此清理范围。
    """
    import shutil

    from backend.runtime.log_paths import is_day_name, log_root

    root = log_root()
    if not root.exists():
        return

    from datetime import datetime, timedelta
    now = datetime.now()
    cutoff = (now - timedelta(days=3)).date()
    removed = 0
    legacy_removed = 0

    # 1) 新结构：删除超过 3 天的整个日期目录
    for path in list(root.iterdir()):
        if not path.is_dir() or not is_day_name(path.name):
            continue
        try:
            dir_date = datetime.strptime(path.name, "%Y-%m-%d").date()
        except ValueError:
            continue
        if dir_date < cutoff:
            archive = path / "_deleted"
            if archive.is_dir():
                # 删除配置产生的 _deleted 归档必须保留；仅清理该日期下普通文件/配置目录。
                for child in list(path.iterdir()):
                    if child == archive:
                        continue
                    try:
                        if child.is_dir():
                            shutil.rmtree(child, ignore_errors=False)
                        else:
                            child.unlink()
                        removed += 1
                    except OSError as e:
                        logging.getLogger("WebSocket").warning(
                            "清理过期日志项失败 %s: %s", child, e)
            else:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1

    # 2) 旧结构：非日期目录视为旧的用户名目录，直接删除
    legacy_files = ("Main.log", "System.log", "launcher.log", "backend.log",
                    "Xuan.log", "ocr_worker.stderr.log")
    for path in list(root.iterdir()):
        if path.is_dir():
            if is_day_name(path.name):
                continue
            # 旧用户名目录（含 <用户名>/<日期>/Xuan.log、screenshot）直接删
            if path.name == "__pycache__":
                shutil.rmtree(path, ignore_errors=True)
                legacy_removed += 1
                continue
            children = list(path.iterdir())
            is_legacy_user = (
                any(child.is_dir() and is_day_name(child.name)
                    for child in children)
                or any(child.name.startswith("Xuan.log")
                       or child.name == "screenshot"
                       for child in children)
            )
            if is_legacy_user:
                shutil.rmtree(path, ignore_errors=True)
                legacy_removed += 1
            continue
        if path.name.startswith(legacy_files):
            try:
                path.unlink()
                legacy_removed += 1
            except OSError:
                continue

    if removed or legacy_removed:
        logging.getLogger("WebSocket").info(
            "日志清理：过期日期目录 %d 个，旧结构 %d 项", removed, legacy_removed)


# CORS - 仅放行本地开发服务器（Vite dev server 直连场景）。
# v18 起 Qt UI 是唯一界面（后端只提供 API/WS，不再托管 SPA）；
# 旧实现的 `allow_origins=["*"] + allow_credentials=True` 会被 starlette 回显任意
# Origin（实测 cors.py: "if allow_all_origins and allow_credentials: allow_explicit_origin"），
# 等于"任何网站都能调用本地 127.0.0.1:4199 的写接口"（apply-update / 删配置 / 启停调度器 /
# os.startfile 打开日志目录），WebSocket 还完全不受 CORS 约束。这里改为显式白名单。
_DEV_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:4199",
    "http://127.0.0.1:4199",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_DEV_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

# 注册路由（导入失败的模块自动跳过，保证其余接口可用）
for _mod_name, _prefix, _tag in _API_ROUTERS_SPEC:
    _mod = _API_MODULES.get(_mod_name)
    if _mod is not None and getattr(_mod, "router", None) is not None:
        app.include_router(_mod.router, prefix=_prefix, tags=[_tag])
    elif _mod is not None:
        logging.getLogger("WebSocket").warning("模块 %s 导入成功但缺少 router，跳过注册", _mod_name)

# 注：v0.18 起 Qt 是唯一界面，后端不再托管前端静态文件 / SPA 回退中间件


def _client_version() -> str:
    try:
        from backend.core.version_info import read_client_version
        return read_client_version()
    except Exception:
        return ""


def _ready_payload() -> dict:
    """就绪快照：DB 可读 + 关键 API 模块齐全（C2 readiness）。"""
    failed = _module_registry.failed_modules()
    db_ok = False
    try:
        from backend.tools.resource_db import ResourceDBManager
        inst = ResourceDBManager._instance
        engine = getattr(inst, "engine", None)
        if engine is not None:
            from sqlalchemy import text
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            db_ok = True
    except Exception:
        db_ok = False
    return {
        "status": "ok" if db_ok and not failed else "degraded",
        "version": _client_version(),
        "db_ok": db_ok,
        "failed_modules": failed,
    }


@app.get("/api/health", response_model=HealthResponse)
async def health_check():
    """健康检查（liveness）：进程活着即 ok；版本取 _version.py。"""
    return {
        "status": "ok",
        "version": _client_version(),
        "failed_modules": _module_registry.failed_modules(),
    }


@app.get("/api/ready", response_model=ReadyResponse)
async def readiness_check():
    """就绪检查：DB 可读 + 关键模块齐全；launcher 用它判断后端可服务。"""
    return _ready_payload()


def _shutdown_token_ok(token: str) -> bool:
    """校验 launcher 注入的临时关闭 token（仅 127.0.0.1 使用）。"""
    expected = os.environ.get("XUAN_SHUTDOWN_TOKEN", "")
    return bool(expected) and hmac.compare_digest(str(token or ""), expected)


def _request_graceful_exit() -> None:
    """请求 uvicorn 走正常退出（让 lifespan 清理段执行）。

    不在请求线程里直接 raise SystemExit：uvicorn 的 SIGINT 处理器会走
    shutdown 流程（停止接收请求 → 执行 lifespan 退出段）。测试可注入
    ``app.state.shutdown_callback`` 避免真的给测试进程发信号。
    """
    app.state.shutdown_requested = True
    callback = getattr(app.state, "shutdown_callback", None)
    if callable(callback):
        callback()
        return

    def _raise() -> None:
        try:
            signal.raise_signal(signal.SIGINT)
        except Exception as e:
            logging.getLogger("Shutdown").warning("请求优雅退出失败: %s", e)

    # 先让 HTTP 响应发出去，再发信号
    threading.Timer(0.2, _raise).start()


@app.post("/api/admin/shutdown")
async def admin_shutdown(request: Request, payload: dict | None = None):
    """launcher 专用优雅关闭端点（只接受本机 + 临时 token）。"""
    client_host = getattr(getattr(request, "client", None), "host", "")
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        raise StarletteHTTPException(status_code=403, detail="仅允许本机关闭")
    if not _shutdown_token_ok(str((payload or {}).get("token") or "")):
        raise StarletteHTTPException(status_code=403, detail="关闭令牌无效")
    _request_graceful_exit()
    return {"ok": True, "message": "正在优雅关闭"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend.main:app", host="127.0.0.1", port=4199, reload=True)
