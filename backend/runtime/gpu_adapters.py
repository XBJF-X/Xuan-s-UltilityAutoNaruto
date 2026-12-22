# -*- coding: utf-8 -*-
"""OCR 加速设备发现与选择（DirectML / DXGI）。

背景
----
`OnnxOcr` 过去固定传 ``gpu_id=0``，而 DirectML 的 ``device_id`` 就是 **DXGI 枚举序**
（见 onnxruntime 文档 DirectML EP：*"The device ID corresponds to the enumeration order
of hardware adapters as given by IDXGIFactory::EnumAdapters. A device_id of 0 always
corresponds to the default adapter, which is typically the primary display GPU ... in
systems with multiple GPU's, the primary display (GPU 0) is often not the most
performant one"*）。

也就是说 ``0`` 通常是"接主显示、省电优先"的那块——双显卡笔记本上一般就是 **核显**；
装了 ToDesk / GameViewer / MuMu 虚拟显示适配器的机器上，下标还可能落到**虚拟适配器**。
更糟的是把 ``device_id`` 指到软件适配器时，onnxruntime 会**静默回落 CPU**
（本机实测 ``device_id=4`` → ``get_providers() == ['CPUExecutionProvider']``，
单次推理 173ms vs 17ms），而旧自检只看"包装里有没有 DmlExecutionProvider"。

本模块负责：
1. :func:`list_adapters` 用 ctypes 枚举 DXGI 适配器（**与 DirectML 的 device_id 同序**，
   这是唯一可靠的对齐方式；WMI / Win32_VideoController 的顺序不可靠，
   而且本机实测名字都可能是错的——DXGI 报 GTX 1050 Ti、nvidia-smi 报 RTX 3080）；
2. :func:`classify` 按 vendor / flags / 显存分类，**不依赖名字**（名字只作白名单兜底）；
3. :func:`recommend` 推荐独显 → 核显 → 无；
4. :func:`probe_dml` 真建一次会话并检查 ``get_providers()``（枚举成功 ≠ DML 能用）；
5. :func:`resolve_ocr_device` 结合 ``[助手设置]``（OCR加速 / OCR加速设备 /
   OCR低内存模式）给出最终选择，探测结果按"适配器指纹"缓存到
   ``log/ocr_devices.json``（带 7 天 TTL），避免每次启动都建会话。

设计约束
--------
- 不新增第三方依赖（只用 ctypes 调系统 dxgi.dll）；
- 任何异常都降级为"按 device_id=0 或 CPU"并 WARNING，绝不阻断 OCR；
- 只在**第一次真要 OCR 时**调用（`get_shared_onnx_ocr` 内），不阻塞程序启动。
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import os
import platform
import time
import uuid
from ctypes import POINTER, byref, c_void_p, c_size_t, c_uint, wintypes
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from backend.runtime.gpu_probe_client import probe_dml_isolated

logger = logging.getLogger("OCRDevice")

# ===== 设置键（[助手设置]）=====
SETTING_SECTION = "助手设置"
KEY_ENABLED = "OCR加速"
KEY_DEVICE = "OCR加速设备"
KEY_LOW_MEMORY = "OCR低内存模式"
DEFAULT_DEVICE_PREF = "auto"

# ===== 适配器种类 =====
KIND_DISCRETE = "discrete"      # 独立显卡（推荐）
KIND_INTEGRATED = "integrated"  # 核显
KIND_VIRTUAL = "virtual"        # 虚拟显示适配器（ToDesk/GameViewer/MuMu…）
KIND_SOFTWARE = "software"      # 软件光栅化（Microsoft Basic Render Driver）
KIND_UNKNOWN = "unknown"

# 虚拟显示/远程桌面驱动名（小写子串）。名字不可靠，只作兜底判据。
_VIRTUAL_NAME_HINTS = (
    "virtual display", "virtual adapter", "indirect display", "basic render",
    "todesk", "gameviewer", "mumu", "parsec", "oray", "sunlogin", "向日葵",
    "virtualbox", "vmware", "hyper-v", "remote display",
)

# 厂商 ID
VENDOR_NVIDIA = 0x10DE
VENDOR_AMD = 0x1002
VENDOR_AMD_ALT = 0x1022
VENDOR_INTEL = 0x8086
VENDOR_MICROSOFT = 0x1414

# 独显判据：显存 >= 512MB（核显的 DedicatedVideoMemory 通常是 0 或 128MB）
_DISCRETE_MIN_VRAM = 512 * 1024 * 1024

# DXGI_ADAPTER_FLAG_SOFTWARE
_DXGI_ADAPTER_FLAG_SOFTWARE = 0x2

# 探测结果缓存
_CACHE_TTL_SECONDS = 7 * 24 * 3600
PROBE_FAILURE_TTL_SECONDS = 300.0
CACHE_SCHEMA_VERSION = 2

# ---------------- DirectML provider 常量 ----------------
PROVIDER_DML = "DmlExecutionProvider"
PROVIDER_CPU = "CPUExecutionProvider"


# 适配器种类 → 中文（下拉框/日志共用）
_KIND_CN = {
    KIND_DISCRETE: "独显",
    KIND_INTEGRATED: "核显",
    KIND_VIRTUAL: "虚拟显示",
    KIND_SOFTWARE: "软件渲染",
    KIND_UNKNOWN: "未知",
}


@dataclass(frozen=True)
class GpuAdapter:
    """一个 DXGI 适配器（``index`` 即 DirectML 的 ``device_id``）。"""

    index: int
    name: str
    vendor_id: int
    device_id: int
    dedicated_vram: int
    shared_system: int
    flags: int
    kind: str

    @property
    def vram_mb(self) -> int:
        return int(self.dedicated_vram // (1024 * 1024))

    def as_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["vram_mb"] = self.vram_mb
        return data

    def label(self) -> str:
        """下拉框/日志里展示的一行文字。"""
        kind_cn = _KIND_CN.get(self.kind, self.kind)
        vram = f"{self.vram_mb}MB" if self.dedicated_vram else "共享内存"
        return f"#{self.index} {self.name}（{kind_cn}，{vram}）"


# ======================================================================
# DXGI 枚举（ctypes）
# ======================================================================

class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _DXGI_ADAPTER_DESC1(ctypes.Structure):
    _fields_ = [
        ("Description", ctypes.c_wchar * 128),
        ("VendorId", c_uint),
        ("DeviceId", c_uint),
        ("SubSysId", c_uint),
        ("Revision", c_uint),
        ("DedicatedVideoMemory", c_size_t),
        ("DedicatedSystemMemory", c_size_t),
        ("SharedSystemMemory", c_size_t),
        ("AdapterLuid", _LUID),
        ("Flags", c_uint),
    ]


def _com_method(obj, index: int, restype, *argtypes):
    """取 COM 对象的第 index 个 vtable 方法并设置原型。"""
    vtable = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
    proto = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)
    return proto(vtable[index])


def _enum_dxgi_adapters() -> List[GpuAdapter]:
    """枚举 DXGI 适配器（失败抛异常，由 list_adapters 兜底）。"""
    dxgi = ctypes.WinDLL("dxgi.dll")
    factory = c_void_p()
    iid = _GUID()
    raw = uuid.UUID("770aae78-f26f-4dba-a829-253c83d1b387").bytes_le  # IID_IDXGIFactory1
    ctypes.memmove(byref(iid), raw, len(raw))
    hr = dxgi.CreateDXGIFactory1(byref(iid), byref(factory))
    if hr != 0 or not factory.value:
        raise OSError(f"CreateDXGIFactory1 失败 hr=0x{hr & 0xFFFFFFFF:08X}")

    adapters: List[GpuAdapter] = []
    try:
        # IDXGIFactory1::EnumAdapters1 = vtable[12]
        enum_adapters1 = _com_method(factory, 12, ctypes.c_long, c_uint,
                                     POINTER(c_void_p))
        index = 0
        while True:
            adapter = c_void_p()
            if enum_adapters1(factory, index, byref(adapter)) != 0 or not adapter.value:
                break
            desc = _DXGI_ADAPTER_DESC1()
            try:
                # IDXGIAdapter1::GetDesc1 = vtable[10]
                get_desc1 = _com_method(adapter, 10, ctypes.c_long,
                                        POINTER(_DXGI_ADAPTER_DESC1))
                if get_desc1(adapter, byref(desc)) == 0:
                    adapters.append(GpuAdapter(
                        index=index,
                        name=str(desc.Description or "").strip() or f"适配器#{index}",
                        vendor_id=int(desc.VendorId),
                        device_id=int(desc.DeviceId),
                        dedicated_vram=int(desc.DedicatedVideoMemory),
                        shared_system=int(desc.SharedSystemMemory),
                        flags=int(desc.Flags),
                        kind=KIND_UNKNOWN,
                    ))
            finally:
                # IDXGIAdapter::Release = vtable[2]
                _com_method(adapter, 2, ctypes.c_ulong)(adapter)
            index += 1
    finally:
        _com_method(factory, 2, ctypes.c_ulong)(factory)
    return adapters


def classify(adapter: GpuAdapter) -> str:
    """按 vendor / flags / 显存判断适配器种类（名字只作兜底）。"""
    name = (adapter.name or "").lower()
    if adapter.flags & _DXGI_ADAPTER_FLAG_SOFTWARE \
            or adapter.vendor_id == VENDOR_MICROSOFT:
        return KIND_SOFTWARE
    if any(hint in name for hint in _VIRTUAL_NAME_HINTS):
        return KIND_VIRTUAL
    if adapter.vendor_id == VENDOR_INTEL:
        return KIND_INTEGRATED
    if adapter.vendor_id in (VENDOR_NVIDIA, VENDOR_AMD, VENDOR_AMD_ALT):
        return KIND_DISCRETE if adapter.dedicated_vram >= _DISCRETE_MIN_VRAM \
            else KIND_INTEGRATED
    return KIND_DISCRETE if adapter.dedicated_vram >= _DISCRETE_MIN_VRAM \
        else KIND_UNKNOWN


def list_adapters() -> List[GpuAdapter]:
    """枚举本机 DXGI 适配器（含种类）；失败返回空列表并 WARNING。"""
    if os.name != "nt":
        return []
    try:
        raw = _enum_dxgi_adapters()
    except Exception as e:
        logger.warning("DXGI 适配器枚举失败（OCR 将按 device_id=0 或 CPU 运行）: %s", e)
        return []
    out = []
    for adapter in raw:
        kind = classify(adapter)
        out.append(GpuAdapter(
            index=adapter.index, name=adapter.name, vendor_id=adapter.vendor_id,
            device_id=adapter.device_id, dedicated_vram=adapter.dedicated_vram,
            shared_system=adapter.shared_system, flags=adapter.flags, kind=kind))
    logger.debug("DXGI 适配器: %s", [a.label() for a in out])
    return out


def recommend(adapters: List[GpuAdapter]) -> Optional[GpuAdapter]:
    """推荐一块适配器：独显（显存最大）→ 核显（显存最大）→ None。

    虚拟显示 / 软件渲染适配器**永不推荐**（它们要么回落 CPU，要么极慢）。
    """
    usable = [a for a in adapters
              if a.kind not in (KIND_SOFTWARE, KIND_VIRTUAL, KIND_UNKNOWN)]
    discrete = [a for a in usable if a.kind == KIND_DISCRETE]
    if discrete:
        return max(discrete, key=lambda a: (a.dedicated_vram, -a.index))
    integrated = [a for a in usable if a.kind == KIND_INTEGRATED]
    if integrated:
        return max(integrated, key=lambda a: (a.dedicated_vram, a.shared_system, -a.index))
    return None


# ======================================================================
# DirectML 探测
# ======================================================================

def _det_model_path() -> Optional[str]:
    try:
        from backend.utils import get_real_path
        path = Path(get_real_path("bin/ppocrv5/det.onnx"))
        return str(path) if path.is_file() else None
    except Exception as e:
        logger.debug("定位 det.onnx 失败: %s", e)
        return None


def _probe_dml_session(index: int, model_path: Optional[str] = None):
    """建一次 DirectML 会话并返回 `(是否真的尝试过, providers)`。

    - 缺 det.onnx / 缺 onnxruntime / 包装里没有 DML → `(False, None)`（**未尝试**，不应记成失败）
    - 建会话抛异常 → `(True, None)`（尝试了但失败）
    - 成功 → `(True, [providers...])`

    只做探测本身，不写计数/缓存（worker 子进程里也用这个，避免副作用）。
    """
    model = model_path or _det_model_path()
    if not model:
        logger.debug("缺少 det.onnx，跳过 DirectML 探测（按不可用处理）")
        return False, None
    try:
        import onnxruntime
    except Exception as e:
        logger.warning("onnxruntime 不可用，跳过 OCR GPU 探测: %s", e)
        return False, None
    if PROVIDER_DML not in (onnxruntime.get_available_providers() or []):
        return False, None
    try:
        options = onnxruntime.SessionOptions()
        options.log_severity_level = 3
        session = onnxruntime.InferenceSession(
            model, options,
            providers=[(PROVIDER_DML, {"device_id": int(index)}), PROVIDER_CPU])
        providers = list(session.get_providers() or [])
        del session
        return True, providers
    except Exception as e:
        logger.warning("OCR 加速设备 #%d 探测失败: %s", int(index), e)
        return True, None


def probe_dml(index: int, model_path: Optional[str] = None) -> bool:
    """真建一次 DirectML 会话，确认该 device_id 上的 DML provider **真的生效**。

    为什么必须做：`device_id` 指向软件适配器/不存在的下标时，onnxruntime 只会在
    stderr 打一句 EP Error 然后**静默回落 CPU**，会话照样建成功、`get_providers()`
    里却没有 DML——只看"包里有 DmlExecutionProvider"是发现不了的。

    Returns:
        True=DML 在该适配器上可用；False=不可用（调用方应回落 CPU 或其他适配器）
    """
    attempted, providers = _probe_dml_session(index, model_path)
    if not attempted:
        return False
    ok = bool(providers) and PROVIDER_DML in providers
    if not ok:
        logger.warning(
            "OCR 加速设备 #%d 上 DirectML 未生效（onnxruntime 静默回落 CPU，实际 providers=%s）",
            int(index), providers or [])
    _record_probe(index, ok)
    return ok


def _record_probe(index: int, ok: bool) -> None:
    """记录一次真实 DirectML 探测（计数 + 事件采样）；失败只留痕，不影响探测结果。"""
    try:
        from backend.runtime import runtime_stats
        runtime_stats.note_probe(index, ok)
        runtime_stats.emit_event("probe:dml", f"index=#{int(index)} ok={bool(ok)}")
    except Exception as e:
        logger.debug("记录 OCR 探测失败（忽略）: %s", e)


# ======================================================================
# 选择结果
# ======================================================================

@dataclass(frozen=True)
class OcrDeviceChoice:
    """OCR 最终使用的推理设备。"""

    use_gpu: bool
    index: Optional[int]
    name: str
    kind: str
    reason: str
    detail: str = ""

    def label(self) -> str:
        if not self.use_gpu:
            if self.reason == "unprobed":
                return "未探测（首次 OCR 或点『重新探测』时解析）"
            return f"CPU（原因={self.reason}）"
        kind_cn = _KIND_CN.get(self.kind, self.kind)
        source_cn = {
            "auto": "自动",
            "user_pick": "用户指定",
            "fallback": "回退",
        }.get(self.reason, self.reason)
        return f"#{self.index} {self.name}（{kind_cn}，来源={source_cn}）"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "use_gpu": self.use_gpu,
            "index": self.index,
            "name": self.name,
            "kind": self.kind,
            "reason": self.reason,
            "detail": self.detail,
            "label": self.label(),
        }


def _cpu_choice(reason: str, detail: str = "") -> OcrDeviceChoice:
    return OcrDeviceChoice(False, None, "CPU", "cpu", reason, detail)


def _gpu_choice(adapter: GpuAdapter, reason: str) -> OcrDeviceChoice:
    return OcrDeviceChoice(True, adapter.index, adapter.name, adapter.kind, reason)


# ---------------- 设置读取 ----------------

def _read_settings() -> Dict[str, str]:
    """读 [助手设置] 的三个键（读失败按默认值，不抛异常）。"""
    values = {KEY_ENABLED: "True", KEY_DEVICE: DEFAULT_DEVICE_PREF,
              KEY_LOW_MEMORY: "False"}
    try:
        from backend.services.settings_service import SettingsService
        service = SettingsService()
        values[KEY_ENABLED] = str(service.get(SETTING_SECTION, KEY_ENABLED) or "True")
        values[KEY_DEVICE] = str(service.get(SETTING_SECTION, KEY_DEVICE)
                               or DEFAULT_DEVICE_PREF)
        values[KEY_LOW_MEMORY] = str(service.get(SETTING_SECTION, KEY_LOW_MEMORY) or "False")
    except Exception as e:
        logger.debug("读取 OCR 设备设置失败，按默认值处理: %s", e)
    return values


def parse_bool(value: Any, default: bool = False) -> bool:
    text = str(value or "").strip().lower()
    if text in ("1", "true", "yes", "y", "on", "是", "开"):
        return True
    if text in ("0", "false", "no", "n", "off", "否", "关", ""):
        return default if text == "" else False
    return default


def normalize_device_pref(value: Any) -> str:
    """把设置值规范成 ``auto`` / ``cpu`` / 十进制下标字符串。"""
    text = str(value or "").strip().lower()
    if not text:
        return DEFAULT_DEVICE_PREF
    if text in ("auto", "自动"):
        return DEFAULT_DEVICE_PREF
    if text in ("cpu", "none", "off", "不用gpu", "不用 gpu"):
        return "cpu"
    if text.isdigit():
        return str(int(text))
    return DEFAULT_DEVICE_PREF


# ---------------- 探测结果缓存 ----------------

_driver_cache: Optional[str] = None


def _driver_fingerprint() -> str:
    """驱动/系统稳定指纹：驱动更新后探测缓存失效（拿不到时用系统版本兜底）。"""
    parts: List[str] = []
    try:
        import winreg  # type: ignore[import-not-found]
        base = (r"SYSTEM\CurrentControlSet\Control\Class"
                r"\{4d36e968-e325-11ce-bfc1-08002be10318}")
        try:
            root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base)
        except OSError:
            root = None
        if root is not None:
            with root:
                idx = 0
                while True:
                    try:
                        name = winreg.EnumKey(root, idx)
                    except OSError:
                        break
                    idx += 1
                    if not str(name).isdigit():
                        continue
                    try:
                        with winreg.OpenKey(root, name) as sub:
                            vals = []
                            for value_name in ("DriverDesc", "DriverVersion",
                                               "ProviderName"):
                                try:
                                    val, _typ = winreg.QueryValueEx(sub, value_name)
                                    vals.append(str(val))
                                except OSError:
                                    vals.append("")
                            if any(vals):
                                parts.append("|".join(vals))
                    except OSError:
                        continue
    except Exception as e:
        logger.debug("读取显卡驱动版本失败（按系统信息兜底）: %s", e)
    if not parts:
        try:
            parts.append(platform.platform())
            parts.append(str(platform.version()))
        except Exception:
            parts.append("unknown-driver")
    digest = hashlib.sha1("\n".join(sorted(parts)).encode("utf-8")).hexdigest()
    return digest[:20]


def _cache_identity() -> Dict[str, Any]:
    return {"cache_version": CACHE_SCHEMA_VERSION,
            "driver": _driver_fingerprint()}


def _cache_compatible(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    return (data.get("cache_version") == CACHE_SCHEMA_VERSION
            and data.get("driver") == _driver_fingerprint())

def _cache_file() -> Optional[Path]:
    try:
        from backend.utils import get_real_path
        return Path(get_real_path("log")) / "ocr_devices.json"
    except Exception as e:
        logger.debug("定位缓存文件失败: %s", e)
        return None


def fingerprint(adapters: List[GpuAdapter], pref: str) -> str:
    """适配器指纹：换卡/换驱动/改设置都会变，从而触发重新探测。"""
    try:
        import onnxruntime
        ort_version = str(getattr(onnxruntime, "__version__", ""))
    except Exception:
        ort_version = ""
    parts = [f"{a.index}|{a.name}|{a.vendor_id}|{a.device_id}|"
             f"{a.dedicated_vram}|{a.flags}" for a in adapters]
    payload = ("||".join(parts) + f"||pref={pref}||ort={ort_version}"
               f"||driver={_driver_fingerprint()}")
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


# 探测结果内存缓存：{fingerprint: {"0": {"ok": True, "at": ...}, ...}}
# 落盘与内存共用同一个 log/ocr_devices.json；**探测结果不过期**（拍板），
# 只有 fingerprint 变化（适配器集合 / pref / onnxruntime 版本）或用户点「重新探测」才失效。
_probe_mem: Dict[str, Dict[str, Dict[str, Any]]] = {}


def _read_cache_json() -> Optional[Dict[str, Any]]:
    """读缓存文件（不看 TTL，供探测结果复用）。"""
    path = _cache_file()
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.debug("读取 OCR 设备缓存失败（忽略）: %s", e)
        return None
    return data if isinstance(data, dict) else None


def _load_probe_map(fp: str) -> Dict[str, Dict[str, Any]]:
    """落盘的探测结果（按 fingerprint 校验；**永不过期**）。"""
    data = _read_cache_json()
    if not data or data.get("fingerprint") != fp or not _cache_compatible(data):
        return {}
    probes = data.get("dml_probe")
    if not isinstance(probes, dict):
        return {}
    return _filter_probe_records(
        {str(k): v for k, v in probes.items() if isinstance(v, dict)})


def _save_probe_map(fp: str, probes: Dict[str, Dict[str, Any]]) -> None:
    """把探测结果合并写回缓存文件（保留 choice 字段；原子写）。"""
    path = _cache_file()
    if path is None:
        return
    try:
        data = _read_cache_json() or {}
        if data.get("fingerprint") != fp or not _cache_compatible(data):
            data = {"fingerprint": fp, "at": time.time()}
        data.update(_cache_identity())
        data["dml_probe"] = probes
        data.setdefault("at", time.time())
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as e:
        logger.debug("写入 OCR 探测缓存失败（忽略）: %s", e)


def _probe_map(fp: str) -> Dict[str, Dict[str, Any]]:
    """取探测结果：先内存，再落盘（并回填内存）。"""
    cached = _probe_mem.get(fp)
    if cached is not None:
        filtered = _filter_probe_records(dict(cached))
        _probe_mem[fp] = dict(filtered)
        return filtered
    probes = _load_probe_map(fp)
    _probe_mem[fp] = dict(probes)
    return probes


def _filter_probe_records(probes: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """成功结论可复用；失败结论有有限 TTL（超时可自动重探），未知不入缓存。"""
    now = time.time()
    out: Dict[str, Dict[str, Any]] = {}
    for key, record in probes.items():
        if not isinstance(record, dict):
            continue
        ok = record.get("ok")
        if ok is True:
            out[str(key)] = record
        elif ok is False:
            try:
                age = now - float(record.get("at") or 0.0)
            except (TypeError, ValueError):
                age = 1e18
            if age <= PROBE_FAILURE_TTL_SECONDS:
                out[str(key)] = record
    return out


def _remember_probe(fp: str, index: int, ok: bool,
                    providers: Optional[Sequence[str]] = None) -> None:
    """记住一次真实探测结论（内存 + 落盘）。"""
    if ok is None:
        return
    try:
        idx = str(int(index))
    except (TypeError, ValueError):
        return
    probes = dict(_probe_map(fp))
    probes[idx] = {
        "ok": bool(ok), "at": time.time(),
        "status": "ok" if ok else "failed",
        "providers": list(providers or []),
    }
    _probe_mem[fp] = probes
    _save_probe_map(fp, probes)


def _choice_from_probes(adapters: List[GpuAdapter], pref: str,
                        probes: Dict[str, Dict[str, Any]]) -> Optional[OcrDeviceChoice]:
    """用"已探测结论"直接给出选择（**不建任何会话**）；无结论返回 None。"""
    if not probes:
        return None
    ok_indexes = set()
    for key, value in probes.items():
        if not isinstance(value, dict) or not value.get("ok"):
            continue
        try:
            ok_indexes.add(int(key))
        except (TypeError, ValueError):
            continue
    if not ok_indexes:
        order = _probe_order(adapters, pref)
        # M-31：只有 _probe_order 中所有可用适配器都已有明确结论时才判 CPU；
        # 还有未探测适配器则交给 _pick_and_probe 继续，不能提前写死失败。
        order_keys = [str(a.index) for a in order]
        if any((k not in probes
                or not isinstance(probes.get(k), dict)
                or probes[k].get("ok") not in (True, False))
               for k in order_keys):
            return None
        return _cpu_choice("dml_probe_failed", "已探测的适配器上 DirectML 均不可用（缓存结论）")
    if pref.isdigit() and int(pref) in ok_indexes:
        adapter = next((a for a in adapters if a.index == int(pref)), None)
        if adapter is not None:
            return _gpu_choice(adapter, "user_pick")
    best = recommend(adapters)
    if best is not None and best.index in ok_indexes:
        return _gpu_choice(best, "auto" if pref == DEFAULT_DEVICE_PREF else "fallback")
    adapter = next((a for a in adapters if a.index in ok_indexes), None)
    if adapter is not None:
        return _gpu_choice(adapter, "fallback")
    return _cpu_choice("no_usable_adapter", "已探测可用的下标不在当前适配器列表内")


def _load_cache(fp: str) -> Optional[Dict[str, Any]]:
    path = _cache_file()
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.debug("读取 OCR 设备缓存失败（忽略）: %s", e)
        return None
    if (not isinstance(data, dict) or data.get("fingerprint") != fp
            or not _cache_compatible(data)):
        return None
    saved_at = float(data.get("at") or 0)
    if time.time() - saved_at > _CACHE_TTL_SECONDS:
        logger.debug("OCR 设备缓存已过期，重新探测")
        return None
    return data


def _save_cache(fp: str, choice: OcrDeviceChoice) -> None:
    path = _cache_file()
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"fingerprint": fp, "at": time.time(),
                   "choice": choice.as_dict(), **_cache_identity()}
        # 保留已探测结论（永不过期的那部分），避免写 choice 时把它抹掉
        existing = _read_cache_json() or {}
        if (existing.get("fingerprint") == fp and _cache_compatible(existing)
                and isinstance(existing.get("dml_probe"), dict)):
            payload["dml_probe"] = existing["dml_probe"]
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as e:
        logger.debug("写入 OCR 设备缓存失败（忽略）: %s", e)


def clear_cache() -> None:
    """删除探测缓存（设置页点"重新探测"时用）：内存 + 落盘一起清。"""
    _probe_mem.clear()
    global _driver_cache
    _driver_cache = None
    path = _cache_file()
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except Exception as e:
        logger.debug("删除 OCR 设备缓存失败（忽略）: %s", e)


# ---------------- 解析 ----------------

def resolve_ocr_device(force_probe: bool = False,
                       allow_probe: bool = True) -> OcrDeviceChoice:
    """结合设置与硬件给出最终 OCR 设备选择（带缓存，失败一律回落 CPU）。

    优先级（与 DefaultSetting.ini 的注释一致）：
    ``OCR低内存模式`` → ``OCR加速=False`` → ``OCR加速设备=cpu`` → 指定下标 →
    ``auto``（推荐独显 → 核显 → CPU）。
    """
    settings = _read_settings()
    if parse_bool(settings[KEY_LOW_MEMORY]):
        return _cpu_choice("low_memory", "[助手设置] OCR低内存模式=True")
    if not parse_bool(settings[KEY_ENABLED], default=True):
        return _cpu_choice("disabled_by_setting", "[助手设置] OCR加速=False")
    pref = normalize_device_pref(settings[KEY_DEVICE])
    if pref == "cpu":
        return _cpu_choice("user_cpu", "用户在设置里选择用 CPU")

    adapters = list_adapters()
    if not adapters:
        # 枚举失败：保持旧行为（device_id=0），至少不比修复前更差
        return OcrDeviceChoice(True, 0, "默认适配器", KIND_UNKNOWN,
                               "enumerate_failed", "DXGI 枚举失败，沿用 device_id=0")
    if pref.isdigit() and int(pref) not in {a.index for a in adapters}:
        # 指定的下标不存在（换卡/换机器后设置里的旧编号）：按 auto 处理并留痕
        logger.warning("OCR 加速设备设置 #%s 不存在（本机只有 %s），按 auto 处理",
                       pref, "、".join(f"#{a.index}" for a in adapters))
        pref = DEFAULT_DEVICE_PREF

    fp = fingerprint(adapters, pref)
    if not force_probe:
        cached = _load_cache(fp)
        if cached:
            choice = _choice_from_cache(cached.get("choice") or {})
            if choice is not None:
                logger.debug("OCR 加速设备（缓存）: %s", choice.label())
                return choice

    # 复用"已探测结论"：这一步**不建任何会话**（设置页只枚举、或上次已探过）
    probes = _probe_map(fp)
    from_probes = _choice_from_probes(adapters, pref, probes)
    if from_probes is not None and not force_probe:
        logger.debug("OCR 加速设备（探测缓存）: %s", from_probes.label())
        _save_cache(fp, from_probes)
        return from_probes
    if not allow_probe:
        return _cpu_choice(
            "unprobed",
            "尚未探测（设置页只做枚举；首次 OCR 或点『重新探测』时才真正建会话）")

    choice = _pick_and_probe(adapters, pref, use_cache=not force_probe)
    # M-31/M-33：只有完整探测结论才写最终 choice；隔离探测不可用/超时是未知，
    # 不固化 CPU 结论，下次可重试。
    if choice.reason not in ("probe_unavailable", "unprobed"):
        _save_cache(fp, choice)
    return choice


def _choice_from_cache(data: Dict[str, Any]) -> Optional[OcrDeviceChoice]:
    try:
        use_gpu = bool(data.get("use_gpu"))
        index = data.get("index")
        return OcrDeviceChoice(
            use_gpu=use_gpu,
            index=int(index) if index is not None else None,
            name=str(data.get("name") or ""),
            kind=str(data.get("kind") or KIND_UNKNOWN),
            reason=str(data.get("reason") or "cache"),
            detail=str(data.get("detail") or ""),
        )
    except Exception as e:
        logger.debug("OCR 设备缓存内容非法（忽略）: %s", e)
        return None


def _probe_order(adapters: List[GpuAdapter], pref: str) -> List[GpuAdapter]:
    """候选探测顺序：指定下标优先，其次推荐项，再退到其他可用适配器。"""
    order: List[GpuAdapter] = []
    by_index = {a.index: a for a in adapters}
    if pref.isdigit() and int(pref) in by_index:
        order.append(by_index[int(pref)])
    best = recommend(adapters)
    if best is not None and best not in order:
        order.append(best)
    for adapter in adapters:
        if adapter.kind in (KIND_SOFTWARE, KIND_VIRTUAL, KIND_UNKNOWN):
            continue
        if adapter not in order:
            order.append(adapter)
    return order


def _pick_and_probe(adapters: List[GpuAdapter],
                    pref: str, *, use_cache: bool = True) -> OcrDeviceChoice:
    order = _probe_order(adapters, pref)
    if not order:
        return _cpu_choice("no_usable_adapter", "没有可用的 GPU 适配器（只有虚拟/软件适配器）")
    fp = fingerprint(adapters, pref)
    known = _probe_map(fp) if use_cache else {}
    unknown_indexes: List[int] = []
    for adapter in order:
        key = str(adapter.index)
        record = known.get(key)
        if record is not None and record.get("ok") is True:
            reason = "user_pick" if (pref.isdigit()
                                     and int(pref) == adapter.index) \
                else ("auto" if pref == DEFAULT_DEVICE_PREF else "fallback")
            return _gpu_choice(adapter, reason)
        if record is not None and record.get("ok") is False:
            continue
        ok = probe_dml_isolated(adapter.index)
        if ok is None:
            if _ocr_worker_explicit_off():
                # 仅显式 OCR子进程=off 的配置允许父进程探测/建 DML
                ok = probe_dml(adapter.index)
                if ok is False:
                    _remember_probe(fp, adapter.index, False)
                    known[key] = {"ok": False}
                    continue
                if ok is True:
                    reason = "user_pick" if (pref.isdigit()
                                             and int(pref) == adapter.index) \
                        else ("auto" if pref == DEFAULT_DEVICE_PREF else "fallback")
                    return _gpu_choice(adapter, reason)
            unknown_indexes.append(adapter.index)
            continue
        _record_probe(adapter.index, ok)
        _remember_probe(fp, adapter.index, ok)
        known[key] = {"ok": bool(ok)}
        if ok:
            reason = "user_pick" if (pref.isdigit() and int(pref) == adapter.index) \
                else ("auto" if pref == DEFAULT_DEVICE_PREF else "fallback")
            return _gpu_choice(adapter, reason)
    if unknown_indexes:
        idx_text = "、".join(f"#{i}" for i in unknown_indexes)
        return _cpu_choice(
            "probe_unavailable",
            f"OCR 隔离探测超时/不可用（{idx_text} 未确认不可用，稍后重试；未在父进程建会话）")
    kinds = "、".join(f"#{a.index}({a.kind})" for a in order)
    return _cpu_choice("dml_probe_failed", f"这些适配器上 DirectML 均不可用: {kinds}")


def _ocr_worker_explicit_off() -> bool:
    """只有显式 OCR子进程=off 才允许父进程直接探测 DML。"""
    try:
        from backend.services.settings_service import SettingsService
        value = SettingsService().get("助手设置", "OCR子进程", "auto")
        return str(value or "auto").strip().lower() == "off"
    except Exception as e:
        logger.debug("读取 OCR子进程 开关失败（按 auto，不在父进程探测）: %s", e)
        return False


def predict_ocr_device(settings: Optional[Dict[str, str]] = None,
                       adapters: Optional[List[GpuAdapter]] = None) -> OcrDeviceChoice:
    """按当前设置+硬件做无探测预测（L-08 摘要与解析共用同一开关优先级）。"""
    settings = dict(settings or _read_settings())
    adapters = list(adapters) if adapters is not None else list_adapters()
    if parse_bool(settings.get(KEY_LOW_MEMORY, "False")):
        return _cpu_choice("low_memory", "[助手设置] OCR低内存模式=True")
    if not parse_bool(settings.get(KEY_ENABLED, "True"), default=True):
        return _cpu_choice("disabled_by_setting", "[助手设置] OCR加速=False")
    pref = normalize_device_pref(settings.get(KEY_DEVICE, DEFAULT_DEVICE_PREF))
    if pref == "cpu":
        return _cpu_choice("user_cpu", "用户在设置里选择用 CPU")
    if not adapters:
        return OcrDeviceChoice(True, 0, "默认适配器", KIND_UNKNOWN,
                               "enumerate_failed", "DXGI 枚举失败，沿用 device_id=0")
    if pref.isdigit() and int(pref) not in {a.index for a in adapters}:
        pref = DEFAULT_DEVICE_PREF
    if pref.isdigit():
        picked = next(a for a in adapters if a.index == int(pref))
        return _gpu_choice(picked, "user_pick")
    best = recommend(adapters)
    if best is None:
        return _cpu_choice("no_usable_adapter", "没有可用的 GPU 适配器（只有虚拟/软件适配器）")
    return _gpu_choice(best, "auto")


def describe(choice: OcrDeviceChoice) -> str:
    """一行日志文案。"""
    if choice.use_gpu:
        return (f"OCR 加速设备: {choice.label()}"
                + (f"；{choice.detail}" if choice.detail else ""))
    return f"OCR 走 CPU 推理（{choice.label()}）" + (
        f"；{choice.detail}" if choice.detail else "")


def inspect_adapters(probe: bool = True, pref: Optional[str] = None) -> Dict[str, Any]:
    """供设置页下拉使用的清单（**默认不污染主进程**）。

    探测策略（A1 + A2 + A3）：
    1. **A1**：按设置解析出就是 CPU（低内存模式 / 加速关 / 选 cpu）时，**一律不探测**；
    2. **A2**：探测结论先查内存缓存、再查 @B@log/ocr_devices.json@B@（按 fingerprint 校验，
       **永不过期**；只有换卡/换 pref/换 ORT 版本或点「重新探测」才失效）；
    3. **A3**：确实需要探测时，交给子进程（@B@probe_dml_isolated@B@）——设备随子进程退出回收。

    只为"可能被用到"的适配器探测（推荐项 + 用户指定项）；其余 @B@dml@B@ 返回 None（未知）。
    """
    adapters = list_adapters()
    best = recommend(adapters)
    settings = _read_settings()
    resolved_pref = normalize_device_pref(
        pref if pref is not None else settings[KEY_DEVICE])
    cpu_mode = (parse_bool(settings[KEY_LOW_MEMORY])
                or not parse_bool(settings[KEY_ENABLED], default=True)
                or resolved_pref == "cpu")
    fp = fingerprint(adapters, resolved_pref)
    probes = _probe_map(fp)

    probe_targets: List[int] = []
    if probe and not cpu_mode:
        if best is not None:
            probe_targets.append(best.index)
        if resolved_pref.isdigit() and int(resolved_pref) not in probe_targets:
            probe_targets.append(int(resolved_pref))

    for index in probe_targets:
        if str(index) in probes:
            continue
        ok = probe_dml_isolated(index)
        from_parent = False
        if ok is None:
            if _ocr_worker_explicit_off():
                # 仅显式 off 的配置允许在父进程探测/建引擎
                ok = probe_dml(index)
                from_parent = True
                if ok is False:
                    _remember_probe(fp, index, False)
                    probes = _probe_map(fp)
                    continue
                if ok is None:
                    continue
            else:
                # M-33：默认 auto/on 不在父进程 probe_dml 建 DML 会话；
                # 超时/None 按未知处理，不写失败结论，下次可重探。
                logger.debug("隔离探测不可用 #%d，按未知处理（不在父进程探测）", index)
                continue
        if not from_parent:
            _record_probe(index, ok)
        _remember_probe(fp, index, ok)
        probes = _probe_map(fp)

    items: List[Dict[str, Any]] = []
    for adapter in adapters[:8]:
        item = adapter.as_dict()
        item["label"] = adapter.label()
        item["recommended"] = bool(best is not None and adapter.index == best.index)
        record = probes.get(str(adapter.index))
        item["dml"] = bool(record.get("ok")) if isinstance(record, dict) else None
        item["dml_skipped"] = (
            "cpu_mode" if (probe and cpu_mode and item["dml"] is None) else None)
        items.append(item)
    return {
        "adapters": items,
        "recommended": best.index if best is not None else None,
        "pref": resolved_pref,
        "cpu_mode": cpu_mode,
        "probes": {k: bool((v or {}).get("ok")) for k, v in probes.items()},
        "resolved": resolve_ocr_device(allow_probe=False).as_dict(),
    }


__all__ = [
    "DEFAULT_DEVICE_PREF", "GpuAdapter", "KIND_DISCRETE", "KIND_INTEGRATED",
    "KIND_SOFTWARE", "KIND_UNKNOWN", "KIND_VIRTUAL", "KEY_DEVICE", "KEY_ENABLED",
    "KEY_LOW_MEMORY", "OcrDeviceChoice", "PROVIDER_CPU", "PROVIDER_DML",
    "PROBE_FAILURE_TTL_SECONDS", "CACHE_SCHEMA_VERSION", "predict_ocr_device",
    "clear_cache", "classify", "describe", "fingerprint", "inspect_adapters",
    "list_adapters", "normalize_device_pref", "parse_bool", "probe_dml",
    "recommend", "resolve_ocr_device",
]
