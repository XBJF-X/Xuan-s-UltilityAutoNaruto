"""调度器管理 API 路由 - 延迟初始化，接入 WebSocket 状态推送"""
import asyncio
import logging
import time
from urllib.parse import quote
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from backend.services.config_service import shared_config_service as _config_service
from backend.services.scheduler.failure_persistence import (
    alert_entry_key,
    load_saved_alerts,
    remove_saved_alert,
)
from backend.services.scheduler_manager import configure_scheduler_manager
# 阶段 3.4：版本工具的唯一实现在 core/version_info（不再经由 api.utils 中转）
from backend.core.version_info import (
    read_client_version as _read_local_version,
    read_min_release_tag as _read_min_release_tag,
    version_gt as _version_gt,
)
from backend.api.schemas import OkResponse, SchedulerStatus, TaskRuntimeItem

router = APIRouter()
# 实例字典与生命周期由 services/scheduler_manager.py 唯一持有；
# API 层不再保存 _schedulers，也不再承担构造去重/停机编排。

# precheck 结果 TTL 缓存（秒）：避免短时间内重复启动触发多次 adb 查询。
# 只缓存**通过**的结果：失败结果若也缓存，用户在 5s 内重试会直接复用旧错误
# （"再点一次启动还是失败"），把一次瞬态失败放大成连续失败。
_PRECHECK_TTL = 5.0
_precheck_cache: dict[str, tuple[float, dict]] = {}

# 预检里等待 adb 就绪的时长（秒）。冷启动实测 3.0~5.5s：给 5s 让常见情况直接判定成功；
# 即使超时也**不再拦截启动**——"设备列表完全为空"是瞬态（adb 刚起来还没扫到模拟器），
# 交给 start() 的等待/重试与 MiniTouch 自己的等待兜底。
_PRECHECK_ADB_TIMEOUT = 5.0

# 存储主循环事件循环引用（用于后台线程安全地推送异步事件）。
# 由 lifespan 在启动时显式注入（`bind_main_loop`）：把阻塞端点挪到线程池后，
# `asyncio.get_event_loop()` 在工作线程会抛 RuntimeError，必须走注入的 loop。
_main_loop: asyncio.AbstractEventLoop | None = None

_logger = logging.getLogger("SchedulerAPI")

# 优雅停机预算（秒）：程序退出时等待各调度器停止并收尾的总时长
SHUTDOWN_TIMEOUT = 5.0


def bind_main_loop(loop: asyncio.AbstractEventLoop) -> None:
    """由 lifespan 注入主事件循环（后台线程推送状态的前提）"""
    global _main_loop
    _main_loop = loop
    _logger.debug("调度器事件循环已注入")


def _get_main_loop_or_none() -> asyncio.AbstractEventLoop | None:
    """取主事件循环；取不到返回 None（调用方丢弃该次推送，不抛异常）。

    正常路径由 lifespan 注入；`asyncio.get_running_loop()` 兜底覆盖"在事件循环线程内
    首次调用"的场景（旧实现在任意线程调 `get_event_loop()`，3.12 下工作线程会抛
    RuntimeError 并丢掉状态推送）。
    """
    global _main_loop
    if _main_loop is not None and not _main_loop.is_closed():
        return _main_loop
    try:
        _main_loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    return _main_loop


def peek_scheduler(config_id: str):
    """只读获取已创建的调度器实例（**不创建**，无副作用）。

    GET /status、GET /tasks 曾走 `_get_scheduler()`：一次「读状态」就会实例化
    SchedulerService（挂 logger handler、进注册表、构造 planner/executor），而
    Dashboard 5s 轮询会让每个被看过的配置常驻对象；销毁只在删配置时发生。
    """
    return scheduler_manager.peek(config_id)


def _get_scheduler(config_id: str):
    """取（必要时创建）指定配置的调度器实例 —— 仅限有副作用的写/启动路径调用。

    实例的"取或建"由 `services/scheduler_manager.py` 的 per-config 锁保证：
    同一配置并发只会构造一个实例，不同配置并行构造。
    """
    return scheduler_manager.ensure(config_id)


def _build_scheduler(config_id: str):
    """真正构造 SchedulerService（只由注册表在缺实例时调用）。"""
    from backend.services.scheduler_service import SchedulerService
    from backend.api.ws import manager

    cfg = _config_service.get_config(config_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="配置不存在")
    # 注意：不再在此构建 SceneGraph（解码全部元素图，秒级）。
    # SceneGraph 延迟到调度器 start() 时构建，且为全局共享单例（跨配置复用）。

    # 状态变更回调：通过 WebSocket 推送（线程安全版）
    async def on_status_change(status: dict):
        status["config_id"] = config_id
        await manager.broadcast_status(status)

    async def on_task_state_change(task_data: dict):
        task_data["config_id"] = config_id
        await manager.broadcast_task_state(task_data)

    async def on_snapshot(snapshot: dict):
        msg = dict(snapshot)
        msg["config_id"] = config_id
        await manager.broadcast_snapshot(msg)

    async def on_screenshot_limit(payload: dict):
        """本次运行截图数超过每日上限 → 提醒前端弹窗（提示关闭截图开关）。

        走 v1 信封 + legacy 双写：旧前端按未知 type 安全忽略，新前端展示不可自动关闭的弹窗。
        """
        data = dict(payload)
        data["config_id"] = config_id
        await manager.broadcast_dual(
            {"type": "screenshot_limit", "data": data},
            "screenshot.limit", data, config_id=config_id)

    def _submit(coro) -> None:
        """把状态推送投递到主事件循环（投递失败只告警，不影响任务执行）"""
        loop = _get_main_loop_or_none()
        if loop is None:
            _logger.warning("主事件循环未就绪，丢弃一次 WebSocket 状态推送")
            return
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError as e:
            _logger.warning("投递 WebSocket 状态推送失败: %s", e)

    def sync_on_status(status: dict):
        _submit(on_status_change(status))

    def sync_on_task(task_data: dict):
        _submit(on_task_state_change(task_data))

    def sync_on_snapshot(snapshot: dict):
        _submit(on_snapshot(snapshot))

    def sync_on_screenshot_limit(payload: dict):
        _submit(on_screenshot_limit(payload))

    return SchedulerService(
        cfg,
        on_status_change=sync_on_status,
        on_task_state_change=sync_on_task,
        on_snapshot=sync_on_snapshot,
        on_screenshot_limit=sync_on_screenshot_limit,
    )


# 进程级 Manager：实例字典唯一 owner，API 只做薄适配。
scheduler_manager = configure_scheduler_manager(_build_scheduler)

# 全局运行结束协调器：只依赖 Manager，事件触发 + 全量实时快照。
from backend.services.run_finished_coordinator import RunFinishedCoordinator  # noqa: E402


def _request_global_exit(reason: str) -> None:
    """全局退出：写 Manager 状态并让现有 UI 快照能读到（不再由单个配置决定）。"""
    scheduler_manager.request_program_exit(reason)
    for _cid, sched in scheduler_manager.items():
        push = getattr(sched, "_push_snapshot", None)
        if callable(push):
            try:
                push()
            except Exception:
                _logger.debug("推送全局退出快照失败（忽略）", exc_info=True)


run_finished_coordinator = RunFinishedCoordinator(
    scheduler_manager, exit_fn=_request_global_exit)


def destroy_scheduler(config_id: str):
    """停止并销毁指定配置的调度器实例（删除配置时调用）。"""
    return scheduler_manager.destroy(config_id)


def shutdown_all_schedulers(timeout: float = None) -> list[str]:
    """停止全部调度器实例（程序退出路径），返回未能正常收尾的 config_id 列表。"""
    if timeout is None:
        from backend.services.scheduler_manager import SHUTDOWN_TIMEOUT
        timeout = SHUTDOWN_TIMEOUT
    return scheduler_manager.shutdown_all("程序退出", timeout=timeout)


def _precheck_serial(cfg) -> tuple[list[str], list[str]]:
    """串口预检：已配置 / 格式 / 是否被其他运行中的调度器占用 / adb 设备在线。"""
    errors: list[str] = []
    warnings: list[str] = []

    serial = str(cfg.get_config("串口", "") or "").strip().replace("：", ":")
    # 先解析"配置实例 → 真实 adb 串口"。必须阻止串口归属冲突：
    # 例如配置要求雷电实例 1（5556），但 5556 实际属于 MuMu 实例 1；
    # 仅凭 adb devices 里存在 5556 就启动，控制信号会打到另一台模拟器。
    # 自动模式（雷电/MuMu 串口留空）也必须先解析出串口，再做格式校验。
    try:
        from backend.core.emulator_ports import resolve_target

        target = resolve_target(cfg)
        if target.conflict:
            errors.append(target.conflict)
            return errors, warnings
        if target.note:
            warnings.append(target.note)
        if target.actual_serial:
            serial = target.actual_serial
        elif not serial and getattr(target, "family", "") in ("ld", "mumu"):
            errors.append(target.note or "未能解析目标模拟器串口")
            return errors, warnings
    except Exception as e:
        _logger.debug(f"模拟器实例归属解析失败（继续按配置串口预检）: {e}")

    from backend.core.legacy.Control.adb_bootstrap import validate_serial_format
    format_ok, format_hint = validate_serial_format(serial)
    if not format_ok:
        errors.append(format_hint)
        return errors, warnings

    # 串口互斥不在预检里用“原始配置串口”重复比较：Manager 租约是唯一权威，
    # 且按解析后的 serial + ADB 别名集合判断（自动空白/端口漂移/手动别名都覆盖）。
    # 这里只做只读提示，真正启动时 SchedulerManager 还会原子复查一次。
    if errors:
        return errors, warnings

    # 端口占用检测（Todo：「雷电和 MuMu 同时运行、同一端口被占」）：
    # 纯诊断，不拦启动 —— 占用的可能是同家族的另一个实例，具体处置留给用户。
    try:
        from backend.services.port_inspector import check_port_conflict

        conflict = check_port_conflict(cfg, serial=serial)
        if conflict:
            warnings.append(conflict)
    except Exception as e:
        _logger.debug(f"端口占用检测失败（忽略）: {e}")

    # 设备在线检查：只消费 SerialAuthority 的强制刷新结果（L-01），不再 raw 比较。
    try:
        # 冷启动竞态：程序退出会 adb kill-server，下次首次查询时 adb server 刚启动、
        # 本机模拟器端口尚未扫描完，此时直接查询会把在线设备误报为"不在列表中"。
        # 这里短暂等待。**只有设备列表完全为空时才允许重启一次 server 强制重扫**：
        # 空列表说明当前没有任何实例连着 adb，重扫不会打断别人；列表非空却缺目标串口
        # 多半是串口填错/端口不对，重扫也没用，保持禁止（不影响其他运行中的配置）。
        try:
            from backend.core.legacy.Control.adb_bootstrap import ensure_adb_device
            ensure_adb_device(serial, _logger, timeout=_PRECHECK_ADB_TIMEOUT,
                              allow_rescan=False, allow_rescan_when_empty=True)
        except Exception as e:
            _logger.debug(f"adb 就绪等待失败（继续按当前设备列表判断）: {e}")
        from backend.core.serial_authority import get_serial_authority
        authority = get_serial_authority()
        authority.invalidate("adb", reason="调度器串口预检")
        try:
            checked = authority.resolve_target(cfg, force_adb=True)
        except Exception as e:
            _logger.debug(f"预检刷新串口权威失败（按当前目标继续）: {e}")
            checked = target if "target" in locals() else None
        if checked is not None and getattr(checked, "conflict", ""):
            errors.append(checked.conflict)
            return errors, warnings
        online_serial = ""
        checked_family = ""
        if checked is not None:
            checked_family = str(getattr(checked, "family", "") or "")
            if not checked_family:
                try:
                    from backend.core.emulator_ports import config_target_identity
                    checked_family = str(config_target_identity(cfg)[0] or "")
                except Exception:
                    checked_family = ""
            if getattr(checked, "adb_online", False) and not getattr(checked, "conflict", ""):
                online_serial = str(getattr(checked, "online_serial", "") or "")
            if getattr(checked, "actual_serial", ""):
                serial = str(checked.actual_serial)
            elif not serial:
                serial = str(checked.expected_serial or "")
        if not online_serial and serial:
            try:
                if authority.adb_device_states().get(serial) == "device":
                    online_serial = serial
            except Exception:
                pass
        if not online_serial:
            states = {}
            try:
                states = authority.adb_device_states()
            except Exception:
                states = {}
            from backend.core.legacy.Control.adb_bootstrap import describe_serial_problem
            msg = describe_serial_problem(serial, states)
            runtime = None
            try:
                runtime = authority.resolve_runtime(cfg, serial)
            except Exception as e:
                _logger.debug(f"预检运行时权威解析失败: {e}")
            if runtime is not None and getattr(runtime, "conflict", ""):
                errors.append(runtime.conflict)
                return errors, warnings
            shifted = (str(getattr(runtime, "serial", "") or "")
                       if runtime is not None and getattr(runtime, "changed", False) else "")
            if shifted and shifted != serial:
                note = str(getattr(runtime, "note", "") or "") or (
                    f"检测到在线串口 {shifted}（自动修正）")
                warnings.append(
                    f"{msg}；{note}，"
                    f"启动时会自动改用 {shifted}。建议把「助手设置-串口」改成它")
            elif not states:
                # adb 冷启动尚未扫到任何设备：**瞬态**，实测 3~5.5s 自愈。
                # 不能在这里拦截启动，否则就是"第一次点启动必失败、过一会再点就好"。
                # 交给 start() 的设备就绪等待（有界重试）处理。
                warnings.append(msg + "（adb 正在冷启动/扫描本机模拟器端口，调度器会自动等待就绪）")
            elif checked_family in ("mumu", "ld"):
                family_label = "MuMu" if checked_family == "mumu" else "雷电"
                warnings.append(
                    msg + f"（{family_label} 设备可能不会出现在 adb devices 中，将继续尝试连接）")
            else:
                errors.append(msg)
    except Exception as e:
        warnings.append(f"adb 设备列表查询失败（不影响本次连接尝试）: {e}")

    return errors, warnings


def _precheck_screenshot_path(cfg) -> list[str]:
    """截图路径环境预检：MuMu/LD 安装路径下关键文件存在性。

    候选清单/存在性判定统一走 backend/core/emulator_env.py（阶段 3 单点化，
    与 device.py 的 check-environment、validate.py 的 install-path 共用同一份知识）。
    """
    from backend.core.emulator_env import (
        LD_CONSOLE_NAME, LD_DLL_NAME, check_mumu_files, check_ld_files,
    )

    mode = cfg.get_config("截图模式", 2)
    errors: list[str] = []
    if mode == 3:  # MuMu
        base = str(cfg.get_config("MuMu安装路径", "") or "").strip()

        if not base:
            errors.append("未配置 MuMu 安装路径（截图模式为 MuMu 时需要，请在全局设置中配置）")
            return errors
        dll_ok, manager_ok = check_mumu_files(base)
        if not dll_ok:
            errors.append(base)
            errors.append("MuMu 安装路径下未找到 external_renderer_ipc.dll（截图动态库）")
        if not manager_ok:
            errors.append(base)
            errors.append("MuMu 安装路径下未找到 MuMuManager.exe")
    elif mode == 4:  # LD 雷电
        base = str(cfg.get_config("雷电安装路径", "") or "").strip()
        if not base:
            errors.append("未配置 雷电安装路径（截图模式为 LD 时需要，请在全局设置中配置）")
            return errors
        dll_ok, console_ok = check_ld_files(base)
        if not console_ok:
            errors.append(base)
            errors.append(f"雷电安装路径下未找到 {LD_CONSOLE_NAME}")
        if not dll_ok:
            errors.append(base)
            errors.append(f"雷电安装路径下未找到 {LD_DLL_NAME}")
    return errors


@router.post("/precheck/{config_id}")
def precheck_scheduler(config_id: str):
    """启动/键位配置前的快速预检：串口与 MuMu/LD 截图路径环境。

    目的：在进入耗时的设备连接前把常见参数问题暴露给用户，避免长时间阻塞界面。
    串口同一时刻只能被一个调度器连接（占用检查）。
    结果带 5s TTL 缓存（**只缓存通过的结果**，失败不缓存，便于用户立即重试）。

    只有"确定的参数问题"（串口格式/被占用/截图路径缺失/串口不在非空设备列表里）
    才进 ``errors`` 拦下启动；adb 冷启动导致的"设备列表为空"降级为警告，由
    ``start()`` 的设备就绪等待兜底——这是"第一次点启动必失败"的根因。

    同步路由：内部有 `ensure_adb_device()` 与 `adb devices` 子进程调用，
    不能跑在事件循环线程上。
    """
    now = time.monotonic()
    cached = _precheck_cache.get(config_id)
    if cached and now - cached[0] < _PRECHECK_TTL:
        return cached[1]

    cfg = _config_service.get_config(config_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="配置不存在")

    serial_errors, warnings = _precheck_serial(cfg)
    # 串口互斥预检：Manager 是唯一权威来源；这里只做 UX 提前提示，
    # 真正启动时 Manager.start_scheduler 还会原子复查一次。
    try:
        serial_text = str(cfg.get_config("串口", "") or "")
        try:
            from backend.core.emulator_ports import resolve_target

            target = resolve_target(cfg)
            if target.conflict:
                serial_errors.append(target.conflict)
            elif target.actual_serial:
                serial_text = target.actual_serial
        except Exception as e:
            warnings.append(f"模拟器实例归属解析失败（按配置串口检查）: {e}")
        conflict = scheduler_manager.check_serial_conflict(config_id, serial_text)
        if conflict is not None:
            serial_errors.append(conflict.as_detail())
    except Exception as e:
        warnings.append(f"串口占用检查失败（启动时仍会复查）: {e}")
    path_errors = _precheck_screenshot_path(cfg)
    errors = serial_errors + path_errors
    if errors:
        _logger.warning("调度器预检未通过（config_id=%s）: %s", config_id, errors)
    elif warnings:
        _logger.info("调度器预检有提示（config_id=%s）: %s", config_id, warnings)
    result = {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
    }
    if result["ok"]:
        _precheck_cache[config_id] = (now, result)
    else:
        # 失败结果不缓存（5s 内重点启动时不该复用旧错误）
        _precheck_cache.pop(config_id, None)
    return result


@router.post("/start/{config_id}", response_model=OkResponse)
async def start_scheduler(config_id: str):
    """启动调度器（**异步受理**，v0.18 M4）。

    旧实现是同步 `def` + `start_with_outcome()`：里面有 `_lazy_init` 建设备、
    `subprocess.run(timeout=15)` 的环境预检、adb 残留触点自检、SceneGraph 首次解码，
    正常也要 10~30 秒，客户端 15s 超时必然 Read timeout。

    现在只做**快速校验 + 受理**，真正的工作在后台 daemon 线程里跑，进度写进
    `SchedulerState` 的生命周期字段（`GET /status` 与 WS `scheduler.snapshot` 都能看到）。

    返回语义：
    - 202：已受理，``state="starting"``（前端据此进入"启动中"，不必等 HTTP 完成）；
    - 409：已在启动/运行中，或正在停止中（前端按 info 处理，不报错）；
    - 400：快速失败（版本被拦），``detail`` 带原因。
    """
    # 依赖库版本硬拦截：本 commit 需要的最旧依赖库 ReleaseTag（MIN_RELEASE_TAG）不满足时
    # 禁止启动调度器——热更新只替换代码、不携带依赖库（OCR 模型/DLL 等），若本地 _version.py
    # 低于所需版本，运行期可能因代码依赖新依赖库出现恶性 BUG，必须走 Release 完整安装包更新。
    local_version = _read_local_version()
    required_tag, required_version = _read_min_release_tag()
    if required_version and local_version and _version_gt(required_version, local_version):
        raise HTTPException(
            status_code=400,
            detail=(
                f"当前版本 {local_version} 低于本版本要求的最低版本 {required_tag}，"
                f"依赖库不完整，禁止启动调度器。请前往 Release 下载最新安装包更新。"
            ),
        )

    if scheduler_manager.global_action_pending:
        raise HTTPException(
            status_code=409,
            detail="正在执行全局结束动作（关闭程序/关机），已拒绝启动请求")
    # Manager 统一入口：先原子检查串口互斥，再启动；冲突时不进入设备初始化。
    outcome = scheduler_manager.start_scheduler(config_id)
    if outcome.ok:
        # 启动受理成功后失效预检缓存：下次启动应重新检查（例如换了串口/模拟器）
        _precheck_cache.pop(config_id, None)
        return JSONResponse(
            status_code=202,
            content={"ok": True, "accepted": True, "state": "starting"},
            headers={"Location": f"/api/scheduler/status/{quote(config_id, safe='')}"},
        )
    if outcome.already_running or outcome.code in ("already_stopping",):
        raise HTTPException(status_code=409, detail=outcome.detail or "调度器正在启动中，请稍候")
    from backend.services.scheduler_service import (
        START_CODE_SERIAL_CONFLICT, START_CODE_SERIAL_MISSING,
    )
    if outcome.code == START_CODE_SERIAL_CONFLICT:
        raise HTTPException(status_code=409, detail=outcome.detail)
    if outcome.code == START_CODE_SERIAL_MISSING:
        raise HTTPException(status_code=400, detail=outcome.detail)
    raise HTTPException(
        status_code=400,
        detail=outcome.detail or "启动失败，请检查设备连接")


@router.post("/stop/{config_id}", response_model=OkResponse)
async def stop_scheduler(config_id: str):
    """停止调度器（**异步受理**）：只置 ``running=False`` 并起后台线程释放设备。

    幂等语义：
    - 未运行 → 200 ``{"ok": true, "state": "stopped"}``（重复点停止不报错）；
    - 正在停止 → 202 ``{"state": "stopping"}``；
    - 受理成功 → 202 ``{"ok": true, "accepted": true, "state": "stopping"}``。
    """
    if peek_scheduler(config_id) is None:
        return {"ok": True, "state": "stopped"}
    outcome = scheduler_manager.stop_scheduler(config_id, "用户手动停止")
    if outcome is None or not outcome.ok:
        return {"ok": True, "state": "stopped"}
    return JSONResponse(
        status_code=202,
        content={"ok": True, "accepted": True, "state": "stopping"},
        headers={"Location": f"/api/scheduler/status/{quote(config_id, safe='')}"},
    )


@router.get("/status/{config_id}", response_model=SchedulerStatus)
async def get_scheduler_status(config_id: str):
    """调度器状态（只读，不创建调度器实例）"""
    sched = peek_scheduler(config_id)
    if sched is not None:
        return sched.get_status()
    cfg = _config_service.get_config(config_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="配置不存在")
    # 未创建调度器：返回与 SchedulerState.get_status() 同形状的"未运行"快照
    return {"status": "idle", "running": False, "task_count": 0,
            "mode": "once" if cfg.config_type == "临时" else "persistent",
            # v0.18 M4：生命周期字段保持一致（前端读不到也不会出错，但形状要统一）
            "starting": False, "start_phase": "", "start_message": "", "start_error": "",
            "stopping": False, "stop_phase": "", "stop_message": "", "stop_error": ""}


@router.get("/tasks/{config_id}", response_model=list[TaskRuntimeItem])
async def get_tasks(config_id: str):
    """任务状态快照（只读，不创建调度器实例）"""
    sched = peek_scheduler(config_id)
    if sched is None or not sched.running:
        return []
    return sched.get_tasks_status()


@router.post("/tasks/{config_id}/{task_name}/execute")
def execute_task(config_id: str, task_name: str, force: bool = False):
    """立即执行任务。

    - 默认受任务**自身排期窗口**约束：当前不在可执行窗口内（已过期/未开始）时不做任何
      改动，返回 `{ok: False, reason, window_state, schedule}` 供前端提示；
    - `force=True`：用户在二次确认弹窗中选择「忽略窗口强制执行」时传入。

    同步路由：可能触发一次 `scan()`（启动任务线程、写配置）与窗口探测（读 config）。
    任务预设模式（配置类型=临时）由队列顺序驱动，禁止立即执行单个任务（返回 400）。
    """
    existed = peek_scheduler(config_id)
    if existed is not None and getattr(existed, "run_once", False):
        raise HTTPException(
            status_code=400,
            detail="任务预设模式不支持立即执行单个任务；请使用首页/详情的“执行一次”按任务预设队列顺序执行")
    if existed is None:
        cfg = _config_service.get_config(config_id)
        if not cfg:
            raise HTTPException(status_code=404, detail="配置不存在")
        if cfg.config_type == "临时":
            raise HTTPException(
                status_code=400,
                detail="任务预设模式不支持立即执行单个任务；请使用首页/详情的“执行一次”按任务预设队列顺序执行")
    sched = _get_scheduler(config_id)
    return sched.execute_task_now(task_name, ignore_window=force)


@router.put("/tasks/{config_id}/{task_name}/activation", response_model=OkResponse)
def toggle_task_activation(config_id: str, task_name: str, state: bool):
    """切换任务启用状态（**「是否启用」的单一写端点**：持久化 + 运行中调度器同步）。

    阶段 5：改前这里走 `_get_scheduler()`（必要时创建 SchedulerService 实例），于是
    前端为了"调度器没运行时也能保存"又额外调了一次 `PUT /configs/{id}/task/{name}`——
    同一状态两个写入口，且点一下复选框就会常驻一个调度器对象（与 GET 端点当初的
    "读一次就建实例"是同类问题，见 `peek_scheduler` 的说明）。

    现在：**有实例** → 交给它同步队列与快照（它内部也会写配置）；**没有实例** → 只写配置，
    不创建实例。返回值 `synced` 标识是否走了运行中调度器同步。
    """
    sched = peek_scheduler(config_id)
    if sched is not None:
        if getattr(sched, "run_once", False):
            raise HTTPException(
                status_code=400,
                detail="任务预设模式由任务预设队列决定执行顺序与条目，不支持单独启用/禁用任务")
        sched.toggle_task_activation(task_name, state)
        return {"ok": True, "synced": True}
    cfg = _config_service.get_config(config_id)
    if not cfg:
        raise HTTPException(status_code=404, detail="配置不存在")
    if cfg.config_type == "临时":
        raise HTTPException(
            status_code=400,
            detail="任务预设模式由任务预设队列决定执行顺序与条目，不支持单独启用/禁用任务")
    old_enabled = None
    if callable(getattr(cfg, "get_task_base_config", None)):
        try:
            old_enabled = cfg.get_task_base_config(task_name, "是否启用", None)
        except Exception:
            old_enabled = None
    saved = cfg.set_task_base_config(task_name, "是否启用", state)
    if saved is False:
        raise HTTPException(status_code=500,
                            detail="保存任务启用状态失败，请检查配置写权限/磁盘")
    if state:
        # 离线重新启用任务：同步清除 Config 中该任务的历史错误条幅
        alerts = load_saved_alerts(cfg)
        if any(alert_entry_key(a) == task_name for a in alerts):
            if not remove_saved_alert(cfg, task_name):
                if old_enabled is not None:
                    try:
                        cfg.set_task_base_config(task_name, "是否启用", old_enabled)
                    except Exception:
                        pass
                raise HTTPException(
                    status_code=500,
                    detail="移除任务历史错误条幅写盘失败，条幅已保留，请重试")
    return {"ok": True, "synced": False}


# ============================================================
# v0.18：错误条幅（任务级 / 框架级）
# ============================================================
@router.get("/task-failures/{config_id}")
async def get_task_failures(config_id: str):
    """错误条幅列表（只读，不创建调度器实例）。

    条目 `scope="task"` 表示该任务出错（`active=true` 为本轮已关闭，需手动重新
    启用；`active=false` 为历史持久化条幅，只展示）；`scope="system"` 表示调度器
    已因框架级错误停止。调度器未运行/已停止时从 Config 的「任务错误记录」读取。
    """
    sched = peek_scheduler(config_id)
    if sched is not None:
        return {"ok": True, "alerts": sched.task_failures()}
    cfg = _config_service.get_config(config_id)
    if cfg is None:
        return {"ok": True, "alerts": []}
    return {"ok": True, "alerts": load_saved_alerts(cfg)}


@router.post("/task-failures/{config_id}/{key}/dismiss")
async def dismiss_task_failure(config_id: str, key: str):
    """关闭单条错误条幅（key = 任务名或 `system`）。

    只移除提示，不改变任务启用状态：任务级关闭仍需用户到任务配置里重新启用。
    调度器未运行/已停止时也支持关闭 Config 中持久化的历史条幅。
    """
    sched = peek_scheduler(config_id)
    if sched is not None:
        return sched.dismiss_task_failure(key)
    cfg = _config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    before = load_saved_alerts(cfg)
    if not any(alert_entry_key(a) == str(key or "").strip() for a in before):
        return {"ok": False, "alerts": before, "message": "错误条幅不存在"}
    removed = remove_saved_alert(cfg, key)
    if not removed:
        raise HTTPException(
            status_code=500,
            detail="移除历史错误条幅写盘失败，条幅已保留，请重试")
    return {"ok": True, "alerts": load_saved_alerts(cfg)}
