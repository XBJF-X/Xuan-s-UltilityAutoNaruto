# -*- coding: utf-8 -*-
"""OCR 模型对比工具：同一批截图上跑「基准模型」与若干候选模型，量化体积/速度/一致性。

用法（在项目根执行；模型目录里放 det.onnx / rec.onnx / *.txt 字典）::

    .venv-build\\Scripts\\python.exe scripts/ocr_model_bench.py \\
        --baseline bin/ppocrv5 \\
        --variant v5_mobile=build/ocr_eval/v5_mobile \\
        --variant v5_mobile_det_plus_server_rec=build/ocr_eval/v5_mobile::bin/ppocrv5 \\
        --images "C:\\...\\金币招财" \\
        --images "E:\\PyProject\\Xuan\\log\\玄不救非\\2026-12-02\\screenshot" \\
        --out build/ocr_eval/report.json

指标说明：没有人工标注时，用「当前线上模型（server 版）」的输出作为参照：
- ``text_sim``：整图拼接文本（去空白）与基准的字符级相似度（difflib ratio）
- ``line_recall`` / ``line_precision``：按行做贪心匹配（默认阈值 0.8）
- ``score``：候选模型自报置信度均值（横向参考）
- 模型体积取 det + rec 之和。
"""
from __future__ import annotations

import argparse
import difflib
import glob
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from backend.core.legacy.OnnxOcr.onnx_paddleocr import ONNXPaddleOcr  # noqa: E402
from backend.core.legacy.Exceptions import StepFailedError  # noqa: E402
from backend.core.legacy.fortune_progress import parse_fortune_progress  # noqa: E402

_IMG_EXT = {".png", ".jpg", ".jpeg", ".bmp"}
_DIGIT_PAIR_RE = re.compile(r"(\d+)\s*/\s*(\d+)")

# 中文 Windows 控制台默认 GBK，OCR 结果里偶尔出现生僻字/emoji 会让 print 抛
# UnicodeEncodeError 打断整个对比流程 → 统一按 UTF-8 输出并允许替换字符。
sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _read_image(path: Path):
    """按项目惯例解码（cv2.imread 不支持中文路径）。"""
    data = np.fromfile(str(path), dtype=np.uint8)
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def _norm(text: str) -> str:
    return "".join(str(text).split())


class Engine:
    """一套 det + rec + 字典，包一层统计（加载耗时 / 推理耗时）。"""

    def __init__(self, name: str, det: Path, rec: Path, dict_path: Path):
        self.name = name
        self.det, self.rec, self.dict_path = det, rec, dict_path
        self.det_size = det.stat().st_size
        self.rec_size = rec.stat().st_size
        t0 = time.time()
        self.model = ONNXPaddleOcr(
            use_gpu=False,
            use_angle_cls=False,
            det_model_dir=str(det),
            rec_model_dir=str(rec),
            rec_char_dict_path=str(dict_path),
        )
        self.load_seconds = time.time() - t0
        self.infer_seconds = 0.0

    def run(self, img) -> list[dict]:
        t0 = time.time()
        raw = self.model.ocr(img)
        self.infer_seconds += time.time() - t0
        lines = raw[0] if isinstance(raw, list) and raw else []
        out = []
        for line in lines:
            if not isinstance(line, list) or len(line) < 2:
                continue
            rec = line[1]
            if not isinstance(rec, (list, tuple)) or len(rec) < 2:
                continue
            out.append({"text": str(rec[0]), "score": float(rec[1]), "box": line[0]})
        return out


def _resolve_variant(spec: str, baseline_dir: Path) -> Engine:
    """解析 ``name=det_dir[::rec_dir[::dict.txt]]``。"""
    if "=" not in spec:
        raise SystemExit(f"--variant 需要 name=路径 形式: {spec}")
    name, rest = spec.split("=", 1)
    parts = [p.strip() for p in rest.split("::") if p.strip()]
    det = Path(parts[0])
    rec = Path(parts[1]) if len(parts) > 1 else det
    dict_path = Path(parts[2]) if len(parts) > 2 else _find_dict(det, rec)
    return Engine(name.strip(), det / "det.onnx", rec / "rec.onnx", dict_path)


def _find_dict(*dirs: Path) -> Path:
    for d in dirs:
        candidates = sorted(p for p in d.glob("*.txt") if p.is_file())
        if candidates:
            return candidates[0]
    raise SystemExit(f"这些目录里找不到字典 txt: {[str(d) for d in dirs]}")


def _collect_images(patterns: list[str]) -> list[Path]:
    found: list[Path] = []
    for pat in patterns:
        p = Path(pat)
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix.lower() in _IMG_EXT:
                    found.append(child)
        else:
            for hit in sorted(glob.glob(pat, recursive=True)):
                hp = Path(hit)
                if hp.is_file() and hp.suffix.lower() in _IMG_EXT:
                    found.append(hp)
    # 内容去重（用户截图里常有多张字节完全相同的失败帧）
    seen = {}
    unique = []
    for path in found:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest in seen:
            continue
        seen[digest] = path
        unique.append(path)
    return unique


def _line_match(base_lines: list[dict], cand_lines: list[dict], threshold: float):
    """贪心匹配：返回 (recall, precision, 缺失基准行, 多出的候选行)。"""
    base_texts = [_norm(x["text"]) for x in base_lines]
    cand_texts = [_norm(x["text"]) for x in cand_lines]
    used = set()
    matched = 0
    missing = []
    for bt in base_texts:
        best = (0.0, -1)
        for idx, ct in enumerate(cand_texts):
            if idx in used:
                continue
            ratio = difflib.SequenceMatcher(None, bt, ct).ratio()
            if ratio > best[0]:
                best = (ratio, idx)
        if best[0] >= threshold and best[1] >= 0:
            used.add(best[1])
            matched += 1
        else:
            missing.append(bt)
    extra = [cand_texts[i] for i in range(len(cand_texts)) if i not in used]
    recall = matched / len(base_texts) if base_texts else 1.0
    precision = matched / len(cand_texts) if cand_texts else 1.0
    return recall, precision, missing, extra


def _parse_rois(specs: list[str]) -> list[tuple[str, tuple[int, int, int, int]]]:
    out = []
    for spec in specs:
        name, _, rect = spec.partition("=")
        try:
            x, y, w, h = (int(v) for v in rect.split(","))
        except ValueError:
            raise SystemExit(f"--roi 需要 name=x,y,w,h 形式: {spec}")
        out.append((name.strip(), (x, y, w, h)))
    return out


def _prepare_roi(img, rect, app_upscale: bool):
    """按 Recognizer 的规则裁切并放大 ROI（短边 <128 → 放大到 256）。"""
    x, y, w, h = rect
    crop = img[y:y + h, x:x + w]
    if crop.size == 0:
        return crop, 1.0
    scale = 1.0
    if app_upscale:
        short = min(crop.shape[0], crop.shape[1])
        if short < 128:
            scale = min(256.0 / float(short), 16.0)
            new_w = max(int(round(crop.shape[1] * scale)), 1)
            new_h = max(int(round(crop.shape[0] * scale)), 1)
            crop = cv2.resize(crop, (new_w, new_h), interpolation=cv2.INTER_CUBIC)
    return crop, scale


def _load_db_rois(db_path: str, limit: int = 0) -> list[str]:
    """从场景库读出所有 OCR_AREA 的 ROI（去重），转成 ``name=x,y,w,h`` 形式。"""
    import sqlite3
    con = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT e.name, e.roi_x, e.roi_y, e.roi_width, e.roi_height "
            "FROM element e WHERE e.type='OCR_AREA'").fetchall()
    finally:
        con.close()
    specs, seen = [], set()
    for name, x, y, w, h in rows:
        if min(int(w), int(h)) < 8:
            continue
        rect = (int(x), int(y), int(w), int(h))
        if rect in seen:
            continue
        seen.add(rect)
        specs.append(f"{name}={rect[0]},{rect[1]},{rect[2]},{rect[3]}")
    return specs[:limit] if limit else specs


def _run_rec_only_mode(args, images, engines) -> int:
    """rec-only 模式：用基线的检测框裁出真实文字行，只比 rec 的识别结果。

    避开 det 差异，专门量化「换 rec 模型会不会把字认错」，这是换小模型的
    主要风险点（数字 / 斜杠 / 标点）。
    """
    base_engine = engines[0]
    names = [e.name for e in engines]
    rows = []
    for path in images:
        img = _read_image(path)
        if img is None:
            continue
        try:
            boxes = base_engine.model.text_detector(img)
        except Exception as e:  # det 失败只跳过这张图，不影响其他样本
            print(f"  跳过 {path.name}：det 失败 {type(e).__name__}: {e}", flush=True)
            continue
        if boxes is None:
            boxes = []
        h, w = img.shape[:2]
        for box in boxes:
            arr = np.asarray(box, dtype=float)
            x0, y0 = int(arr[:, 0].min()), int(arr[:, 1].min())
            x1, y1 = int(arr[:, 0].max()), int(arr[:, 1].max())
            x0, y0 = max(x0 - 2, 0), max(y0 - 2, 0)
            x1, y1 = min(x1 + 2, w), min(y1 + 2, h)
            if x1 - x0 < 4 or y1 - y0 < 4:
                continue
            crop = img[y0:y1, x0:x1]
            if min(crop.shape[:2]) < 128:
                scale = min(256.0 / float(min(crop.shape[:2])), 16.0)
                crop = cv2.resize(crop, (max(int(round(crop.shape[1] * scale)), 1),
                                         max(int(round(crop.shape[0] * scale)), 1)),
                                  interpolation=cv2.INTER_CUBIC)
            row = {"image": path.name, "rect": [x0, y0, x1, y1], "variants": {}}
            for e in engines:
                try:
                    res = e.model.text_recognizer([crop])
                except Exception:  # 单行识别失败记空串，继续统计
                    res = [("", 0.0)]
                text, score = (res[0] if res else ("", 0.0))
                row["variants"][e.name] = {"text": str(text), "score": round(float(score), 3)}
            rows.append(row)

    print()
    print(f"{'引擎':<32}{'完全一致':>9}{'字符相似':>9}{'斜杠保留':>9}{'数字保留':>9}{'样本':>7}")
    summary = {}
    for n in names[1:]:
        exact = 0
        sims = []
        slash_b = slash_ok = digit_b = digit_ok = 0
        for row in rows:
            b = _norm(row["variants"][names[0]]["text"])
            c = _norm(row["variants"][n]["text"])
            if b == c:
                exact += 1
            sims.append(difflib.SequenceMatcher(None, b, c).ratio() if b else 1.0)
            if "/" in b:
                slash_b += 1
                slash_ok += 1 if "/" in c else 0
            if re.search(r"\d", b):
                digit_b += 1
                digit_ok += 1 if re.search(r"\d", c) else 0
        total = len(rows)
        engine = engines[names.index(n)]
        summary[n] = {
            "model_mb": round((engine.det_size + engine.rec_size) / 1e6, 1),
            "samples": total,
            "exact": exact,
            "exact_rate": round(exact / total, 4) if total else 0.0,
            "char_sim_mean": round(sum(sims) / total, 4) if total else 0.0,
            "slash_keep": f"{slash_ok}/{slash_b}",
            "digit_keep": f"{digit_ok}/{digit_b}",
        }
        print(f"{n:<32}{exact:>9}{summary[n]['char_sim_mean']:>9.3f}"
              f"{slash_ok:>6}/{slash_b:<2}{digit_ok:>6}/{digit_b:<2}{total:>7}")

    differing = []
    for row in rows:
        b = _norm(row["variants"][names[0]]["text"])
        for n in names[1:]:
            c = _norm(row["variants"][n]["text"])
            if b != c:
                differing.append({"image": row["image"], "rect": row["rect"],
                                  "engine": n, "base": b, "cand": c})
    print(f"\n有差异的文字行：{len(differing)} 条（最多展示 20 条）")
    for item in differing[:20]:
        print(f"  [{item['engine']}] {item['image']}: {item['base']!r} -> {item['cand']!r}")

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(
            {"mode": "rec_only", "summary": summary, "rows": rows,
             "differing": differing}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON -> {args.out}")
    return 0


def _run_roi_mode(args, images, engines) -> int:
    """ROI 模式：按任务真实的裁剪区域识别，并按 JinBiZhaoCai 的判定规则给通过率。"""
    rois = _parse_rois(args.roi)
    app_upscale = not args.no_app_upscale
    names = [e.name for e in engines]
    by_image: dict[str, dict[str, dict[str, list]]] = {}
    rows = []
    for path in images:
        img = _read_image(path)
        if img is None:
            continue
        for name, rect in rois:
            crop, scale = _prepare_roi(img, rect, app_upscale)
            row = {"image": path.name, "roi": name, "rect": list(rect),
                   "scale": round(scale, 2), "variants": {}}
            for e in engines:
                res = e.run(crop)
                text = "".join(x["text"] for x in res)
                score = (sum(x["score"] for x in res) / len(res)) if res else 0.0
                item = {"text": text, "score": round(score, 3), "lines": len(res)}
                if args.digit_pair_check:
                    item["pairs"] = [list(p) for p in _DIGIT_PAIR_RE.findall(text)]
                    # 保留分行信息，避免拼接文本制造原图不存在的数字对。
                    fields = by_image.setdefault(str(path), {}).setdefault(e.name, {})
                    fields[name] = [SimpleNamespace(text=x["text"]) for x in res]
                row["variants"][e.name] = item
            rows.append(row)

    print()
    verbose_rows = len(rows) <= 60
    differ_shown = 0
    for row in rows:
        base_text = _norm(row["variants"][names[0]]["text"])
        diffs = [n for n in names[1:] if _norm(row["variants"][n]["text"]) != base_text]
        if not verbose_rows and not diffs:
            continue
        print(f"[{row['image']}] ROI={row['roi']} {row['rect']} scale={row['scale']}")
        for n in names:
            v = row["variants"][n]
            pairs = v.get("pairs")
            extra = f"  pairs={pairs}" if pairs is not None else ""
            mark = "  <<< 与基线不同" if n in diffs else ""
            print(f"   {n:<32} {v['score']:.2f}  {v['text']!r}{extra}{mark}")
        if not verbose_rows:
            differ_shown += 1
            if differ_shown >= 25:
                print("... （差异行过多，其余见 JSON）")
                break

    summary = {}
    if not args.digit_pair_check:
        # DB 批量模式：以基线为参照，统计每个候选的「文字一致度」与「数字丢失」风险
        base_name = names[0]
        by_key = {(r["image"], r["roi"]): r["variants"] for r in rows}
        print()
        print(f"{'引擎':<32}{'完全一致':>9}{'字符相似':>9}{'基线有数字/候选丢':>18}{'样本':>7}")
        for n in names[1:]:
            exact = 0
            sims = []
            digit_loss = 0
            for variants in by_key.values():
                b = _norm(variants[base_name]["text"])
                c = _norm(variants[n]["text"])
                if b == c:
                    exact += 1
                sims.append(difflib.SequenceMatcher(None, b, c).ratio() if b else 1.0)
                if re.search(r"\d", b) and not re.search(r"\d", c):
                    digit_loss += 1
            total = len(sims)
            summary[n] = {
                "model_mb": round((engines[names.index(n)].det_size
                                   + engines[names.index(n)].rec_size) / 1e6, 1),
                "samples": total,
                "exact_match": exact,
                "exact_rate": round(exact / total, 3) if total else 0.0,
                "char_sim_mean": round(sum(sims) / total, 4) if total else 0.0,
                "digit_loss": digit_loss,
                "infer_seconds": round(engines[names.index(n)].infer_seconds, 2),
            }
            print(f"{n:<32}{exact:>9}{summary[n]['char_sim_mean']:>9.3f}"
                  f"{digit_loss:>18}{total:>7}")

    if args.digit_pair_check:
        print()
        print(f"{'引擎':<38}{'任务判定通过':>12}{'总数':>6}")
        for n in names:
            ok = 0
            for per_engine in by_image.values():
                got = per_engine.get(n, {})
                try:
                    parse_fortune_progress(lambda name: got.get(name, []))
                except StepFailedError:
                    continue
                ok += 1
            total = len(by_image)
            summary[n] = {"task_pass": ok, "images": total,
                          "rate": round(ok / total, 3) if total else 0.0}
            print(f"{n:<38}{ok:>12}{total:>6}")

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(
            {"mode": "roi", "summary": summary, "rows": rows},
            ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON -> {args.out}")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="OCR 模型对比")
    ap.add_argument("--baseline", required=True, help="基准模型目录（det.onnx/rec.onnx/*.txt）")
    ap.add_argument("--variant", action="append", default=[],
                    help="候选：name=det_dir[::rec_dir[::dict.txt]]，可重复")
    ap.add_argument("--images", action="append", required=True, help="图片目录或通配，可重复")
    ap.add_argument("--out", default="", help="结果 JSON 路径")
    ap.add_argument("--match-threshold", type=float, default=0.8, help="行匹配阈值")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 张（调试用）")
    ap.add_argument("--roi", action="append", default=[],
                    help="只测指定 ROI：name=x,y,w,h（可重复，x/y 为左上角像素）")
    ap.add_argument("--no-app-upscale", action="store_true",
                    help="ROI 模式默认按 Recognizer 规则放大短边 <128 的区域，可用此开关关闭")
    ap.add_argument("--digit-pair-check", action="store_true",
                    help="统计 OCR 文本里 \\d+/\\d+ 数字对（金币招财这类任务按数字对判定）")
    ap.add_argument("--roi-db", default="",
                    help="从场景库 database.db 读取全部 OCR_AREA 区域，按真实 ROI 批量对比")
    ap.add_argument("--roi-limit", type=int, default=0, help="ROI 批量模式最多测多少个区域")
    ap.add_argument("--rec-only", action="store_true",
                    help="用基线检测框裁真实文字行，只比 rec（隔离检测差异）")
    args = ap.parse_args(argv)

    images = _collect_images(args.images)
    if args.limit:
        images = images[: args.limit]
    if not images:
        raise SystemExit("没有找到可用的测试图片")
    print(f"图片 {len(images)} 张（已按内容去重）", flush=True)

    baseline_dir = Path(args.baseline)
    engines = [Engine("server(baseline)", baseline_dir / "det.onnx",
                      baseline_dir / "rec.onnx", _find_dict(baseline_dir))]
    for spec in args.variant:
        engines.append(_resolve_variant(spec, baseline_dir))

    for e in engines:
        print(f"  引擎 {e.name}: det={e.det_size/1e6:.1f}MB rec={e.rec_size/1e6:.1f}MB "
              f"加载={e.load_seconds:.1f}s", flush=True)

    if args.rec_only:
        return _run_rec_only_mode(args, images, engines)
    if args.roi_db:
        args.roi = args.roi + _load_db_rois(args.roi_db, args.roi_limit)
        args.digit_pair_check = False  # DB 批量模式不按金币招财的规则判定
    if args.roi:
        return _run_roi_mode(args, images, engines)

    per_image = []
    for i, path in enumerate(images, 1):
        img = _read_image(path)
        if img is None:
            print(f"  跳过（无法解码）: {path}", flush=True)
            continue
        results = {}
        for e in engines:
            results[e.name] = e.run(img)
        base = results[engines[0].name]
        base_text = _norm("".join(x["text"] for x in base))
        row = {"image": str(path), "size": [img.shape[1], img.shape[0]], "variants": {}}
        for e in engines[1:]:
            cand = results[e.name]
            cand_text = _norm("".join(x["text"] for x in cand))
            sim = difflib.SequenceMatcher(None, base_text, cand_text).ratio() if base_text else 1.0
            recall, precision, missing, extra = _line_match(base, cand, args.match_threshold)
            row["variants"][e.name] = {
                "text_sim": round(sim, 4),
                "line_recall": round(recall, 4),
                "line_precision": round(precision, 4),
                "lines": len(cand),
                "base_lines": len(base),
                "mean_score": round(sum(x["score"] for x in cand) / len(cand), 4) if cand else 0.0,
                "missing": missing[:20],
                "extra": extra[:20],
                "text": cand_text[:2000],
            }
        row["baseline"] = {
            "lines": len(base),
            "mean_score": round(sum(x["score"] for x in base) / len(base), 4) if base else 0.0,
            "text": base_text[:2000],
        }
        per_image.append(row)
        if i % 5 == 0 or i == len(images):
            print(f"  ... {i}/{len(images)}", flush=True)

    # 汇总
    summary = {}
    for e in engines[1:]:
        rows = [r["variants"][e.name] for r in per_image if e.name in r["variants"]]
        if not rows:
            continue
        summary[e.name] = {
            "model_mb": round((e.det_size + e.rec_size) / 1e6, 1),
            "load_seconds": round(e.load_seconds, 2),
            "infer_seconds_total": round(e.infer_seconds, 2),
            "infer_seconds_per_image": round(e.infer_seconds / max(len(rows), 1), 3),
            "text_sim_mean": round(sum(r["text_sim"] for r in rows) / len(rows), 4),
            "text_sim_min": min(r["text_sim"] for r in rows),
            "line_recall_mean": round(sum(r["line_recall"] for r in rows) / len(rows), 4),
            "line_precision_mean": round(sum(r["line_precision"] for r in rows) / len(rows), 4),
            "mean_score": round(sum(r["mean_score"] for r in rows) / len(rows), 4),
            "images": len(rows),
        }

    print()
    print(f"{'引擎':<38}{'模型MB':>8}{'整图相似':>9}{'最低':>7}{'行召回':>8}"
          f"{'行准确':>8}{'置信':>7}{'秒/张':>7}")
    print("-" * 92)
    base_scores = [r["baseline"]["mean_score"] for r in per_image]
    print(f"{'server(baseline)':<38}{'':>8}{1.0:>9.3f}{1.0:>7.3f}{1.0:>8.3f}"
          f"{1.0:>8.3f}{(sum(base_scores)/len(base_scores)) if base_scores else 0:>7.3f}{'—':>7}")
    for name, s in summary.items():
        print(f"{name:<38}{s['model_mb']:>8.1f}{s['text_sim_mean']:>9.3f}"
              f"{s['text_sim_min']:>7.3f}{s['line_recall_mean']:>8.3f}"
              f"{s['line_precision_mean']:>8.3f}{s['mean_score']:>7.3f}"
              f"{s['infer_seconds_per_image']:>7.2f}")

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(
            {"baseline_model_mb": round((engines[0].det_size + engines[0].rec_size) / 1e6, 1),
             "summary": summary, "per_image": per_image},
            ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
