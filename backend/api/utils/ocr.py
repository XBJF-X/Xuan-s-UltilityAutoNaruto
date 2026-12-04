# -*- coding: utf-8 -*-
"""OCR 加速设备端点（全局设置页的"加速设备"下拉数据源）。

为什么单独一个模块：`/api/utils/check-update`、`/dependency-check` 等属于更新链路，
而这里是"本机硬件能力"，两者失败原因与调用频率完全不同；独立成文件也便于
`backend/api/utils/__init__.py` 明确 include（与 logs/update/feedback/system 同构）。

端点：
- ``GET  /api/utils/ocr-devices``         设备清单 + 推荐项 + 当前解析结果
- ``POST /api/utils/ocr-engine/rebuild``  按当前设置重建共享 OCR 引擎
"""
import logging

from fastapi import APIRouter

from backend.api.schemas import OkResponse

logger = logging.getLogger("backend.api.utils")

router = APIRouter()


@router.get("/ocr-devices")
def get_ocr_devices(refresh: bool = False) -> dict:
    """枚举 OCR 可用的加速设备（DXGI 枚举，index 即 DirectML 的 device_id）。

    - ``adapters``: 每块适配器的名字/厂商/显存/种类（独显/核显/虚拟显示/软件渲染）；
      ``recommended=True`` 表示推荐使用；``dml`` 字段是**真实探测**结果
      （只探测推荐项与当前指定项：DirectML 设备建了不回收，逐块探测反而费内存）。
    - ``resolved``: 按当前设置（OCR加速 / OCR加速设备 / OCR低内存模式）解析出的最终选择。
    - ``accel``: 依赖库层面的可用性（包是否带 DmlExecutionProvider 等）。

    同步路由：会建一次 DirectML 会话做探测（0.2~0.8s/块），不能跑在事件循环线程上。
    """
    from backend.runtime import gpu_adapters as gpu

    if refresh:
        gpu.clear_cache()
    try:
        info = gpu.inspect_adapters(probe=True)
    except Exception as e:
        logger.warning("OCR 设备枚举失败: %s", e, exc_info=e)
        info = {"adapters": [], "recommended": None, "pref": "auto",
                "resolved": {"use_gpu": False, "reason": "enumerate_failed",
                             "label": "枚举失败"},
                "error": f"{type(e).__name__}: {e}"}
    try:
        from backend.api.utils.deps import check_ocr_accel
        info["accel"] = check_ocr_accel(refresh=refresh)
    except Exception as e:
        logger.warning("OCR 加速自检失败（不影响设备清单）: %s", e)
    return {"ok": True, **info}


@router.post("/ocr-engine/rebuild", response_model=OkResponse)
def rebuild_ocr_engine() -> dict:
    """按当前设置重建共享 OCR 引擎（设置页改完设备后调用）。

    注意：DirectML 的设备/显存是进程级的，**旧引擎占的内存不会归还**（实测销毁后
    RSS 只回落 5MB），所以"切换设备想立刻降内存"需要重启程序；这里只保证新设置
    对后续识别立即生效（Recognizer 每次都向共享单例取引擎）。
    """
    logging.getLogger("OCRDevice").info("按设置重建共享 OCR 引擎")
    try:
        from backend.core.legacy.OnnxOcr import reset_shared_onnx_ocr
        reset_shared_onnx_ocr()
    except Exception as e:
        logger.warning("重建 OCR 引擎失败: %s", e, exc_info=e)
        return {"ok": False}
    try:
        from backend.runtime import gpu_adapters as gpu
        gpu.clear_cache()
    except Exception as e:
        logger.debug("清理 OCR 设备缓存失败（忽略）: %s", e)
    try:
        from backend.api.utils.deps import check_ocr_accel
        check_ocr_accel(refresh=True)
    except Exception as e:
        logger.debug("刷新 OCR 加速自检缓存失败（忽略）: %s", e)
    return {"ok": True}
