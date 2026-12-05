import logging
import threading
from typing import Dict, List, Tuple, Union

from backend.utils import get_real_path
from backend.core.legacy.OnnxOcr.onnx_paddleocr import ONNXPaddleOcr



class OnnxOcr:
    """基于ONNX的OCR识别器，使用PaddleOCR模型进行文本检测和识别"""

    # OCR 模型已从 utils/ 迁移至 bin/ppocrv5（随 Release 包分发，避免热更新重复下载）。
    # 目录名/文件名保留 ppocrv5 是**故意**的：热更新不携带模型，老安装包里的
    # bin/ppocrv5 仍是旧模型，代码按同一路径读取即可继续工作（模型与字典始终成对来自
    # 同一个安装包，不会与代码版本错配）。0.18.1 起这三份文件的实际内容是 PP-OCRv6 small，
    # 来源/校验值见 docs/ocr-models.md。
    det_model=get_real_path("bin/ppocrv5/det.onnx")
    rec_model=get_real_path("bin/ppocrv5/rec.onnx")
    rec_dict=get_real_path("bin/ppocrv5/ppocrv5_dict.txt")

    def __init__(self,parent_logger=None,use_gpu=False,gpu_id=None):
        self.logger = parent_logger.getChild(self.__class__.__name__) if parent_logger else logging.getLogger(self.__class__.__name__)
        # gpu_id = DirectML 的 device_id（= DXGI 枚举序）。None 表示沿用旧默认值 0。
        # 选择逻辑在 backend/runtime/gpu_adapters.py（自动优先独显 / 用户自选），
        # 这里只负责把它透传给 onnxruntime（args.gpu_id 由 predict_* 读取）。
        self.gpu_id = gpu_id
        engine_kwargs = dict(
            use_gpu=use_gpu,
            use_angle_cls=False,
            det_model_dir=str(self.det_model),
            rec_model_dir=str(self.rec_model),
            rec_char_dict_path=str(self.rec_dict),
        )
        if gpu_id is not None:
            engine_kwargs["gpu_id"] = int(gpu_id)
        self.engine = ONNXPaddleOcr(**engine_kwargs)
        # 共享单例并发安全：OCR 推理串行化
        self._lock = threading.Lock()
        # 是否已处于 CPU 兜底模式：DirectML 推理失败自动重建 CPU 引擎后置 True，
        # 避免每次推理失败都重复尝试 GPU（切换后本进程持续走 CPU）
        self._cpu_fallback = not use_gpu

    def _switch_to_cpu_engine(self) -> bool:
        """DirectML 推理失败后的 CPU 兜底：重建一份纯 CPU 引擎并替换当前引擎。

        重建失败时保持原引擎不变并返回 False，避免把仍可用的引擎弄丢。
        仅在持有 self._lock 时调用（本类 ocr 内部使用）。
        """
        try:
            cpu_engine = ONNXPaddleOcr(
                use_gpu=False,
                use_angle_cls=False,
                det_model_dir=str(self.det_model),
                rec_model_dir=str(self.rec_model),
                rec_char_dict_path=str(self.rec_dict),
            )
        except Exception as e:
            self.logger.error("重建 CPU 兜底 OCR 引擎失败: %s", e, exc_info=e)
            return False
        self.engine = cpu_engine
        self._cpu_fallback = True
        self.logger.warning("OCR 已切换为 CPU 兜底引擎，后续识别均使用 CPU")
        return True

    def ocr(self, 
            image,
            box,
            image_size=(1600, 900),
            raw_json=False,
        ) -> Union[List[Dict], str]:
        """对输入图像进行OCR识别，并按需要还原坐标/过滤文本/格式化返回结果。"""
        # 共享实例可能被多配置/多任务线程并发调用，推理整体加锁串行化（调用频率低，可接受）
        with self._lock:
            try:
                raw_result = self.engine.ocr(image)
            except Exception:
                if self._cpu_fallback:
                    # 已处于 CPU 兜底模式仍失败：属于真实错误（模型/输入异常），交上层处理
                    raise
                # GPU(DirectML) 运行期推理失败（驱动/DML 设备异常等）时，
                # 自动重建纯 CPU 引擎兜底重试一次；成功后本进程后续识别均走 CPU
                self.logger.warning(
                    "GPU(DirectML) OCR 推理异常，自动切换 CPU 引擎兜底重试", exc_info=True)
                if not self._switch_to_cpu_engine():
                    raise
                raw_result = self.engine.ocr(image)

        # ONNXPaddleOcr 的返回结构通常为: [[ [box, [text, score]], ... ]]
        lines = raw_result[0] if isinstance(raw_result, list) and raw_result else []
        offset_x, offset_y = self._parse_crop_offset(box, image_size)

        results: List[Dict] = []
        for line in lines:
            if not isinstance(line, list) or len(line) < 2:
                continue

            det_box, rec = line[0], line[1]
            if not isinstance(rec, (list, tuple)) or len(rec) < 2:
                continue

            text = str(rec[0])
            score = float(rec[1])

            restored_box = self._restore_to_original(det_box, offset_x, offset_y)
            results.append({"text": text, "score": score, "box": restored_box})

        if raw_json:
            return results

        return "".join(item["text"] for item in results)

    def _parse_crop_offset(self, crop_box, image_size: Tuple[int, int]) -> Tuple[int, int]:
        """将裁剪区域 box 解析为原图上的左上角偏移量 (x, y)。"""
        width, height = image_size

        if not crop_box:
            return 0, 0

        # 支持 [x1, y1, x2, y2]
        if isinstance(crop_box, (list, tuple)) and len(crop_box) == 4 and not isinstance(crop_box[0], (list, tuple)):
            x1, y1 = float(crop_box[0]), float(crop_box[1])
            return self._to_abs_xy(x1, y1, width, height)

        # 支持 [[x1, y1], [x2, y2]]
        if isinstance(crop_box, (list, tuple)) and len(crop_box) >= 1 and isinstance(crop_box[0], (list, tuple)):
            x1, y1 = float(crop_box[0][0]), float(crop_box[0][1])
            return self._to_abs_xy(x1, y1, width, height)

        return 0, 0

    def _to_abs_xy(self, x: float, y: float, width: int, height: int) -> Tuple[int, int]:
        """将可能的归一化坐标转换为绝对像素坐标。"""
        if 0 <= x <= 1 and 0 <= y <= 1:
            return int(round(x * width)), int(round(y * height))
        return int(round(x)), int(round(y))

    def _restore_to_original(self, det_box, offset_x: int, offset_y: int):
        """把裁剪图坐标系中的检测框点位还原到原图坐标系。"""
        restored = []
        for point in det_box:
            x, y = point[0], point[1]
            restored.append([int(round(x + offset_x)), int(round(y + offset_y))])
        return restored


# ===== 全局共享 OnnxOcr 单例 =====
# 每份 OnnxOcr 常驻 det(88MB) + rec(84MB) ONNX 模型（实测约 170-210MB）。
# 所有配置/Recognizer 复用同一份，避免多配置多开时各自加载一份导致内存按配置数翻倍。
_shared_onnx_ocr: "OnnxOcr | None" = None
_shared_onnx_ocr_lock = threading.Lock()
# 上次解析出的设备选择（供 /api/utils/dependency-check 汇报，避免重复探测）
_shared_device_choice = None


def _resolve_device_choice():
    """解析 OCR 设备（自动选独显 / 用户自选 / 低内存模式），失败回落 CPU。

    隔离在独立函数里，便于回归脚本打桩（不真正建 DirectML 会话）。
    """
    from backend.runtime.gpu_adapters import resolve_ocr_device
    return resolve_ocr_device()


def get_shared_onnx_ocr() -> "OnnxOcr":
    """获取全局共享 OnnxOcr 实例（惰性创建，线程安全）。

    设备选择见 ``backend/runtime/gpu_adapters.py``：
    - ``[助手设置] OCR低内存模式=True`` → 强制 CPU；
    - ``[助手设置] OCR加速=False`` → CPU；
    - ``[助手设置] OCR加速设备=cpu`` → CPU；
    - ``OCR加速设备=<下标>`` → 用该 DXGI 适配器（探测不通过则回落到自动）；
    - ``OCR加速设备=auto``（默认）→ 推荐独显 → 核显 → CPU。
    过去的实现固定 ``device_id=0``，在双显卡笔记本上通常就是核显（甚至虚拟显示适配器，
    onnxruntime 还会静默回落 CPU）。
    """
    global _shared_onnx_ocr, _shared_device_choice
    if _shared_onnx_ocr is None:
        with _shared_onnx_ocr_lock:
            if _shared_onnx_ocr is None:
                choice = None
                try:
                    choice = _resolve_device_choice()
                except Exception as e:
                    # 设备解析属于增强能力：失败只降级，不影响 OCR 可用性
                    logging.getLogger("OnnxOcr").warning(
                        "OCR 加速设备解析失败，回落 CPU: %s", e, exc_info=e)
                if choice is None:
                    from backend.runtime.gpu_adapters import OcrDeviceChoice
                    choice = OcrDeviceChoice(
                        use_gpu=False, index=None, name="CPU", kind="cpu",
                        reason="resolve_failed", detail="设备解析异常，按 CPU 运行")
                try:
                    from backend.runtime.gpu_adapters import describe
                    logging.getLogger("OnnxOcr").info(describe(choice))
                except Exception as e:
                    logging.getLogger("OnnxOcr").debug("OCR 设备日志输出失败: %s", e)
                _shared_device_choice = choice
                _shared_onnx_ocr = OnnxOcr(
                    use_gpu=choice.use_gpu,
                    gpu_id=choice.index if choice.use_gpu else None)
                # 内存归因（E 项）：引擎构建是 +76~300MB 级事件，必须留一行可对齐的记录
                try:
                    from backend.runtime import runtime_stats as _stats
                    _stats.note_engine_build()
                    _stats.emit_event("ocr:init", f"device={choice.label() or 'CPU'}")
                except Exception as e:
                    logging.getLogger("OnnxOcr").debug("OCR 事件采样失败（忽略）: %s", e)
    return _shared_onnx_ocr


def reset_shared_onnx_ocr() -> None:
    """丢弃共享 OCR 引擎（设置页改设备后调用，下次 OCR 时按新设置重建）。

    注意：旧的 DirectML 设备/显存**不会归还**（DirectML 设备是进程级的，实测销毁
    引擎后 RSS 只回落 5MB），所以"改完立刻省内存"需要重启程序；这里只保证
    新设置能对后续识别生效。
    """
    global _shared_onnx_ocr, _shared_device_choice
    with _shared_onnx_ocr_lock:
        _shared_onnx_ocr = None
        _shared_device_choice = None


def get_ocr_device_status() -> dict:
    """当前 OCR 设备状态（不探测、不建引擎，供依赖自检汇报）。

    Returns:
        dict: ``{"engine_loaded": bool, "choice": {...} | None}``
    """
    choice = _shared_device_choice
    return {
        "engine_loaded": _shared_onnx_ocr is not None,
        "choice": choice.as_dict() if choice is not None else None,
    }
