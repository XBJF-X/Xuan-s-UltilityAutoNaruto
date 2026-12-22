"""全局设置 API 路由。

**敏感设置掩码**（`docs/refactor-plan-2026.md` §7.7-1 / 统一待办 F1）：

* `GET /api/settings/` 对敏感键（`GithubPAT` / `二级密码`）返回 ``********``，
  非空才算"已配置"；空值仍为空，前端据此区分"已配置/未配置"；
* `GET /api/settings/{section}/{key}?reveal=true` 才给明文（默认掩码）；
* `PUT /api/settings/` 拒绝写入掩码串本身，避免前端把掩码回传把真实值抹掉。
"""
from typing import Dict

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.api.schemas import OkResponse, SettingValueResponse
from backend.core.config_schema import schema_payload, validate_setting
from backend.core.settings_store import MASK, is_sensitive_key
from backend.services.settings_service import SettingsService

router = APIRouter()
settings_service = SettingsService()


class SetSettingRequest(BaseModel):
    section: str
    key: str
    value: str


@router.get("/schema")
async def get_settings_schema():
    """设置 schema：UI 据此生成控件，不再维护第二份字段表。"""
    return schema_payload()


@router.get("/", response_model=Dict[str, Dict[str, str]])
async def get_all_settings():
    """全部设置（敏感键已掩码，接口层永不返回明文）。"""
    return settings_service.get_all()


@router.get("/{section}/{key}", response_model=SettingValueResponse)
async def get_setting(section: str, key: str, reveal: bool = False):
    """单键设置：默认掩码，``?reveal=true`` 才给明文（敏感键的"显示"按钮用）。"""
    return {"value": settings_service.get_for_api(section, key, reveal=reveal)}


@router.put("/", response_model=OkResponse)
async def set_setting(req: SetSettingRequest):
    if is_sensitive_key(req.section, req.key) and req.value == MASK:
        # 掩码是"只读占位"，不可能是一个真实 token/密码
        raise HTTPException(status_code=400, detail="不能把掩码值保存为敏感设置")
    try:
        validate_setting(req.section, req.key, req.value)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if not settings_service.set(req.section, req.key, req.value):
        raise HTTPException(status_code=500, detail="保存设置失败（磁盘写入未成功，已回滚）")
    if req.section == "助手设置" and req.key in (
            "OCR加速", "OCR加速设备", "OCR低内存模式", "OCR子进程"):
        try:
            from backend.runtime.ocr_worker_client import apply_settings
            rotated = bool(apply_settings(f"setting:{req.key}"))
        except Exception as e:
            rotated = False
            raise HTTPException(
                status_code=500,
                detail=f"设置已保存，但 OCR 引擎轮换异常：{type(e).__name__}: {e}") from e
        if not rotated:
            raise HTTPException(
                status_code=500,
                detail="设置已保存，但 OCR 引擎轮换/新子进程启动失败，请查看日志或重试")
    return {"ok": True}
