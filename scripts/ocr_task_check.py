# -*- coding: utf-8 -*-
"""用真实任务解析逻辑验证「某个场景的 OCR 数字对」能否稳定识别出来。

场景：金币招财任务曾因 OCR 把「第1/8轮，累积投币：0/10」读成
「第18轮，累积币/10」而报 StepFailedError（找不到完整数字对）。换 OCR 模型
（体积更小）时必须确认这类关键 ROI 仍能被解析出来。

做法：读场景库里该场景的 OCR_AREA 矩形 → 按 Recognizer 的规则裁切 + 预放大
→ 用当前 ``bin/ppocrv5`` 的模型识别 → 套 **任务自己的** 解析函数
（``extract_number_pairs`` / ``single_number_pair``），输出通过/失败。

用法::

    .venv-build\\Scripts\\python.exe scripts/ocr_task_check.py \\
        --scene 招财 --images "C:\\Users\\...\\screenshot\\金币招财"
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from backend.core.legacy.OnnxOcr.onnx_paddleocr import ONNXPaddleOcr  # noqa: E402
from backend.core.legacy.Task.JinBiZhaoCai import (  # noqa: E402
    extract_number_pairs,
    single_number_pair,
)

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 与 Recognizer 的预放大规则保持一致（短边 <128 → 放大到短边 256）
_UPSCALE_MIN_SHORT_SIDE = 128
_UPSCALE_TARGET_SIDE = 256
_UPSCALE_MAX_RATIO = 16.0
_IMG_EXT = {".png", ".jpg", ".jpeg", ".bmp"}


class _Text:
    """模拟任务里 OCR 结果的 ``item.text`` 访问方式。"""

    def __init__(self, text: str, score: float):
        self.text = text
        self.score = score


def _load_scene_areas(db_path: Path, scene: str) -> dict[str, tuple[int, int, int, int]]:
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            """SELECT e.name, e.roi_x, e.roi_y, e.roi_width, e.roi_height
               FROM element e JOIN scene s ON e.scene_id = s.id
               WHERE s.name = ? AND e.type = 'OCR_AREA'""", (scene,)).fetchall()
    finally:
        con.close()
    return {name: (int(x), int(y), int(w), int(h)) for name, x, y, w, h in rows}


def _recognize(engine: ONNXPaddleOcr, img, rect: tuple[int, int, int, int]) -> list[_Text]:
    """复刻 Recognizer 的单级识别：裁切 → 预放大 → OCR。"""
    x, y, w, h = rect
    crop = img[y:y + h, x:x + w]
    if crop.size == 0:
        return []
    short = min(crop.shape[0], crop.shape[1])
    if short < _UPSCALE_MIN_SHORT_SIDE:
        scale = min(_UPSCALE_TARGET_SIDE / float(short), _UPSCALE_MAX_RATIO)
        crop = cv2.resize(
            crop,
            (max(int(round(crop.shape[1] * scale)), 1), max(int(round(crop.shape[0] * scale)), 1)),
            interpolation=cv2.INTER_CUBIC)
    raw = engine.ocr(crop)
    lines = raw[0] if raw else []
    out = []
    for line in lines:
        if isinstance(line, list) and len(line) >= 2 and isinstance(line[1], (list, tuple)):
            out.append(_Text(str(line[1][0]), float(line[1][1])))
    return out


def _read_image(path: Path):
    return cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="OCR 数字对任务级校验")
    ap.add_argument("--db", default=str(_ROOT / "src" / "database.db"), help="场景库路径")
    ap.add_argument("--scene", default="招财", help="场景名（默认招财）")
    ap.add_argument("--images", required=True, help="截图目录或通配")
    ap.add_argument("--model-dir", default=str(_ROOT / "bin" / "ppocrv5"),
                    help="模型目录（det.onnx / rec.onnx / 字典 txt）")
    ap.add_argument("--out", default="", help="结果 JSON")
    args = ap.parse_args(argv)

    model_dir = Path(args.model_dir)
    dicts = sorted(model_dir.glob("*.txt"))
    if not (model_dir / "det.onnx").is_file() or not (model_dir / "rec.onnx").is_file() or not dicts:
        raise SystemExit(f"模型目录不完整: {model_dir}")
    areas = _load_scene_areas(Path(args.db), args.scene)
    if not areas:
        raise SystemExit(f"场景库中没有 {args.scene} 的 OCR_AREA")

    images: list[Path] = []
    for pattern in [args.images]:
        p = Path(pattern)
        if p.is_dir():
            images += [f for f in sorted(p.rglob("*")) if f.suffix.lower() in _IMG_EXT]
        else:
            import glob
            images += [Path(h) for h in sorted(glob.glob(pattern, recursive=True))]
    if not images:
        raise SystemExit("没有找到截图")

    engine = ONNXPaddleOcr(use_gpu=False, use_angle_cls=False,
                           det_model_dir=str(model_dir / "det.onnx"),
                           rec_model_dir=str(model_dir / "rec.onnx"),
                           rec_char_dict_path=str(dicts[0]))
    print(f"模型: det={model_dir/'det.onnx'} ({(model_dir/'det.onnx').stat().st_size/1e6:.1f}MB) "
          f"rec={(model_dir/'rec.onnx').stat().st_size/1e6:.1f}MB", flush=True)
    print(f"场景 {args.scene} 的 OCR 区域: {list(areas)}", flush=True)

    results = []
    failed = 0
    for path in images:
        img = _read_image(path)
        if img is None:
            print(f"跳过（无法解码）: {path}")
            continue
        texts: dict[str, list[_Text]] = {}
        for name, rect in areas.items():
            texts[name] = _recognize(engine, img, rect)

        # 与 JinBiZhaoCai 完全一致的两级判定
        combined_pairs = extract_number_pairs(texts.get("已招财次数", []))
        round_pair = coin_pair = None
        if len(combined_pairs) == 2:
            round_pair, coin_pair = combined_pairs
        if round_pair is None and "招财轮次" in texts:
            round_pair = single_number_pair(texts["招财轮次"])
        if coin_pair is None and "累积投币" in texts:
            coin_pair = single_number_pair(texts["累积投币"])
        ok = round_pair is not None and coin_pair is not None
        process_times = None
        if ok:
            process_times = coin_pair[1] * (round_pair[0] - 1) + coin_pair[0]
        else:
            failed += 1

        results.append({
            "image": path.name, "ok": ok, "round_pair": round_pair, "coin_pair": coin_pair,
            "process_times": process_times,
            "texts": {k: [t.text for t in v] for k, v in texts.items()},
        })
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {path.name}  round={round_pair} coin={coin_pair} "
              f"已招财={process_times}")
        for name, items in results[-1]["texts"].items():
            print(f"        {name}: {items}")

    print(f"\n结果: {len(results) - failed}/{len(results)} 通过")
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON -> {args.out}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
