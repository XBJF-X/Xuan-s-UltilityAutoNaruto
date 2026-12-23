"""设备相关 API 路由：截图、串口列表等"""
import base64
import logging
import subprocess
import threading
import time

import xuan_process as xp

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from backend.services.config_service import shared_config_service as config_service
from backend.api.schemas import (
    AdbRestartResponse,
    SerialListResponse,
    StaleContactsResponse,
)
from backend.runtime.adb_env import ensure_bundled_adb
from backend.services.schedule_store import ScheduleStoreError
from backend.services.start_schedule import start_schedule
from backend.services.task_scheduler import TaskSchedulerError

# 本模块是 adb 查询的公共入口：导入即固定为依赖库自带的 adb，避免与用户
# 本机 adb 争用同一个 adb server。
ensure_bundled_adb()

router = APIRouter()
logger = logging.getLogger("DeviceAPI")


def _capture_frame(config_id: str, cfg=None):
    """获取模拟器截图帧：优先复用调度器的 device，未启动时新建 ScreenManager"""
    if cfg is None:
        cfg = config_service.get_config(config_id)
        if cfg is None:
            return None
    frame = None
    scheduler_active = False
    try:
        # 若调度器已启动/正在启动，直接复用其 device 截图，避免重复建立截图/控制连接。
        # 2026-12-09 现场：预约启动时调度器正在初始化，卡片预览/缩略图轮询走这里
        # 创建临时 Device（含 ControlManager→MiniTouch），临时实例的 release 会把调度器
        # 刚建好的设备端 minitouch 杀掉，随后就是 10053 + “MiniTouch 重建失败”。
        # 因此**启动中/停止中/运行中一律不允许创建临时设备**：取不到帧就返回 None，
        # 让预览下一拍再试；设备实例必须由调度器独享。
        from backend.services.scheduler_manager import get_scheduler_manager
        sched = get_scheduler_manager().peek(config_id)
        if sched is not None:
            try:
                status = sched.get_status()
            except Exception:
                status = {}
            scheduler_active = bool(
                status.get("running") or status.get("starting") or status.get("stopping")
                or getattr(sched, "running", False))
            device = getattr(sched, "device", None)
            if device is not None:
                try:
                    frame = device.screen_cap()
                except Exception as e:
                    logger.debug("从调度器取截图失败(%s): %s", config_id, e)
        if scheduler_active and frame is None:
            return None
        if frame is None:
            # 一键启动/预约启动链路正在拉起模拟器/火影时，同样禁止临时设备：
            # 此时调度器可能还没创建，但马上会启动并需要独占 MiniTouch。
            try:
                launch = _launch_snapshot(config_id)
                if str(launch.get("phase") or "") in ("starting", "emulator", "adb", "game"):
                    return None
            except Exception:
                pass
    except Exception as e:
        logger.debug("调度器截图路径异常（按无帧处理）: %s", e)
        frame = None

    # 无调度器或调度器已完全停止时，才允许临时实例化 Device 取出截图。
    # Device 会同时创建 ControlManager 与 ScreenManager，部分截图模式（如
    # MuMu/LD/ADB）依赖 ControlManager 建立连接并保证初始化，单独创建
    # ScreenManager 会导致 screencap() 返回 None，进而让接口报 500。
    # 使用 backend.core.legacy.Device（已剥离 V1 utils/Base 依赖），
    # 与 scheduler_service._lazy_init 的实例化方式保持一致。
    if frame is None and not scheduler_active:
        from backend.core.legacy.Device import Device

        target = None
        if hasattr(cfg, "get_config"):
            try:
                target = _resolved_target(cfg)
            except Exception as e:
                logger.debug("预览串口快照解析失败（由 Device 兜底）: %s", e)
        device = None
        try:
            # Device 类型标注指向 legacy Config，但实际仅使用 get_config 等
            # backend Config 同样具备的方法；scheduler_service 亦以相同方式
            # （backend Config 实例化 Device）工作，运行时兼容。
            # 预览同样透传启动边界同款 TargetSnapshot，避免自动空串在 MiniTouch
            # 首次校验被误拒绝。
            device = Device(cfg, logger, target=target)  # type: ignore[arg-type]
            sm = getattr(device, "screen_manager", None)
            if sm is not None:
                frame = sm.screencap()
        finally:
            # 释放临时设备持有的截图/控制连接资源
            if device is not None:
                for m in (getattr(device, "screen_manager", None),
                          getattr(device, "control_manager", None)):
                    release = getattr(m, "release", None)
                    if callable(release):
                        try:
                            release()
                        except Exception:
                            pass
    return frame


#: adb server 冷启动/多开模拟器扫描需要时间：刚启动时第一批 devices 可能只包含
#: 部分实例，其余在 0.5~3s 内陆续从 offline 变为 device。这里等待列表稳定后再返回，
#: 避免"模拟器明明启动了，串口列表却少几个"。
_ADB_SERIAL_WAIT_SECONDS = 3.0
_ADB_SERIAL_POLL_SECONDS = 0.25
#: 全部设备都 device 后还要稳定观察多久，避免 adb server 刚启动时"先返回 2 个、
#: 其余实例随后才被发现"的中间态被当成最终列表。
_ADB_SERIAL_SETTLE_SECONDS = 1.0


def _wait_adb_serials(fetch_states, wait_seconds: float,
                      poll_seconds: float,
                      settle_seconds: float = _ADB_SERIAL_SETTLE_SECONDS
                      ) -> list[str]:
    """等待 adb 设备状态稳定并返回在线 serials（实现已收口到 SerialAuthority）。

    ``fetch_states`` 必须返回 ``[(serial, state), ...]``；保留本函数作为兼容入口，
    供旧测试/调用方注入 fetch_states 使用稳定等待算法。
    """
    from backend.core.serial_authority import wait_adb_serials_stable

    return wait_adb_serials_stable(
        fetch_states, wait_seconds, poll_seconds, settle_seconds)


def _serial_authority():
    from backend.core.serial_authority import get_serial_authority

    return get_serial_authority()


def _invalidate_authority(reason: str) -> None:
    """模拟器启停/ADB 重置后让串口事实缓存失效；失败只记 debug，不影响主流程。"""
    try:
        _serial_authority().invalidate("all", reason=reason)
    except Exception as e:
        logger.debug("串口权威缓存失效失败（忽略）: %s", e)




def get_adb_serials(wait_seconds: float = _ADB_SERIAL_WAIT_SECONDS) -> list[str]:
    """获取已连接的 ADB 设备序列号列表（统一走 SerialAuthority 列举）。

    不能只查一次：adb server 冷启动时先返回部分实例，剩余 LD/MuMu 实例
    0.5~3s 后才上线；权威类负责稳定等待与 adb 列举实现。
    """
    try:
        return _serial_authority().list_adb_serials(
            wait_seconds=wait_seconds,
            poll_seconds=_ADB_SERIAL_POLL_SECONDS,
            settle_seconds=_ADB_SERIAL_SETTLE_SECONDS)
    except Exception as e:
        logger.exception(f"获取ADB设备列表时发生未知错误: {e}")
        return []


def restart_adb_server():
    """重启 ADB 服务（用户显式操作；受 AdbSupervisor 串行化，避免并发重置）。"""
    try:
        from backend.core.legacy.Control.adb_supervisor import get_adb_supervisor

        ok = get_adb_supervisor().reset_server(
            force=True, reason="API /api/device 重启 ADB 服务", logger=logger)
        _invalidate_authority("API /api/device 重启 ADB 服务")
        return ok
    except Exception as e:
        logger.exception(f"重启ADB服务失败: {e}")
        return False


def _frame_to_png_base64(frame) -> str:
    """将截图帧编码为 data URL base64 字符串"""
    import cv2

    ok, buf = cv2.imencode(".png", frame)
    if not ok:
        raise HTTPException(status_code=500, detail="截图编码失败")
    image_base64 = base64.b64encode(buf.tobytes()).decode("utf-8")
    return f"data:image/png;base64,{image_base64}"


@router.get("/{config_id}/screenshot")
def get_screenshot(config_id: str):
    """获取模拟器截图，返回 base64 PNG 图片数据（供键位配置使用）

    同步路由：`_capture_frame` 走 adb/模拟器截图（数百 ms~数秒）再 base64 编码，
    不能跑在事件循环线程上（会冻结 WS 日志推送与其它接口）。
    """
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")

    try:
        frame = _capture_frame(config_id, cfg)
        if frame is None:
            raise HTTPException(status_code=500, detail="截图失败，请检查模拟器连接与截图模式设置")
        return {"image": _frame_to_png_base64(frame)}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("截图失败")
        raise HTTPException(status_code=500, detail=f"截图失败: {e}")


@router.post("/{config_id}/save-screenshot")
def save_screenshot(config_id: str):
    """截图并保存到 log/<日期>/<config_id>/screenshot/用户截图/<时间戳>.png（同步路由）"""
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    # 日志要落在**该配置的频道**（cfg.logger → SchedulerService_Config_x），
    # 否则用模块 logger(`DeviceAPI`) 会跑到主程序日志面板去（用户反馈）。
    cfg_logger = getattr(cfg, "logger", None) or logger

    try:
        frame = _capture_frame(config_id, cfg)
        if frame is None:
            raise HTTPException(status_code=500, detail="截图失败，请检查模拟器连接与截图模式设置")

        from datetime import datetime
        import os

        from backend.runtime.log_paths import screenshot_root, user_screenshot_dir
        now = datetime.now()
        date = now.strftime("%Y-%m-%d")
        ts = now.strftime("%Y%m%d_%H%M%S_%f")[:-3]
        save_dir = str(user_screenshot_dir(config_id, date))
        os.makedirs(save_dir, exist_ok=True)
        filepath = os.path.join(save_dir, f"{ts}.png")
        import cv2

        ok, buf = cv2.imencode(".png", frame)
        if not ok:
            raise HTTPException(status_code=500, detail="截图编码失败")
        buf.tofile(filepath)
        # 手动截图与自动/错误截图共用同一当日配额根，计入上限并可被清理。
        try:
            from backend.services.screenshot_quota import get_daily_limit, get_shared_quota
            quota_root = str(screenshot_root(config_id, date))
            get_shared_quota(quota_root, cfg_logger).prune(filepath, get_daily_limit())
        except Exception as quota_error:
            cfg_logger.warning(
                f"截图配额处理失败（截图已保存）: {type(quota_error).__name__}: {quota_error}")
        cfg_logger.info(f"保存截图为 {filepath}")
        return {"ok": True, "path": filepath}
    except HTTPException as e:
        cfg_logger.warning(f"截图未保存：{e.detail}")
        raise
    except Exception as e:
        cfg_logger.exception("截图保存失败")
        raise HTTPException(status_code=500, detail=f"截图保存失败: {e}")


@router.post("/{config_id}/check-environment")
def check_environment(config_id: str):
    """检测模拟器运行环境（截图路径文件 / 实例状态 / 分辨率16:9 / 后台保活）

    同步路由：内部有 `MuMuManager info -v` / `ldconsole list2` 子进程调用（timeout=15s）。
    """
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")

    result: dict = {
        "screenshot_mode": cfg.get_config("截图模式", 2),
        "path_ok": False,
        "missing_files": [],
        "instance_ok": False,
        "running": False,
        "resolution_ok": False,
        "resolution": [],
        "is_16_9": None,
    }

    mode = result["screenshot_mode"]
    if mode == 3:  # MuMu
        from backend.core.emulator_env import (
            check_mumu_files, find_mumu_manager,
            probe_mumu_instance,
        )
        base = cfg.get_config("MuMu安装路径", "")
        index = cfg.get_config("MuMu实例索引", 0)
        # 候选路径/探测解析统一由 core/emulator_env.py 提供（阶段 3 单点化）
        dll_ok, manager_ok = check_mumu_files(base)
        manager = find_mumu_manager(base)
        missing = [] if base else ["（未配置安装路径）"]
        if base and not dll_ok:
            missing.append("external_renderer_ipc.dll（MuMu 动态库，安装根目录/shell/nx_device/nx_main 下）")
        if base and not manager_ok:
            missing.append("MuMuManager.exe（安装根目录或 shell/、nx_main/ 下）")
        result["path_ok"] = not missing
        result["missing_files"] = missing
        if manager is not None:
            info = probe_mumu_instance(manager, index)
            if info is not None:
                result["instance_ok"] = info.running
                if info.resolution:
                    result["resolution"] = list(info.resolution)
                    result["is_16_9"] = info.is_16_9
                    result["resolution_ok"] = bool(info.is_16_9)
        result["keep_alive_hint"] = (
            "MuMu：无直接后台保活命令，建议在 MuMu 多开器设置中开启"
            "『关闭游戏后保持后台运行』；运行中实例 info -v 输出 state=Running。"
        )
    elif mode == 4:  # LD 雷电
        from backend.core.emulator_env import (
            LD_REQUIRED_FILES, find_ld_console, missing_files, probe_ld_instances,
        )
        base = cfg.get_config("雷电安装路径", "")
        index = cfg.get_config("雷电实例索引", 0)
        missing = missing_files(base, LD_REQUIRED_FILES) if base else ["（未配置安装路径）"]
        result["path_ok"] = not missing
        result["missing_files"] = missing
        console = find_ld_console(base)
        if console is not None:
            instance = probe_ld_instances(console).get(index)
            if instance is not None:
                result["instance_ok"] = True
                result["running"] = instance.running
                if instance.resolution:
                    result["resolution"] = list(instance.resolution)
                    result["is_16_9"] = instance.is_16_9
                    result["resolution_ok"] = bool(instance.is_16_9)
        result["keep_alive_hint"] = (
            "雷电：ldconsole list2 第5列(sysboot) 为 1 表示实例运行中（含后台保活）；"
            "若需确认『后台保活』设置，请打开雷电多开器 → 设置 → 其他 → 勾选『关闭模拟器(后台)时保持运行』。"
        )
    else:
        result["path_ok"] = True
        result["missing_files"] = []
        result["instance_ok"] = True
        result["keep_alive_hint"] = "当前截图模式无需检测安装路径与后台保活。"

    return result


@router.get("/{config_id}/emulator-target")
def get_emulator_target(config_id: str):
    """返回配置对应的模拟器身份解析结果（配置页显示自动串口/冲突用）。

    只读、不启动模拟器；工具不可用时返回弱校验结果。
    """
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    target = _resolved_target(cfg)
    from backend.core.serial_authority import target_snapshot_dict

    data = target_snapshot_dict(target)
    # 兼容旧字段名（instance_index 对外沿用）；serial_source/running_source/
    # observed_at/snapshot_id/aliases 供配置页展示“实际监听 → ADB 在线”。
    data["instance_index"] = data.get("instance_index", getattr(target, "index", 0))
    return data


@router.get("/{config_id}/runtime-state")
def get_runtime_state(config_id: str):
    """模拟器/游戏当前是否已经在跑（首页与详情启动入口共用的权威校验）。

    串口由 SerialAuthority 根据目标实例进程的实际监听端口确认：
    * ``instance_running`` = 已确认的进程监听端口绑定；
    * ``emulator`` = 该实际串口或其同设备在线别名在 ADB 为 ``device``；
    * 在线时仅用快照的 ``online_serial`` 执行一次 ``pidof com.tencent.KiHan``。

    同步路由：内含 adb 子进程调用，不能跑在事件循环线程上。任何一步失败只影响
    对应字段（不会 500），前端统一在点击启动时消耗本次新鲜结果。
    """
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    try:
        target = _resolved_target(cfg)
        if (target is not None and not getattr(target, "conflict", "")
                and getattr(target, "running", False)
                and not getattr(target, "adb_online", False)):
            reconnected = _try_connect_offline_target(
                cfg, target, context=f"runtime-state/{config_id}")
            if reconnected is not None:
                target = reconnected
    except Exception as e:
        logger.debug("运行状态快照解析失败（按未就绪返回）: %s", e)
        target = None

    configured = str(getattr(target, "configured_serial", "") or "") \
        if target is not None else _config_serial(cfg)
    conflict = str(getattr(target, "conflict", "") or "") if target is not None else ""
    family = str(getattr(target, "family", "") or "") if target is not None else ""
    instance_index = int(getattr(target, "index", 0) or 0) if target is not None else 0
    verified = bool(getattr(target, "verified", False)) if target is not None else False
    instance_running = bool(getattr(target, "running", False)) if target is not None else False
    serial_source = str(getattr(target, "serial_source", "") or "") if target is not None else ""
    running_source = str(getattr(target, "running_source", "") or "") if target is not None else ""
    actual = str(getattr(target, "actual_serial", "") or "") if target is not None else ""
    online = ""
    if target is not None and not conflict and getattr(target, "adb_online", False):
        online = str(getattr(target, "online_serial", "") or "")
    emulator = bool(online)
    serial = online or actual
    game = False
    detail = ""
    if conflict:
        detail = conflict
        logger.warning("运行状态门禁：%s", conflict)
    elif target is None:
        detail = "模拟器状态解析失败，请稍后重试"
    elif not emulator:
        if instance_running:
            detail = (f"模拟器实例在运行（实际监听串口 {actual}），"
                      "尚未在 ADB 在线（等待连接/授权）")
        elif family in ("ld", "mumu"):
            target_note = str(getattr(target, "note", "") or "") if target is not None else ""
            detail = target_note or "尚未发现目标实例的进程 ADB 监听端口（实例未运行或正在启动）"
        elif serial:
            detail = f"模拟器未就绪（adb 里没有在线串口 {serial}）"
        else:
            detail = (str(getattr(target, "note", "") or "") if target is not None
                      else "") or "未配置可用串口"
    from backend.runtime.adb_env import build_adb_command

    def _adb(*args) -> tuple[bool, str]:
        cmd = build_adb_command(*args)
        if not cmd:
            return False, "adb 不可用"
        try:
            if online:
                cmd = [cmd[0], "-s", online, *cmd[1:]]
            done = xp.run_hidden(cmd, capture_output=True, text=True, timeout=8,
                                  encoding="utf-8", errors="ignore")
        except subprocess.TimeoutExpired:
            return False, "adb 无响应"
        except Exception as e:                       # adb 缺失/权限问题等
            return False, f"adb 调用失败: {e}"
        return done.returncode == 0, (done.stdout or "")

    if emulator:
        ok, out = _adb("shell", "pidof", "com.tencent.KiHan")
        game = bool(ok and str(out).strip())
    return {
        "emulator": emulator,
        "game": game,
        "serial": serial,
        "detail": detail,
        "family": family,
        "instance_index": instance_index,
        "verified": verified,
        "conflict": conflict,
        "serial_source": serial_source,
        "running_source": running_source,
        "configured_serial": configured,
        "online_serial": online,
        "adb_online": emulator,
        "instance_running": instance_running,
    }


@router.get("/{config_id}/serial-list", response_model=SerialListResponse)
def get_serial_list(config_id: str):
    """获取已连接的 ADB 设备串口列表（同步路由：adb 子进程调用）"""
    serials = get_adb_serials()
    return {"serials": serials}


@router.post("/{config_id}/adb-restart", response_model=AdbRestartResponse)
def restart_adb(config_id: str):
    """重启 ADB 服务并重新枚举设备（同步路由：重启 adb server 秒级阻塞）"""
    ok = restart_adb_server()
    serials = get_adb_serials()
    return {"ok": ok, "serials": serials}


@router.post("/{config_id}/clean-stale-contacts", response_model=StaleContactsResponse)
def clean_stale_contacts(config_id: str):
    """清理设备端残留触点（粘滞多点触摸）。

    连点过程中设备端 minitouch 进程若在「触点仍按下」时被终止（例如用户触摸屏幕
    后模拟器杀服务、或连点刷新时先杀进程后抬起），evdev 的 MT slot 不会自动抬起，
    之后任何一次点击都会把残留坐标一并上报——表现为「点一下屏幕就同时触发所有
    预设连点坐标」，且重启前一直存在。本接口用裸 evdev 抬起序列清除，无需重启
    模拟器（V0.17.46 起调度器启停也会自动做这件事）。
    """
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")

    target = _resolved_target(cfg)
    if target.conflict:
        raise HTTPException(status_code=409, detail=target.conflict)
    serial = target.usable_serial
    if not serial:
        detail = target.note or "尚未确认目标实例的实际监听串口，无法清理残留触点"
        raise HTTPException(status_code=400, detail=detail)

    from backend.core.legacy.Control import touch_residue

    before = touch_residue.detect_touch_state(serial, logger=logger, config=cfg)
    cleaned = touch_residue.clean_stale_contacts(
        serial, logger=logger, reason="用户手动清理残留触点", config=cfg)
    after = touch_residue.detect_touch_state(serial, logger=logger, config=cfg)

    if not cleaned:
        raise HTTPException(
            status_code=500,
            detail="清理失败：请确认模拟器已启动且 adb 连接正常（可先点「重启 Adb」）")

    return {
        "ok": True,
        "serial": serial,
        "had_stale": bool(before.get("active")),
        "before": before,
        "after": after,
    }


# ================================================================
# 卡片墙（多实例总览）：缩略图 / 模拟器启停 / 启动火影 / 一键启动链
# ================================================================
# 设计（docs/ui-qt-full-rewrite-plan.md §2.3 / §3）：
# * 缩略图**复用识别帧**，只有 UI 在看时才编码（frame_cache 的 demand + 节流）；
# * 模拟器启停直接复用 Device.start_emulator / stop_emulator（LD/MuMu 控制台命令已实现）；
# * 一键启动链在后台线程跑，前端轮询 status（不阻塞 HTTP、也不占用事件循环）。

LAUNCH_WAIT_DEVICE_SECONDS = 45.0
_LAUNCH_LOCK = threading.RLock()
_LAUNCH_STATE: dict[str, dict] = {}
_LAUNCH_THREADS: dict[str, threading.Thread] = {}
_LAUNCH_CANCEL: dict[str, threading.Event] = {}
_ACTIVE_LAUNCH_PHASES = ("starting", "emulator", "adb", "game")


def _launch_cancel_event(config_id: str) -> threading.Event | None:
    with _LAUNCH_LOCK:
        return _LAUNCH_CANCEL.get(str(config_id or ""))


def _launch_cancelled(config_id: str) -> bool:
    event = _launch_cancel_event(config_id)
    return bool(event is not None and event.is_set())


class _SingleFlight:
    """同一 key 同时只允许一个"取画面"在飞（慢截图不能把请求堆起来）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._busy: set[str] = set()

    def acquire(self, key: str) -> bool:
        with self._lock:
            if key in self._busy:
                return False
            self._busy.add(key)
            return True

    def release(self, key: str) -> None:
        with self._lock:
            self._busy.discard(key)

    def busy(self) -> set[str]:
        with self._lock:
            return set(self._busy)


_thumb_flight = _SingleFlight()


@router.get("/{config_id}/thumbnail")
def get_thumbnail(config_id: str):
    """320 宽 JPEG 缩略图（卡片墙的实时画面，≈20KB/帧）。

    刻意**不复用** ``/{config_id}/screenshot``：那个返回 1600×900 的 base64 PNG
    （1~3MB + base64 膨胀），一轮 6 张卡会把 UI 拖死。

    冷缓存时才会真的去截一帧（慢：要建 Device / 连模拟器），所以用 single-flight
    保证同一配置只有一个请求在飞——否则 1fps 的轮询会在模拟器卡的时候堆成雪崩。
    """
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")

    from backend.services.frame_cache import frame_cache

    frame_cache.request(config_id)      # 告诉识别循环"有人在看"
    data = frame_cache.get(config_id)
    if data is None:
        if not _thumb_flight.acquire(config_id):
            raise HTTPException(status_code=503, detail="正在取画面，请稍候")
        try:
            frame = _capture_frame(config_id, cfg)
            data = frame_cache.encode_now(config_id, frame) if frame is not None else None
        finally:
            _thumb_flight.release(config_id)
    if data is None:
        raise HTTPException(status_code=503,
                            detail="暂时拿不到画面（模拟器未连接或截图失败）")
    return Response(content=data, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store", "X-Xuan-Thumb": "1"})


def _emulator(config_id: str, target=None):
    """取该配置的模拟器控制器（只读安装路径/索引，不构造 Device）。"""
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    from backend.services.emulator_control import EmulatorController

    serial = str(getattr(target, "actual_serial", "") or "") if target is not None else ""
    return EmulatorController.from_config(cfg, serial=serial)


@router.post("/{config_id}/emulator/start")
def start_emulator(config_id: str):
    started = time.perf_counter()
    cfg = config_service.get_config(config_id)
    if cfg is None:
        _write_config_action_log(
            None, config_id, tag="device-action", label="启动模拟器失败",
            action="emulator.start", ok=False, step="preflight",
            message="配置不存在", started_monotonic=started)
        raise HTTPException(status_code=404, detail="配置不存在")
    target = _resolved_target(cfg)
    if target.conflict:
        _write_config_action_log(
            cfg, config_id, tag="device-action", label="启动模拟器失败",
            action="emulator.start", ok=False, step="preflight",
            message=target.conflict, started_monotonic=started)
        raise HTTPException(status_code=409, detail=target.conflict)
    controller = _emulator(config_id, target)
    if target.running:
        message = (f"{target.family_label} 实例 {target.index} 已在运行"
                   f"（串口 {target.actual_serial}）")
        _write_config_action_log(
            cfg, config_id, tag="device-action", label="启动模拟器完成",
            action="emulator.start", ok=True, step="emulator",
            message=message, started_monotonic=started)
        return {"ok": True, "action": "emulator.start", "message": message}
    ok, message = controller.start()
    if not ok:
        detail = f"启动模拟器失败：{message}"
        _write_config_action_log(
            cfg, config_id, tag="device-action", label="启动模拟器失败",
            action="emulator.start", ok=False, step="emulator",
            message=detail, started_monotonic=started)
        raise HTTPException(status_code=500, detail=detail)
    _invalidate_authority("API /emulator/start 启动模拟器")
    _write_config_action_log(
        cfg, config_id, tag="device-action", label="启动模拟器完成",
        action="emulator.start", ok=True, step="emulator",
        message=message, started_monotonic=started)
    return {"ok": True, "action": "emulator.start", "message": message,
            "actual_serial": target.actual_serial}


def _stop_scheduler_and_emulator_locked(manager, config_id: str, cfg, *,
                                        reason: str,
                                        invalidate_label: str) -> str:
    """调用方已持 manager.config_lock：先停止并收尾调度器，再关闭模拟器。"""
    stopped, error = manager.stop_instance_and_finalize(
        config_id, reason, timeout=20.0)
    if not stopped:
        raise HTTPException(
            status_code=500,
            detail=f"{reason}失败，已取消关闭模拟器：{error}")
    target = _resolved_target(cfg)
    if target.conflict:
        raise HTTPException(status_code=409, detail=target.conflict)
    # LD/MuMu 停止命令按“家族 + 实例索引”幂等执行（实例可能刚启动、监听端口
    # 尚未出现）；其他/手动模式无实例控制器时保持跳过。
    if (str(getattr(target, "family", "") or "") == "other"
            and not getattr(target, "adb_online", False)):
        _invalidate_authority(f"{invalidate_label}（调度器已停止）")
        return f"{target.family_label} 实例 {target.index} 当前未运行"
    ok, message = _emulator(config_id, target).stop()
    if not ok:
        raise HTTPException(status_code=500, detail=f"关闭模拟器失败：{message}")
    _invalidate_authority(invalidate_label)
    return message


@router.post("/{config_id}/emulator/stop")
def stop_emulator(config_id: str):
    """先停止并收尾该配置的调度器，再关闭模拟器（调度器依赖模拟器）。"""
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    from backend.services.scheduler_manager import get_scheduler_manager

    manager = get_scheduler_manager()
    # 与调度器启动共用配置锁：整个“先停调度器并收尾，再关模拟器”期间，
    # 该配置的新调度器启动不会插入；模拟器真正关闭后才释放锁。
    with manager.config_lock(config_id):
        message = _stop_scheduler_and_emulator_locked(
            manager, config_id, cfg,
            reason="关闭模拟器前停止调度器",
            invalidate_label="API /emulator/stop 关闭模拟器")
        return {"ok": True, "action": "emulator.stop",
                "scheduler_stopped": True, "message": message}


def _config_serial(cfg) -> str:
    return str(cfg.get_config("串口", "") or "").strip().replace("：", ":")


def _resolved_target(cfg):
    """配置 → 实际监听串口解析（仅真实歧义/配置不一致阻断）。"""
    from backend.core.emulator_ports import resolve_target

    return resolve_target(cfg)


def _target_adb_connect_candidates(target) -> list[str]:
    """只为已确认实际监听端口的目标推导安全的本地 ADB TCP 连接候选。

    端口来自该实例监听事实；仍防御性过滤属于其它实例真实监听端口的候选。
    MuMu 12 实例进程已监听但 adb server 尚未登记时，仅做幂等 connect，
    之后仍由 SerialAuthority 根据实际监听端口判定。
    """
    if (target is None or getattr(target, "conflict", "")
            or getattr(target, "adb_online", False)
            or not getattr(target, "running", False)):
        return []
    from backend.core.legacy.Control.adb_bootstrap import (
        adb_local_connect_candidates, serial_aliases,
    )

    binding = getattr(target, "binding", None)
    try:
        bound_port = int(getattr(binding, "port", 0) or 0) if binding is not None else 0
    except (TypeError, ValueError):
        bound_port = 0
    serial = str(getattr(target, "actual_serial", "") or "")
    if not serial or bound_port <= 0:
        return []
    raw = adb_local_connect_candidates(serial, port=bound_port)
    if not raw:
        return []
    family = str(getattr(target, "family", "") or "")
    try:
        index = int(getattr(target, "index", 0) or 0)
    except (TypeError, ValueError):
        index = 0
    safe: list[str] = []
    for candidate in raw:
        try:
            cand_port = int(candidate.rsplit(":", 1)[1])
        except (ValueError, IndexError):
            continue
        cand_aliases = serial_aliases(candidate)
        foreign = None
        for owner in getattr(target, "all_bindings", ()) or ():
            try:
                owner_family = str(getattr(owner, "family", "") or "")
                owner_index = int(getattr(owner, "index", 0) or 0)
            except (TypeError, ValueError):
                continue
            if owner_family == family and owner_index == index:
                continue
            try:
                owner_port = int(getattr(owner, "port", 0) or 0)
            except (TypeError, ValueError):
                owner_port = 0
            owner_serial = str(getattr(owner, "serial", "") or "")
            if ((owner_port > 0 and owner_port == cand_port)
                    or (owner_serial and owner_family
                        and cand_aliases & serial_aliases(owner_serial))):
                foreign = owner
                break
        if foreign is not None:
            logger.debug(
                "跳过可能属于其他实例的 ADB connect 候选 %s（owner=%s/%s）",
                candidate, getattr(foreign, "family", ""),
                getattr(foreign, "index", ""))
            continue
        if candidate not in safe:
            safe.append(candidate)
    return safe


def _try_connect_offline_target(cfg, target, *, context: str = ""):
    """对强运行但 ADB 未登记的目标做一次有界 connect；成功返回重解析快照。

    不重启/不重扫 ADB server、不改变运行中其它配置；失败返回 None。
    """
    if (target is None or getattr(target, "conflict", "")
            or getattr(target, "adb_online", False)
            or not getattr(target, "running", False)):
        return None
    candidates = _target_adb_connect_candidates(target)
    if not candidates:
        return None
    try:
        from backend.core.legacy.Control.adb_bootstrap import connect_adb_candidates
        connected = connect_adb_candidates(
            candidates, logger=logger, timeout=1.5)
    except Exception as e:
        logger.debug("%s 自动 adb connect 候选 %s 异常: %s",
                     context, candidates, e)
        return None
    if not connected:
        return None
    _invalidate_authority(f"{context} adb connect {','.join(connected)}")
    try:
        refreshed = _resolved_target(cfg)
    except Exception as e:
        logger.debug("%s 自动 connect 后重解析失败: %s", context, e)
        return None
    if (refreshed is not None and not getattr(refreshed, "conflict", "")
            and getattr(refreshed, "adb_online", False)):
        logger.info("%s 自动 adb connect 成功: %s", context, "、".join(connected))
    else:
        logger.debug("%s adb connect 已返回成功，等待设备在线（可能仍在启动）: %s",
                     context, "、".join(connected))
    return refreshed


def _serial_has_game(serial: str) -> bool:
    """目标串口上是否安装了火影（失败时返回 False，由调用方给可操作提示）。"""
    if not serial:
        return False
    from backend.runtime.app_launcher import package_installed

    return package_installed(serial, "com.tencent.KiHan", timeout=12.0)


def _launch_game(cfg, serial: str = "", *,
                 wait_deadline: float | None = None,
                 cancel_check=None) -> tuple[bool, str]:
    """用 adb 拉起游戏（不依赖 MiniTouch 是否初始化）。

    启动方式统一交给 ``backend.runtime.app_launcher.launch_app``：
    ``resolve-activity → am start -n → 隐式 am start → monkey 兜底``；
    Android 14 镜像可能没有 monkey，不能再以 monkey 为主路径。
    """
    from backend.runtime.app_launcher import launch_app

    target = _resolved_target(cfg)
    if target.conflict:
        return False, target.conflict
    serial = serial or target.usable_serial
    if not serial and str(getattr(target, "family", "") or "") == "other":
        serial = _config_serial(cfg)
    if not serial:
        return False, (str(getattr(target, "note", "") or "")
                       or "尚未确认目标实例的实际监听串口（实例可能未运行或监听端口未就绪）")
    def _cancelled() -> bool:
        return bool(cancel_check is not None and cancel_check())

    if _cancelled():
        return False, "已停止一键启动"
    has_game = _serial_has_game(serial)
    # 一键启动刚拉起 MuMu/Android 时，adb 在线不代表系统包管理器已可用：
    # 启动链把同一个总 deadline 传入，短暂轮询到火影可被识别后再启动。
    while (not has_game and wait_deadline is not None
           and time.time() < wait_deadline and not _cancelled()):
        if _global_action_pending():
            return False, "程序正在执行全局结束动作，已取消进入火影"
        time.sleep(min(0.5, max(0.0, wait_deadline - time.time())))
        has_game = _serial_has_game(serial)
    if _cancelled():
        return False, "已停止一键启动"
    if not has_game:
        return False, (
            f"串口 {serial} 上没有检测到火影（com.tencent.KiHan）；"
            f"请先在 {target.family_label} 实例 {target.index} 安装/更新火影，"
            f"或确认配置的模拟器类型/实例索引/串口是否一致")
    if _cancelled():
        return False, "已停止一键启动"
    ok, message = launch_app(serial, "com.tencent.KiHan", timeout=25.0)
    if _cancelled():
        return False, "已停止一键启动"
    return ok, message


#: 供启动链识别 ``_launch_game`` 是否被测试/调用方替换为短签名替身。
_LAUNCH_GAME_IMPL = _launch_game


@router.post("/{config_id}/game/start")
def start_game(config_id: str):
    started = time.perf_counter()
    cfg = config_service.get_config(config_id)
    if cfg is None:
        _write_config_action_log(
            None, config_id, tag="device-action", label="启动火影失败",
            action="game.start", ok=False, step="preflight",
            message="配置不存在", started_monotonic=started)
        raise HTTPException(status_code=404, detail="配置不存在")
    ok, message = _launch_game(cfg)
    if not ok:
        _write_config_action_log(
            cfg, config_id, tag="device-action", label="启动火影失败",
            action="game.start", ok=False, step="game",
            message=message, started_monotonic=started)
        raise HTTPException(status_code=500, detail=message)
    _write_config_action_log(
        cfg, config_id, tag="device-action", label="启动火影完成",
        action="game.start", ok=True, step="game",
        message=message, started_monotonic=started)
    return {"ok": True, "action": "game.start", "message": message}


def _launch_update(config_id: str, **fields) -> None:
    with _LAUNCH_LOCK:
        state = _LAUNCH_STATE.setdefault(config_id, {})
        state.update(fields)
        state["updated_at"] = time.time()


def _launch_snapshot(config_id: str) -> dict:
    with _LAUNCH_LOCK:
        state = dict(_LAUNCH_STATE.get(config_id) or {})
    state.setdefault("phase", "idle")
    state.setdefault("ok", None)
    state.setdefault("message", "")
    return state


def _global_action_pending() -> bool:
    try:
        from backend.api.scheduler import scheduler_manager
        return bool(scheduler_manager.global_action_pending)
    except Exception:
        return False


def _launch_block_reason(config_id: str, *, check_scheduler: bool = True) -> str:
    if _global_action_pending():
        return "程序正在执行全局结束动作，已拒绝/取消启动链"
    if not check_scheduler:
        return ""
    try:
        from backend.api.scheduler import scheduler_manager
        sched = scheduler_manager.peek(config_id)
        if sched is not None:
            status = ""
            try:
                status = str(sched.get_status().get("status", "") or "")
            except Exception:
                try:
                    status = str(sched._lifecycle_status().value or "")
                except Exception:
                    status = ""
            if bool(getattr(sched, "running", False)) or status in (
                    "starting", "running", "stopping"):
                return "该配置的调度器已在运行/启动/停止中，拒绝重复拉起启动链"
    except Exception:
        pass
    return ""


def request_launch_chain(config_id: str, source: str = "manual") -> dict:
    """M-10 一键启动链唯一协调入口（POST/预约启动共用）。

    在锁内原子检查并占用 phase=starting/working/Thread；活动相（含 starting）、
    global_action_pending、配置调度器已在运行/启动/停止均拒绝。线程 finally
    统一释放占用。
    """
    key = str(config_id or "")
    if not key:
        return {"ok": False, "accepted": False, "already_running": False,
                "rejected": True, "message": "缺少 config_id", "state": {}}
    with _LAUNCH_LOCK:
        state = _LAUNCH_STATE.get(key) or {}
        phase = str(state.get("phase") or "idle")
        thread = _LAUNCH_THREADS.get(key)
        if (phase in _ACTIVE_LAUNCH_PHASES
                or bool(state.get("working"))
                or bool(state.get("stopping"))
                or (thread is not None and thread.is_alive())):
            return {"ok": True, "accepted": False, "already_running": True,
                    "message": "启动链已在执行中", "state": dict(state)}
        reason = _launch_block_reason(key)
        if reason:
            return {"ok": False, "accepted": False, "already_running": False,
                    "rejected": True, "message": reason, "state": dict(state)}
        state = _LAUNCH_STATE.setdefault(key, {})
        _LAUNCH_CANCEL[key] = threading.Event()
        state.update({
            "phase": "starting", "ok": None, "working": True,
            "message": "已开始启动链", "started_at": time.time(),
            "updated_at": time.time(), "source": str(source or "manual"),
            "step": "preflight", "cancel_requested": False, "stopping": False,
        })
        thread = threading.Thread(
            target=_launch_worker, args=(key,),
            name=f"launch-chain-{key}", daemon=True)
        _LAUNCH_THREADS[key] = thread
    try:
        thread.start()
    except Exception as e:
        with _LAUNCH_LOCK:
            _LAUNCH_THREADS.pop(key, None)
            _LAUNCH_CANCEL.pop(key, None)
            st = _LAUNCH_STATE.setdefault(key, {})
            st.update({"phase": "error", "ok": False, "working": False,
                       "step": "preflight", "message": f"启动链线程创建失败: {e}",
                       "updated_at": time.time()})
        return {"ok": False, "accepted": False, "already_running": False,
                "rejected": True, "message": f"启动链线程创建失败: {e}",
                "state": _launch_snapshot(key)}
    return {"ok": True, "accepted": True, "already_running": False,
            "state": _launch_snapshot(key)}


def _launch_worker(config_id: str) -> None:
    try:
        _run_launch_chain(config_id)
    except Exception as e:  # _run_launch_chain 自身已兜底；防御性收尾
        if not _launch_cancelled(config_id):
            try:
                cfg = config_service.get_config(config_id)
                _launch_fail(config_id, cfg, step="exception",
                             message=f"启动链线程异常: {e}",
                             started_monotonic=time.perf_counter(), exc_info=True)
            except Exception:
                pass
    finally:
        with _LAUNCH_LOCK:
            _LAUNCH_THREADS.pop(config_id, None)
            event = _LAUNCH_CANCEL.pop(config_id, None)
            cancelled = bool(event is not None and event.is_set())
            st = _LAUNCH_STATE.get(config_id)
            if st is not None:
                st["working"] = False
                st["updated_at"] = time.time()
                if cancelled:
                    st.update({"phase": "cancelled", "ok": False,
                               "step": "cancelled", "cancel_requested": True,
                               "message": "已停止一键启动"})
                elif st.get("phase") in ("starting", "emulator", "adb", "game", "idle"):
                    # 正常返回但实现未写终态（测试替身/未来分支）：视为已完成，
                    # 避免把正常返回误报为异常；异常路径在 except 已写 error。
                    st.update({"phase": "done", "ok": True,
                               "message": "启动链已结束",
                               "step": "done"})


def _wait_launch_complete(config_id: str, timeout: float | None = None) -> dict:
    with _LAUNCH_LOCK:
        thread = _LAUNCH_THREADS.get(str(config_id or ""))
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout)
    return _launch_snapshot(config_id)


def _write_config_action_log(cfg, config_id: str, *, tag: str, label: str,
                             action: str, ok: bool, step: str, message: str,
                             started_monotonic: float,
                             exc_info: bool = False) -> None:
    """写配置级操作日志（失败 ERROR / 成功 INFO），不写 Main.log。

    复用 Config 对象自带的 logger（已在加载时挂好 Xuan.log 文件 handler、
    配置日志 WS sink，propagate=False 且绑定 config_id）；只有配置不存在或
    替身无 logger 时才回退程序级 logger。
    """
    elapsed = time.perf_counter() - started_monotonic
    result = "ok" if ok else "fail"
    text = (f"[{tag}] {label} | config={config_id} | action={action} | "
            f"result={result} | step={step} | elapsed={elapsed:.1f}s | {message}")
    cfg_logger = getattr(cfg, "logger", None)
    sink = cfg_logger if isinstance(cfg_logger, logging.Logger) else logger
    sink.log(logging.INFO if ok else logging.ERROR, text,
             exc_info=exc_info)


def _launch_fail(config_id: str, cfg, *, step: str, message: str,
                 started_monotonic: float, exc_info: bool = False) -> None:
    """记录启动链失败：内存状态供 UI 轮询；日志写配置级 Xuan.log。"""
    if _launch_cancelled(config_id):
        _launch_update(config_id, phase="cancelled", ok=False,
                       step="cancelled", message="已停止一键启动")
        return
    _launch_update(config_id, phase="error", ok=False, step=step, message=message)
    _write_config_action_log(
        cfg, config_id, tag="launch-chain", label="启动链失败",
        action="launch-chain", ok=False, step=step, message=message,
        started_monotonic=started_monotonic, exc_info=exc_info)


def _launch_done(config_id: str, cfg, *, message: str,
                 started_monotonic: float) -> None:
    """记录启动链成功：内存状态供 UI 轮询；日志写配置级 Xuan.log。"""
    if _launch_cancelled(config_id):
        _launch_update(config_id, phase="cancelled", ok=False,
                       step="cancelled", message="已停止一键启动")
        return
    _launch_update(config_id, phase="done", ok=True, step="done", message=message)
    _write_config_action_log(
        cfg, config_id, tag="launch-chain", label="启动链完成",
        action="launch-chain", ok=True, step="done", message=message,
        started_monotonic=started_monotonic)


def _run_launch_chain(config_id: str,
                      cancel_event: threading.Event | None = None) -> None:
    """一键启动：模拟器（未连则拉起）→ 等 adb → 启动火影。调度器由前端再调。

    模拟器启停走 ``EmulatorController``（只发控制台命令，不构造 Device）——
    早期版本为了发一条 ``ldconsole launch`` 会先构造整个 Device，模拟器没开时
    卡在那里直到超时（M3 真机验证踩过）。
    """
    started = time.perf_counter()
    def _cancelled() -> bool:
        if cancel_event is not None:
            return cancel_event.is_set()
        return _launch_cancelled(config_id)

    if _cancelled():
        return
    cfg = config_service.get_config(config_id)
    if cfg is None:
        _launch_fail(config_id, None, step="preflight", message="配置不存在",
                     started_monotonic=started)
        return
    if _global_action_pending():
        _launch_fail(config_id, cfg, step="preflight",
                     message="程序正在执行全局结束动作，已取消启动链",
                     started_monotonic=started)
        return
    try:
        from backend.services.emulator_control import EmulatorController

        emulator = EmulatorController.from_config(cfg)
        target = _resolved_target(cfg)
        if target.conflict:
            _launch_fail(config_id, cfg, step="preflight",
                         message=target.conflict, started_monotonic=started)
            return
        # 所有就绪判断只消费 SerialAuthority 快照（在线别名来自同一套解析），
        # 不再自行枚举 adb serials 做原样字符串比较。
        def _online_serial(t) -> str:
            if t is None or getattr(t, "conflict", ""):
                return ""
            if not bool(getattr(t, "adb_online", False)):
                return ""
            return str(getattr(t, "online_serial", "") or "")

        serial = (_online_serial(target)
                  or str(getattr(target, "actual_serial", "") or ""))
        if not serial and str(getattr(target, "family", "") or "") == "other":
            serial = _config_serial(cfg)

        _launch_update(config_id, phase="emulator", ok=None,
                       message=f"检查模拟器连接…（{emulator.describe()}；"
                               f"串口 {serial or '待确认监听端口'}）")
        if _cancelled():
            return
        if not target.running:
            if _global_action_pending():
                _launch_fail(config_id, cfg, step="preflight",
                             message="程序正在执行全局结束动作，已取消启动链",
                             started_monotonic=started)
                return
            _launch_update(config_id, phase="emulator", message="正在启动模拟器…")
            if _cancelled():
                return
            ok, message = emulator.start()
            if _cancelled():
                return
            if not ok:
                _launch_fail(config_id, cfg, step="emulator",
                             message=f"启动模拟器失败：{message}",
                             started_monotonic=started)
                return
            _invalidate_authority("launch-chain 启动模拟器")
        else:
            _launch_update(config_id, phase="emulator",
                           message="模拟器已在运行，跳过启动")

        if _cancelled():
            return
        _launch_update(config_id, phase="adb", message="等待模拟器 adb 就绪…")
        deadline = time.time() + LAUNCH_WAIT_DEVICE_SECONDS
        ready = False
        last_connect_at = 0.0
        last_resolved = target
        while time.time() < deadline and not _cancelled():
            if _global_action_pending():
                _launch_fail(config_id, cfg, step="adb",
                             message="程序正在执行全局结束动作，已取消启动链",
                             started_monotonic=started)
                return
            # 每秒重解析目标实例的真实监听端口/ADB 在线别名（实际端口可能变化）。
            resolved = _resolved_target(cfg)
            last_resolved = resolved
            if resolved.conflict:
                _launch_fail(config_id, cfg, step="adb",
                             message=resolved.conflict,
                             started_monotonic=started)
                return
            online = _online_serial(resolved)
            if online:
                serial = online
                ready = True
                break
            if getattr(resolved, "actual_serial", ""):
                serial = str(resolved.actual_serial)
            # MuMu 12 等实例进程/端口已就绪但 adb server 尚未登记时，主动做一次
            # 有界 adb connect（只连归属本实例的安全本地候选，不重扫 server）。
            now = time.monotonic()
            if now - last_connect_at >= 2.0:
                last_connect_at = now
                reconnected = _try_connect_offline_target(
                    cfg, resolved, context=f"launch-chain/{config_id}")
                if reconnected is not None:
                    if getattr(reconnected, "conflict", ""):
                        _launch_fail(
                            config_id, cfg, step="adb",
                            message=str(reconnected.conflict),
                            started_monotonic=started)
                        return
                    online = _online_serial(reconnected)
                    if online:
                        serial = online
                        ready = True
                        break
                    if getattr(reconnected, "actual_serial", ""):
                        serial = str(reconnected.actual_serial)
            time.sleep(1.0)
        if _cancelled():
            return
        if not ready:
            if not serial:
                detail = (str(getattr(last_resolved, "note", "") or "") or
                          "尚未发现目标实例的进程 ADB 监听端口；"
                          "请确认实例索引与多开器一致且模拟器已启动")
                if str(getattr(last_resolved, "family", "") or "") == "other":
                    detail = "其他/手动模式未配置串口；请在配置页填写串口"
            else:
                detail = (f"串口 {serial or '未配置'} 尚未在 ADB 在线"
                          f"（未出现在 adb devices 里或仅为离线别名）")
            _launch_fail(
                config_id, cfg, step="adb",
                message=(f"等待 adb 超时（{int(LAUNCH_WAIT_DEVICE_SECONDS)}s）："
                         f"{detail}"),
                started_monotonic=started)
            return

        # 启动后重新解析：MuMu 端口可能因占用自动 +1，必须用真实归属串口
        target = _resolved_target(cfg)
        if target.conflict:
            _launch_fail(config_id, cfg, step="adb", message=target.conflict,
                         started_monotonic=started)
            return
        serial = (_online_serial(target)
                  or str(getattr(target, "actual_serial", "") or "")
                  or serial)
        if _global_action_pending():
            _launch_fail(config_id, cfg, step="game",
                         message="程序正在执行全局结束动作，已取消进入火影",
                         started_monotonic=started)
            return
        _launch_update(config_id, phase="game",
                       message=f"启动火影…（串口 {serial or '未配置'}）")
        if _cancelled():
            return
        if _launch_game is _LAUNCH_GAME_IMPL:
            ok, message = _launch_game(
                cfg, serial=serial, wait_deadline=deadline,
                cancel_check=_cancelled)
        else:
            # 兼容只接受 (cfg, serial=...) 的测试/旧替身
            ok, message = _launch_game(cfg, serial=serial)
        if _cancelled():
            return
        if not ok:
            _launch_fail(config_id, cfg, step="game", message=message,
                         started_monotonic=started)
            return
        if _cancelled():
            return
        _launch_done(config_id, cfg,
                     message="模拟器+火影已就绪，现在可以启动调度器",
                     started_monotonic=started)
    except Exception as e:      # 后台线程顶层兜底：失败原因写配置级日志
        _launch_fail(config_id, cfg, step="exception", message=f"异常: {e}",
                     started_monotonic=started, exc_info=True)


@router.post("/{config_id}/launch-chain")
def launch_chain(config_id: str):
    """启动"模拟器 → 等 adb → 火影"（后台线程）；用 status 接口轮询进度。"""
    started = time.perf_counter()
    cfg = config_service.get_config(config_id)
    if cfg is None:
        _write_config_action_log(
            None, config_id, tag="launch-chain", label="启动链失败",
            action="launch-chain", ok=False, step="preflight",
            message="配置不存在", started_monotonic=started)
        raise HTTPException(status_code=404, detail="配置不存在")
    result = request_launch_chain(config_id, source="manual")
    if result.get("rejected"):
        return {"ok": False, "already_running": False,
                "rejected": True, "message": result.get("message", ""),
                "state": result.get("state", {})}
    return {"ok": True,
            "already_running": bool(result.get("already_running", False)),
            "state": result.get("state", {})}


@router.get("/{config_id}/launch-chain/status")
def launch_chain_status(config_id: str):
    return _launch_snapshot(config_id)


_LAUNCH_STOP_JOIN_SECONDS = 15.0


@router.post("/{config_id}/launch-chain/stop")
def stop_launch_chain(config_id: str):
    """停止进行中的一键启动：取消启动链，先停调度器再关模拟器。

    一个完整的一键启动包含后端「模拟器→火影」链和前端随后受理的调度器启动，
    所以 phase=done（调度器可能正在启动）也允许停止。同步等待清理完成后状态
    进入终态 ``cancelled``；UI 只在请求成功后把“停止一键启动”恢复为原按钮。
    """
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    key = str(config_id or "")
    with _LAUNCH_LOCK:
        state = dict(_LAUNCH_STATE.get(key) or {})
        phase = str(state.get("phase") or "idle")
        thread = _LAUNCH_THREADS.get(key)
        alive = bool(thread is not None and thread.is_alive())
        if bool(state.get("stopping")):
            return {"ok": True, "stopped": False, "stopping": True,
                    "message": "正在停止一键启动…",
                    "state": _launch_snapshot(key)}
        stoppable = bool(
            alive or state.get("working") or phase in _ACTIVE_LAUNCH_PHASES
            or phase == "done")
        if not stoppable:
            return {"ok": True, "stopped": False,
                    "message": "当前没有进行中的一键启动",
                    "state": _launch_snapshot(key)}
        event = _LAUNCH_CANCEL.get(key)
        if event is not None:
            event.set()
        st = _LAUNCH_STATE.setdefault(key, {})
        st.update({"stopping": True, "cancel_requested": True,
                   "message": "正在停止一键启动（先停调度器，再关模拟器）…",
                   "updated_at": time.time()})
    if alive and thread is not None and thread is not threading.current_thread():
        thread.join(timeout=_LAUNCH_STOP_JOIN_SECONDS)
    try:
        from backend.services.scheduler_manager import get_scheduler_manager

        manager = get_scheduler_manager()
        with manager.config_lock(key):
            message = _stop_scheduler_and_emulator_locked(
                manager, key, cfg,
                reason="停止一键启动前停止调度器",
                invalidate_label="API /launch-chain/stop 停止一键启动")
        with _LAUNCH_LOCK:
            st = _LAUNCH_STATE.setdefault(key, {})
            final_message = "已停止一键启动"
            if message:
                final_message = f"已停止一键启动（{message}）"
            st.update({"phase": "cancelled", "ok": False, "step": "cancelled",
                       "message": final_message, "working": False,
                       "stopping": False, "cancel_requested": False,
                       "updated_at": time.time()})
        return {"ok": True, "action": "launch_chain.stop", "stopped": True,
                "scheduler_stopped": True, "message": final_message,
                "state": _launch_snapshot(key)}
    except HTTPException as exc:
        with _LAUNCH_LOCK:
            st = _LAUNCH_STATE.setdefault(key, {})
            st.update({"phase": "error", "ok": False, "step": "stop",
                       "message": f"停止一键启动失败：{exc.detail}",
                       "stopping": False, "cancel_requested": False,
                       "updated_at": time.time()})
        raise
    except Exception as e:
        with _LAUNCH_LOCK:
            st = _LAUNCH_STATE.setdefault(key, {})
            st.update({"phase": "error", "ok": False, "step": "stop",
                       "message": f"停止一键启动失败：{e}",
                       "stopping": False, "cancel_requested": False,
                       "updated_at": time.time()})
        raise HTTPException(
            status_code=500, detail=f"停止一键启动失败：{e}") from e


# ============================================================
# 预约启动（Todo B1，统一待办 T2）
# ============================================================
class ScheduleStartRequest(BaseModel):
    time: str = ""                 # "HH:MM"（daily）
    at: str = ""                   # once："YYYY-MM-DDTHH:MM"（本地时间，可选）
    day: str = "auto"              # auto / today / tomorrow（旧字段，兼容既有调用）
    mode: str = ""                 # once / daily；新界面只发这个（空则按 day 的旧语义）
    start_scheduler: bool = False  # 启动火影后是否顺带启动调度器


def _scheduled_fire(entry: dict) -> None:
    """预约到点：走与「一键启动」**完全相同**的链路（开模拟器 → 等 adb → 开火影）。"""
    config_id = str(entry.get("config_id") or "")
    result = request_launch_chain(config_id, source="scheduled")
    if not result.get("ok") or result.get("rejected"):
        logger.warning("预约启动被拒绝（%s）：%s", config_id,
                       result.get("message", ""))
        return
    state = _wait_launch_complete(config_id)
    if not state.get("ok") or not entry.get("start_scheduler"):
        return
    # 勾选了"同时启动调度器"：复用正式启动端点（它自带环境预检与异步受理）
    try:
        import asyncio

        from backend.api.scheduler import start_scheduler as _start_scheduler

        asyncio.run(_start_scheduler(config_id))
        logger.info("预约启动已顺带请求启动调度器：%s", config_id)
    except Exception as e:
        logger.warning("预约启动触发后启动调度器失败（%s）: %s", config_id, e)


start_schedule.configure(_scheduled_fire)


@router.post("/{config_id}/schedule-start")
def schedule_start(config_id: str, req: ScheduleStartRequest):
    """登记一条预约启动：写配置 + 注册 Windows 任务计划唤醒。

    注册任务计划失败时直接返回错误，**不写入配置/内存**（用户要求：注册失败不让预约）。
    """
    from backend.services.start_schedule import MODE_DAILY, MODE_ONCE, resolve_at

    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    try:
        from datetime import datetime as _dt

        mode = str(req.mode or "").strip().lower()
        now = start_schedule.now()
        if mode not in (MODE_ONCE, MODE_DAILY):
            mode = MODE_ONCE
            # 旧调用没有 mode：保留 day=today/tomorrow 的既有测试/接口语义
            at = resolve_at(now, req.time, req.day)
        elif mode == MODE_ONCE and str(req.at or "").strip():
            # 一次模式：用户明确选择月日时分，必须严格晚于当前时间
            raw = str(req.at).strip().replace("Z", "+00:00")
            try:
                at = _dt.fromisoformat(raw)
            except ValueError as e:
                raise ValueError(f"预约时间格式不正确：{req.at}") from e
            if at.tzinfo is not None:
                at = at.astimezone().replace(tzinfo=None)
            at = at.replace(second=0, microsecond=0)
            if at <= now:
                raise ValueError("预约时间必须晚于当前时间")
        else:
            # 每天定时：首次取下一个未来时刻（今天已过则明天）
            at = resolve_at(now, req.time, "auto")
        entry = start_schedule.add(config_id, at,
                                   start_scheduler=bool(req.start_scheduler),
                                   mode=mode)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except (TaskSchedulerError, ScheduleStoreError) as e:
        logger.error("登记预约启动失败：%s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e
    status = start_schedule.describe_tasks([entry]).get(entry["id"])
    if not isinstance(status, dict):
        status = {"name": entry.get("task_name", ""),
                  "registered": None,
                  "error": "任务计划状态暂不可查询"}
    return {"ok": True, "entry": {
        "id": entry["id"], "config_id": entry["config_id"],
        "at": entry["at"].strftime("%Y-%m-%d %H:%M"),
        "mode": entry.get("mode", MODE_ONCE),
        "start_scheduler": entry["start_scheduler"],
        "created_at": entry["created_at"].strftime("%Y-%m-%d %H:%M:%S"),
        "task_name": entry.get("task_name", ""),
        "task": status,
    }}


@router.get("/schedule-start")
def list_schedule_start():
    """预约列表 + 实时 Windows 任务计划状态。

    状态是实时查询（约 3 秒缓存），不落盘；``task.registered`` 为
    true/false/null（null=查询失败，见 error）。
    """
    items = start_schedule.snapshot()
    statuses = start_schedule.describe_tasks()
    for item in items:
        status = statuses.get(str(item.get("id") or ""))
        if not isinstance(status, dict):
            status = {
                "name": item.get("task_name", ""),
                "registered": None,
                "error": "未配置任务计划服务",
            }
        item["task"] = status
    return {"ok": True, "items": items}


@router.delete("/schedule-start/{entry_id}")
def cancel_schedule_start(entry_id: str):
    try:
        ok = start_schedule.cancel(entry_id)
    except (TaskSchedulerError, ScheduleStoreError) as e:
        logger.error("取消预约启动失败（%s）：%s", entry_id, e)
        raise HTTPException(status_code=500, detail=str(e)) from e
    return {"ok": ok}
