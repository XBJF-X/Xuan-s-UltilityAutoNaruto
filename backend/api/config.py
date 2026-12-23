"""配置管理 API 路由"""
import logging
from typing import Any
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.services.config_service import (
    is_sensitive_config_key,
    shared_config_service as config_service,
)
from backend.core.settings_store import MASK

logger = logging.getLogger("ConfigAPI")

router = APIRouter()


class ConfigSummary(BaseModel):
    id: str
    username: str
    path: str
    config_type: str = "持久"
    preset_queue_count: int = 0
    load_state: str = "ok"
    load_error: str = ""


class ConfigDetail(BaseModel):
    id: str
    username: str
    config_type: str = "持久"
    setting_dics: dict
    tasks: dict
    preset_queue: list[str] = []
    load_state: str = "ok"
    load_error: str = ""


class CreateConfigRequest(BaseModel):
    username: str
    config_type: str = "持久"  # 持久（账号配置）/ 临时（任务预设）


class UpdateConfigRequest(BaseModel):
    key: str
    value: Any


class UpdatePresetQueueRequest(BaseModel):
    queue: list[str]


class UpdateKeymapRequest(BaseModel):
    keymap: Any


class ResetCorruptRequest(BaseModel):
    confirm: bool = False


def _writable_config_or_error(config_id: str):
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    if getattr(cfg, "load_state", None) is not None and getattr(cfg.load_state, "value", "") == "invalid":
        raise HTTPException(
            status_code=409,
            detail=("配置处于 INVALID 状态，已拒绝写入（原损坏文件未修改）；"
                    f"请使用显式重置：{getattr(cfg, 'load_error', '') or '无法读取配置'}"),
        )
    return cfg


@router.get("/", response_model=list[ConfigSummary])
async def list_configs():
    return config_service.list_configs()


# 注意：此路由必须注册在 /{config_id} 之前，否则会被动态段吞掉（/default-tasks 匹配成 config_id）
@router.get("/default-tasks")
async def get_default_tasks():
    """获取 DefaultConfig 中的任务schema"""
    return config_service.get_task_schema()


@router.get("/{config_id}/validate")
async def validate_config(config_id: str):
    """只读校验：报告 DefaultConfig 里有、用户配置缺失的键（不阻断加载）。"""
    issues = config_service.validate_config(config_id)
    if issues is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    return {"ok": True, "config_id": config_id, "issues": issues,
            "issue_count": len(issues)}


@router.get("/{config_id}", response_model=ConfigDetail)
async def get_config(config_id: str):
    """配置详情：``setting_dics`` 里的敏感字段（``二级密码``）**已掩码**。

    前端要看明文时用下面的单键接口 + ``?reveal=true``，不要指望详情接口给明文。
    """
    data = config_service.get_config_full(config_id)
    if not data:
        raise HTTPException(status_code=404, detail="配置不存在")
    return data


@router.get("/{config_id}/setting/{key}")
async def get_config_setting(config_id: str, key: str, reveal: bool = False):
    """读取单个配置字段：敏感字段默认掩码，``?reveal=true`` 才给明文。

    非敏感字段原样返回（但只允许配置里真实存在的键，避免变成任意读取入口）。
    """
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    if key not in (cfg.setting_dics or {}) and not is_sensitive_config_key(key):
        raise HTTPException(status_code=404, detail=f"配置中没有字段：{key}")
    value = cfg.get_config(key, "")
    if is_sensitive_config_key(key):
        if reveal:
            return {"value": str(value or "")}
        return {"value": MASK if value else ""}
    return {"value": value}


@router.post("/", response_model=ConfigSummary)
async def create_config(req: CreateConfigRequest):
    if req.config_type not in ("持久", "临时"):
        raise HTTPException(status_code=400, detail="config_type 只能为 持久/临时")
    config_id = config_service.create_config(req.username, req.config_type)
    if not config_id:
        raise HTTPException(status_code=500, detail="创建配置失败")
    data = config_service.get_config_full(config_id)
    return ConfigSummary(
        id=config_id, username=data["username"],
        path=str(config_service._config_path(config_id)),
        config_type=data["config_type"],
        preset_queue_count=len(data.get("preset_queue") or []),
    )


@router.put("/{config_id}/setting")
async def update_setting(config_id: str, req: UpdateConfigRequest):
    _writable_config_or_error(config_id)
    if is_sensitive_config_key(req.key) and str(req.value) == MASK:
        # 掩码是"只读占位"，不可能是真实值；写进去会把用户的密码抹成 ********
        raise HTTPException(status_code=400, detail="不能把掩码值保存为敏感配置")
    from backend.core.config_schema import validate_config_setting
    try:
        value = validate_config_setting(req.key, req.value)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if req.key == "截图模式" and int(value) in (3, 4):
        cfg = config_service.get_config(config_id)
        try:
            emulator_type = int(cfg.get_config("模拟器类型", 0) or 0) if cfg is not None else 0
        except (TypeError, ValueError):
            emulator_type = 0
        if emulator_type == 3:
            raise HTTPException(
                status_code=400,
                detail="其他（手动串口）不允许选择 LD/MuMu 截图模式，"
                       "请选择 DroidCastRaw 或 U2")
    ok = config_service.set_config_value(config_id, req.key, value)
    if not ok:
        raise HTTPException(status_code=500, detail="更新失败（写入未成功，已回滚）")
    return {"ok": True}


@router.put("/{config_id}/keymap")
async def update_keymap(config_id: str, req: UpdateKeymapRequest):
    """保存键位（专用入口；通用 ``/setting`` 继续拒绝 ``键位``）。

    校验 10 个 1600×900 整数坐标，原子写盘；写盘失败返回 500 并回滚内存值。
    """
    if config_service.get_config(config_id) is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    _writable_config_or_error(config_id)
    try:
        saved = config_service.set_keymap(config_id, req.keymap)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if saved is None:
        raise HTTPException(status_code=500, detail="保存键位失败")
    return {
        "ok": True,
        "config_id": config_id,
        "keymap": saved,
        "count": len(saved),
    }


@router.put("/{config_id}/task/{task_name}")
async def update_task(config_id: str, task_name: str, req: UpdateConfigRequest):
    cfg = _writable_config_or_error(config_id)
    if task_name not in (cfg.tasks or {}) or req.key not in (cfg.tasks.get(task_name) or {}):
        raise HTTPException(status_code=400, detail="更新失败：任务或字段不存在")
    ok = config_service.set_task_base(config_id, task_name, req.key, req.value)
    if not ok:
        raise HTTPException(status_code=500, detail="更新失败（写入未成功，已回滚）")
    return {"ok": True}


@router.put("/{config_id}/task/{task_name}/param/{param_name}")
async def update_task_param(config_id: str, task_name: str, param_name: str, req: UpdateConfigRequest):
    cfg = _writable_config_or_error(config_id)
    task = (cfg.tasks or {}).get(task_name)
    if not isinstance(task, dict) or param_name not in (task.get("执行参数") or {}):
        raise HTTPException(status_code=400, detail="更新失败：任务参数不存在")
    ok = config_service.set_task_exe_param(config_id, task_name, param_name, req.value)
    if not ok:
        raise HTTPException(status_code=500, detail="更新失败（写入未成功，已回滚）")
    return {"ok": True}


@router.get("/{config_id}/preset-queue")
async def get_preset_queue(config_id: str):
    """读取任务预设队列（轻量接口：不拉整份配置、不创建调度器实例）。

    返回保存的队列顺序/重复项、数量，以及运行中预设的实时计划/进度（若有）。
    """
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    queue = config_service.get_preset_queue(config_id) or []
    runtime = None
    try:
        from backend.services.scheduler_manager import get_scheduler_manager
        sched = get_scheduler_manager().peek(config_id)
        if sched is not None and getattr(sched, "run_once", False):
            runtime = sched.preset_snapshot() or None
    except Exception as e:
        logger.debug("读取预设运行快照失败（忽略）: %s", e)
    return {
        "ok": True,
        "config_id": config_id,
        "config_type": cfg.config_type,
        "queue": queue,
        "count": len(queue),
        "runtime": runtime,
    }


@router.put("/{config_id}/preset-queue")
async def update_preset_queue(config_id: str, req: UpdatePresetQueueRequest):
    """保存任务预设队列（仅临时预设；实时拖拽/拖入/移除的单写入口）。

    - 允许重复任务名、允许空；只接受配置中真实存在的任务名；
    - 单次写当前配置字段（不重载全部配置）；写失败回滚；
    - 运行中：只允许修改未执行段（已执行/失败/跳过 + 当前执行条目固定在前），
      前缀不一致返回 409（前端刷新队列后重试）；
    - 响应带回保存后的队列与实时 runtime（若运行中）。
    """
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    _writable_config_or_error(config_id)
    if cfg.config_type != "临时":
        raise HTTPException(status_code=400, detail="只有任务预设配置可以写入任务预设队列")
    try:
        normalized = config_service.validate_preset_queue(cfg, req.queue)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    from backend.services.scheduler_manager import get_scheduler_manager
    sched = get_scheduler_manager().peek(config_id)
    active_preset = False
    if sched is not None and getattr(sched, "run_once", False):
        active_preset = bool(getattr(sched, "running", False))
        if not active_preset and callable(getattr(sched, "preset_snapshot", None)):
            # 启动中（已初始化计划但 run 标志尚未置位）也允许实时写入未执行段
            active_preset = sched.preset_snapshot() is not None
    if active_preset:
        ok, err = sched.apply_preset_queue(normalized)
        if not ok:
            if err == "conflict":
                current = config_service.get_preset_queue(config_id) or []
                raise HTTPException(
                    status_code=409,
                    detail="预设队列已执行段不可修改，请刷新队列后重试",
                    headers={"X-Preset-Queue-Current-Count": str(len(current))},
                )
            if err == "save_failed":
                raise HTTPException(status_code=500, detail="保存任务预设队列失败")
            raise HTTPException(status_code=409, detail=err or "更新任务预设队列失败")
    else:
        try:
            ok = config_service.set_preset_queue(config_id, normalized)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        if not ok:
            raise HTTPException(status_code=500, detail="保存任务预设队列失败")
    queue = config_service.get_preset_queue(config_id) or normalized
    runtime = None
    try:
        sched = get_scheduler_manager().peek(config_id)
        if sched is not None and getattr(sched, "run_once", False):
            runtime = sched.preset_snapshot() or None
    except Exception as e:
        logger.debug("读取预设运行快照失败（忽略）: %s", e)
    return {
        "ok": True,
        "config_id": config_id,
        "queue": queue,
        "count": len(queue),
        "runtime": runtime,
    }


@router.post("/{config_id}/duplicate")
async def duplicate_config(config_id: str):
    """复制配置：用户名加 _副本 后缀，其余参数全部照抄"""
    new_id = config_service.duplicate_config(config_id)
    if not new_id:
        raise HTTPException(status_code=400, detail="复制配置失败")
    data = config_service.get_config_full(new_id)
    return ConfigSummary(
        id=new_id, username=data["username"],
        path=str(config_service._config_path(new_id)),
        config_type=data["config_type"],
        preset_queue_count=len(data.get("preset_queue") or []),
    )


@router.put("/{config_id}/rename")
async def rename_config(config_id: str, req: UpdateConfigRequest):
    """重命名配置（修改用户名）。

    返回更新后的单卡摘要，前端可据此只更新一张卡片，不再全量 reload。
    """
    _writable_config_or_error(config_id)
    ok = config_service.rename_config(config_id, str(req.value))
    if not ok:
        raise HTTPException(status_code=500, detail="重命名失败（写入未成功，已回滚）")
    data = config_service.get_config_full(config_id)
    if not data:
        raise HTTPException(status_code=404, detail="配置不存在")
    return ConfigSummary(
        id=config_id,
        username=data["username"],
        path=str(config_service._config_path(config_id)),
        config_type=data["config_type"],
        preset_queue_count=len(data.get("preset_queue") or []),
    )


@router.post("/{config_id}/reset-corrupt")
async def reset_corrupt_config(config_id: str, req: ResetCorruptRequest | None = None):
    """显式重置损坏且无有效备份的配置（需 confirm=true；先备份原损坏文件）。"""
    cfg = config_service.get_config(config_id)
    if cfg is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    if getattr(cfg.load_state, "value", "") != "invalid":
        raise HTTPException(status_code=409, detail="配置并非 INVALID 状态，无需重置")
    if not (req and req.confirm):
        raise HTTPException(status_code=400, detail="reset-corrupt 需要显式确认")
    if not config_service.reset_invalid_config(config_id):
        raise HTTPException(status_code=500, detail="重置损坏配置失败，原损坏文件未丢失")
    data = config_service.get_config_full(config_id) or {}
    return {
        "ok": True,
        "config_id": config_id,
        "load_state": "ok",
        "config": ConfigSummary(
            id=config_id, username=data.get("username", config_id),
            path=str(config_service._config_path(config_id)),
            config_type=data.get("config_type", "持久"),
            preset_queue_count=len(data.get("preset_queue") or []),
            load_state="ok", load_error="",
        ).model_dump(),
    }


@router.delete("/{config_id}")
async def delete_config(config_id: str):
    # 删除配置前先停止并销毁对应调度器，释放设备/串口占用，
    # 否则残留的调度器会继续占用串口，导致下一个配置无法连接
    from backend.services.scheduler_manager import get_scheduler_manager
    get_scheduler_manager().destroy(config_id)
    # 配置删除前先取消其预约并删除对应的 Windows 任务计划；失败只记日志，
    # 不阻止删除配置（启动时对账会清理孤儿任务，--scheduled-wake 找不到条目也会跳过）。
    try:
        from backend.services.start_schedule import start_schedule
        start_schedule.cancel_config(config_id, ignore_task_errors=True)
    except Exception as e:
        logger.warning("删除配置 %s 前清理预约任务计划失败（忽略）: %s", config_id, e)
    if not config_service.delete_config(config_id):
        raise HTTPException(status_code=500, detail="删除配置失败（配置与历史数据已保留）")
    # 摘掉 System.log 的写入目标：注册表以 config_id 为键、从不移除，
    # 反复增删配置会让旧 logger/用户名常驻（每个 config 一个 logger 实例）
    try:
        from backend.services.system_monitor import get_system_monitor
        get_system_monitor().unregister_writer(config_id)
    except Exception as e:
        logger.debug("摘除 System.log 写入目标失败（忽略）: %s", e)
    return {"ok": True, "deleted": True, "id": config_id}
