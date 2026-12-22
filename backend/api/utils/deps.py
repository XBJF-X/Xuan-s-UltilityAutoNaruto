"""依赖与 OCR 加速探测（`/dependency-check` 与启动引导弹窗的数据来源）。

阶段 3.4：由 backend/api/utils.py 拆分而来；
模块级 logger 名为 "backend.api.utils"（与拆分前一致，保证日志连续性与
既有测试的 assertLogs("backend.api.utils") 继续有效）。"""
import sys
import threading

import logging

from backend.api.utils.common import (
    _DEPENDENCY_PROBE_MODULES,
    _get_releases_url,
    _read_local_version,
    _read_min_release_tag,
    _version_gt,
)
from typing import Optional

from fastapi import APIRouter

logger = logging.getLogger("backend.api.utils")

router = APIRouter()


# ============================================================
# OCR GPU(DirectML) 加速可用性检查
# ============================================================
# v0.17.17 起 OCR 默认走 onnxruntime 的 DirectML(DmlExecutionProvider) GPU 加速
# （实测单次推理 92.7ms → 39.8ms）。若本地依赖库仍是标准 onnxruntime（不含 DML
# provider），OnnxOcr 会**静默回退 CPU 推理**（只在 stderr 留一句提示，日志里看不到），
# 表现为调度器跑任务时 CPU 占用呈尖峰状偏高。故此处探测一次并由前端弹窗提示用户
# 前往 Release 覆盖安装 v0.17.17+（依赖库随安装包分发，热更新不携带）。
_OCR_ACCEL_MIN_TAG = "v0.17.17"
_OCR_ACCEL_HINT = (
    f"当前依赖库不支持Ocr GPU加速，请到项目主页下载{_OCR_ACCEL_MIN_TAG}以上的最新Release覆盖安装"
)
_OCR_ACCEL_CACHE: Optional[dict] = None
_OCR_ACCEL_LOCK = threading.Lock()


def _probe_onnxruntime_providers() -> dict:
    """探测 onnxruntime 的可用 providers / 版本 / 发行包名。

    独立成函数便于单测打桩（真实调用会 import onnxruntime，实测 ~0.3s）。

    Returns:
        dict: ``{providers: list[str], version: str, package: str, error: str}``，
              ``error`` 非空表示探测失败（如未安装 onnxruntime）。
    """
    import importlib.util

    info = {"providers": [], "version": "", "package": "", "error": ""}
    try:
        if importlib.util.find_spec("onnxruntime") is None:
            info["error"] = "onnxruntime 未安装"
            return info
    except Exception as e:
        info["error"] = f"onnxruntime 探测失败: {e}"
        return info

    try:
        import onnxruntime  # 重型导入：结果被 check_ocr_accel 缓存，仅执行一次
        info["providers"] = list(onnxruntime.get_available_providers() or [])
        info["version"] = str(getattr(onnxruntime, "__version__", "") or "")
    except Exception as e:
        info["error"] = f"onnxruntime 导入失败: {e}"
        return info

    # 发行包名：只有 onnxruntime-directml 才带 DmlExecutionProvider。
    # 装有 directml 包时 metadata 中 onnxruntime-directml 有版本、onnxruntime 无，
    # 因此按 directml → gpu → 标准 的顺序取第一个可查到的发行包名。
    try:
        import importlib.metadata as md
        for dist in ("onnxruntime-directml", "onnxruntime-gpu", "onnxruntime"):
            try:
                md.version(dist)
                info["package"] = dist
                break
            except Exception:
                continue
    except Exception:
        pass
    return info


def _ocr_accel_enabled() -> bool:
    """读取 [助手设置] OCR加速 开关（默认开启）。"""
    try:
        from backend.services.settings_service import SettingsService
        return SettingsService().getboolean("助手设置", "OCR加速", default=True)
    except Exception:
        return True


def _facade_attr(name: str, fallback):
    """兼容既有测试/调用 patch backend.api.utils.<name> 的门面契约。"""
    pkg = sys.modules.get("backend.api.utils")
    if pkg is not None and hasattr(pkg, name):
        value = getattr(pkg, name)
        if value is not None:
            return value
    return fallback


def _get_accel_cache():
    pkg = sys.modules.get("backend.api.utils")
    if pkg is not None and hasattr(pkg, "_OCR_ACCEL_CACHE"):
        return getattr(pkg, "_OCR_ACCEL_CACHE")
    return _OCR_ACCEL_CACHE


def _set_accel_cache(value) -> None:
    global _OCR_ACCEL_CACHE
    _OCR_ACCEL_CACHE = value
    pkg = sys.modules.get("backend.api.utils")
    if pkg is not None and hasattr(pkg, "_OCR_ACCEL_CACHE"):
        setattr(pkg, "_OCR_ACCEL_CACHE", value)


def _read_ocr_setting(key: str, default: str = "") -> str:
    """读一个 OCR 相关设置项（失败按默认值，不抛异常）。"""
    try:
        from backend.services.settings_service import SettingsService
        value = SettingsService().get("助手设置", key)
        return str(value if value is not None else default)
    except Exception:
        return default


def _ocr_device_summary() -> dict:
    """当前 / 预测的 OCR 加速设备（**不建引擎、不探测**，避免自检把 DML 设备建起来）。

    `device_id` 是 DXGI 枚举序，默认的 0 在双显卡笔记本上通常是核显——这里把
    "设置要求什么" 与 "按硬件推断会选什么" 都报出来，前端/反馈里能一眼看出
    "OCR 是否跑在核显上"。

    Returns:
        dict: {
          ``pref``: 设置里的原始选择（auto / cpu / 下标）
          ``low_memory``: OCR低内存模式是否开启
          ``recommended`` / ``adapters``: 本机适配器（含种类）
          ``predicted``: 按设置+硬件推断的选择（未探测）
          ``engine_loaded`` / ``active``: 引擎已建时的**真实**设备
          ``suggest_discrete``: 当前会走核显但机器上有独显（前端可提示切换）
          ``error``: 采集异常（非空表示这部分信息不可用）
        }
    """
    summary = {
        "pref": None, "low_memory": False, "recommended": None, "adapters": [],
        "predicted": None, "engine_loaded": False, "active": None,
        "suggest_discrete": False, "error": "",
    }
    try:
        from backend.runtime import gpu_adapters as gpu
        device_raw = _read_ocr_setting(gpu.KEY_DEVICE, gpu.DEFAULT_DEVICE_PREF)
        enabled_raw = _read_ocr_setting(gpu.KEY_ENABLED, "True")
        low_raw = _read_ocr_setting(gpu.KEY_LOW_MEMORY, "False")
        pref = gpu.normalize_device_pref(device_raw)
        low_memory = gpu.parse_bool(low_raw)
        adapters = gpu.list_adapters()
        best = gpu.recommend(adapters)
        summary.update({
            "pref": pref,
            "low_memory": low_memory,
            "adapters": [a.as_dict() for a in adapters],
            "recommended": best.as_dict() if best is not None else None,
        })
        # L-08：predicted 复用实际开关优先级（含 OCR加速=False），不再自行推断 GPU。
        predicted_choice = gpu.predict_ocr_device({
            gpu.KEY_ENABLED: enabled_raw,
            gpu.KEY_DEVICE: device_raw,
            gpu.KEY_LOW_MEMORY: low_raw,
        }, adapters)
        summary["predicted"] = predicted_choice.as_dict()
        predicted = summary["predicted"] or {}
        summary["suggest_discrete"] = bool(
            predicted.get("use_gpu")
            and predicted.get("kind") == gpu.KIND_INTEGRATED
            and any(a.kind == gpu.KIND_DISCRETE for a in adapters))
    except Exception as e:
        summary["error"] = f"设备信息采集失败: {type(e).__name__}: {e}"

    # 引擎已加载时报告**真实**设备；未加载时不要 import OnnxOcr（那会拉起 onnxruntime）
    module = sys.modules.get("backend.core.legacy.OnnxOcr")
    if module is not None:
        try:
            status = module.get_ocr_device_status()
            summary["engine_loaded"] = bool(status.get("engine_loaded"))
            summary["active"] = status.get("choice")
        except Exception as e:
            summary["error"] = (summary["error"] + "；" if summary["error"] else "") + (
                f"引擎状态读取失败: {type(e).__name__}: {e}")
    return summary


def _copy_accel_result(result: dict) -> dict:
    """返回探测结果副本（``providers`` 是可变列表，避免调用方修改污染缓存）。"""
    out = dict(result)
    out["providers"] = list(result.get("providers") or [])
    device = result.get("device")
    if isinstance(device, dict):
        out["device"] = dict(device)
        out["device"]["adapters"] = [dict(a) for a in device.get("adapters") or []]
    return out


def check_ocr_accel(refresh: bool = False) -> dict:
    """OCR GPU(DirectML) 加速可用性检查（结果缓存，避免重复重型导入）。

    Returns:
        dict: {
          ``supported``: DML provider 是否可用（依赖库能力）；
          ``enabled``: [助手设置] OCR加速 开关；
          ``needs_notice``: 是否需要前端弹窗提示（依赖库不支持 GPU 加速）；
          ``reason``: ok / no_dml_provider / not_installed / disabled_by_setting；
          ``providers`` / ``onnxruntime_version`` / ``package``: 探测详情（供反馈定位）；
          ``min_release_tag``: 满足 GPU 加速的最低 Release 版本；
          ``message``: 面向用户的提示（``needs_notice`` 时非空）。
        }
    """
    global _OCR_ACCEL_CACHE
    cache_value = _get_accel_cache()
    if cache_value is not None and not refresh:
        return _copy_accel_result(cache_value)

    with _OCR_ACCEL_LOCK:
        cache_value = _get_accel_cache()
        if cache_value is not None and not refresh:
            return _copy_accel_result(cache_value)

        probe_fn = _facade_attr("_probe_onnxruntime_providers",
                                _probe_onnxruntime_providers)
        enabled_fn = _facade_attr("_ocr_accel_enabled", _ocr_accel_enabled)
        probe = probe_fn()
        enabled = enabled_fn()
        supported = "DmlExecutionProvider" in probe["providers"]

        if probe["error"]:
            reason, message = "not_installed", ""
        elif not supported:
            reason, message = "no_dml_provider", _OCR_ACCEL_HINT
        elif not enabled:
            reason, message = "disabled_by_setting", ""
        else:
            reason, message = "ok", ""

        result = {
            "supported": supported,
            "enabled": enabled,
            "needs_notice": reason == "no_dml_provider",
            "reason": reason,
            "providers": probe["providers"],
            "onnxruntime_version": probe["version"],
            "package": probe["package"],
            "min_release_tag": _OCR_ACCEL_MIN_TAG,
            "message": message,
            # 设备级信息：包里有 DML ≠ OCR 真的跑在独显上（device_id=0 可能是核显，
            # 甚至可能是软件适配器而静默回落 CPU）
            "device": _ocr_device_summary(),
        }
        _set_accel_cache(result)

        if reason == "no_dml_provider":
            logger.warning(
                "OCR GPU加速不可用：onnxruntime 发行包=%s providers=%s，OCR 将回退 CPU "
                "推理（CPU 占用升高呈尖峰）。%s",
                probe["package"] or "未知", probe["providers"], _OCR_ACCEL_HINT)
        elif reason == "ok":
            device = result["device"] or {}
            predicted = device.get("predicted") or {}
            logger.info(
                "OCR GPU加速可用：providers=%s package=%s version=%s；设备=%s",
                probe["providers"], probe["package"] or "未知",
                probe["version"] or "未知",
                predicted.get("name") or predicted.get("reason") or "未知")
            if device.get("suggest_discrete"):
                logger.warning(
                    "OCR 当前会走核显（%s），本机存在独显（%s）："
                    "可在「全局设置 → OCR加速设备」改为自动或指定独显",
                    predicted.get("name"), device.get("recommended", {}).get("name"))
        else:
            logger.warning("OCR GPU加速检查异常：reason=%s enabled=%s error=%s",
                           reason, enabled, probe["error"] or "-")
        return _copy_accel_result(result)



def check_dependency(include_ocr: bool = False) -> dict:
    """依赖健康检查：本 commit 所需依赖库版本是否满足 + 关键 Python 依赖是否缺失。

    用于：①调度器启动前硬拦截（不满足禁止启动，防止因代码依赖新依赖库导致任务恶性 BUG）；
         ②前端启动时弹窗提示用户前往 Release 下载完整安装包。

    Args:
        include_ocr: 是否附带 OCR GPU(DirectML) 加速可用性检查（``ocr_accel`` 字段）。
            OCR 探测会 import onnxruntime（实测 ~0.3s，结果缓存），因此仅前端启动检查
            走 ``True``；调度器启动拦截等高频路径保持 ``False``，避免多余的重型导入。
    """
    import importlib.util

    local_version = _read_local_version()
    required_tag, required_version = _read_min_release_tag()
    deprecated = (
        bool(required_version)
        and bool(local_version)
        and _version_gt(required_version, local_version)
    )

    missing_modules = []
    for mod_name in _DEPENDENCY_PROBE_MODULES:
        try:
            spec = importlib.util.find_spec(mod_name)
            if spec is None:
                missing_modules.append(mod_name)
        except (ImportError, AttributeError):
            missing_modules.append(mod_name)
        except Exception:
            # 其余异常（模块自身初始化报错等）不归类为缺失，避免误报
            pass

    result = {
        "ok": not deprecated and not missing_modules,
        "deprecated": deprecated,
        "local_version": local_version,
        "required_tag": required_tag,
        "required_version": required_version,
        "missing_modules": missing_modules,
        "release_url": _get_releases_url(),
    }
    if include_ocr:
        # OCR GPU 加速可用性（不参与 ok 判定：不可用时 OCR 自动走 CPU 兜底，功能不受影响，
        # 只影响性能与 CPU 占用，故单独一项由前端弹窗提示）
        result["ocr_accel"] = check_ocr_accel()
    return result
