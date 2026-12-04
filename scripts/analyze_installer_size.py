# -*- coding: utf-8 -*-
"""安装包体积构成分析（只读，不改任何构建产物）。

做法：遍历 ``build/release``（Inno Setup 的输入目录），按「功能类目」聚合出
原始字节数，再用 LZMA（与 Inno ``Compression=lzma2`` 同算法）逐类目做一次
流式压缩，得到「该类目在安装包里大致占多少压缩后体积」。

用途：定位安装包（约 280 MB）里哪些目录/依赖真正吃体积，评估瘦身收益。
注意：Inno 是整包 solid 压缩，单类目独立压缩会略微高估总量（缺少跨类目
字典复用），所以脚本额外输出「各类目压缩后之和」与真实安装包大小对比。

用法::

    .venv-build\\Scripts\\python.exe scripts/analyze_installer_size.py
    ... --preset 9            # 更接近 lzma2/max
    ... --json out.json       # 另存机读结果
"""
from __future__ import annotations

import argparse
import json
import lzma
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RELEASE = ROOT / "build" / "release"

# 类目规则：命中第一个即归类（按顺序判定，先具体后笼统）
_SITE_PACKAGES = "\\_internal\\venv\\Lib\\site-packages\\"


def classify(rel: str) -> str:
    """把 release 内相对路径映射为体积类目名。"""
    posix = rel.replace("\\", "/")

    # OCR 模型（最大单一来源）
    if posix.startswith("bin/ppocrv5/"):
        return "bin/ppocrv5/" + Path(posix).name

    if posix.startswith("_internal/venv/Lib/site-packages/"):
        rest = posix[len("_internal/venv/Lib/site-packages/"):]
        return "_internal/venv/site-packages/" + _top_pkg(rest)

    if posix.startswith("_internal/venv/Lib/"):
        rest = posix[len("_internal/venv/Lib/"):]
        top = rest.split("/", 1)[0]
        if "/" not in rest:
            return "_internal/venv/stdlib/(根文件)"
        if top in _STDLIB_NOTABLE:
            return "_internal/venv/stdlib/" + top
        return "_internal/venv/stdlib/其他标准库"

    if posix.startswith("_internal/venv/DLLs/"):
        return "_internal/venv/DLLs"

    if posix.startswith("_internal/"):
        rest = posix[len("_internal/"):]
        top = rest.split("/", 1)[0]
        if "/" in rest and top not in _INTERNAL_NOTABLE:
            return "_internal/(PyInstaller 根)/其他"
        return "_internal/(PyInstaller 根)/" + top

    top = posix.split("/", 1)[0]
    if posix == top:  # 根目录散文件
        return "(release 根)/" + top
    return top + "/"


# site-packages 里按「发行包」归并的别名（避免把 numpy.libs 之类拆散）
_PKG_ALIAS = {
    "numpy.libs": "numpy(+libs)",
    "shapely.libs": "shapely(+libs)",
    "win32": "pywin32(win32*)",
    "win32com": "pywin32(win32*)",
    "win32comext": "pywin32(win32*)",
    "pywin32_system32": "pywin32(win32*)",
    "pythonwin": "pywin32(win32*)",
    "sympy": "sympy(+mpmath)",
    "mpmath": "sympy(+mpmath)",
}


def _top_pkg(rest: str) -> str:
    """site-packages 内部路径 -> 发行包名（含别名归并）。"""
    first = rest.split("/", 1)[0]
    if first.endswith(".dist-info") or first.endswith(".egg-info"):
        return "(dist-info 元数据)"
    if first.startswith("_pyinstaller_hooks_contrib"):
        return "PyInstaller(构建工具)"
    if first in ("PyInstaller", "altgraph", "pefile", "ordlookup",
                 "_distutils_hack", "setuptools", "pip"):
        return "构建工具(pip/setuptools/PyInstaller)"
    if first == "numpy":
        return _PKG_ALIAS["numpy.libs"]
    if first == "shapely":
        return _PKG_ALIAS["shapely.libs"]
    if first in _PKG_ALIAS:
        return _PKG_ALIAS[first]
    return first


_STDLIB_NOTABLE = {"test", "idlelib", "lib2to3", "ensurepip", "tkinter",
                   "unittest", "pydoc_data", "turtledemo", "distutils"}

_INTERNAL_NOTABLE = {"venv", "pythonnet", "pythonwin", "webview", "clr_loader",
                     "pywin32_system32", "setuptools"}


def _compress_size(path: Path, preset: int, chunk: int = 1 << 20) -> int:
    """流式 LZMA 压缩单个文件，返回压缩后字节数（不落盘）。"""
    comp = lzma.LZMACompressor(format=lzma.FORMAT_XZ, preset=preset)
    total = 0
    with path.open("rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            total += len(comp.compress(block))
    total += len(comp.flush())
    return total


def analyze(release: Path, preset: int) -> list[dict]:
    if not release.is_dir():
        raise SystemExit(f"缺少目录：{release}（先执行 build_release.py 的 assemble 步骤）")

    groups: dict[str, dict] = {}
    files = [p for p in release.rglob("*") if p.is_file()]
    files.sort(key=lambda p: p.stat().st_size, reverse=True)
    total_n = len(files)
    for idx, path in enumerate(files, 1):
        rel = str(path.relative_to(release))
        cat = classify(rel)
        size = path.stat().st_size
        g = groups.setdefault(cat, {"files": 0, "raw": 0, "packed": 0})
        g["files"] += 1
        g["raw"] += size
        g["packed"] += _compress_size(path, preset)
        if idx % 500 == 0 or idx == total_n:
            print(f"  ... {idx}/{total_n} 文件", file=sys.stderr, flush=True)

    rows = []
    for cat, g in groups.items():
        rows.append({
            "category": cat,
            "files": g["files"],
            "raw": g["raw"],
            "packed": g["packed"],
            "ratio": (g["packed"] / g["raw"]) if g["raw"] else 0.0,
        })
    rows.sort(key=lambda r: r["packed"], reverse=True)
    return rows


def _fmt(n: int) -> str:
    return f"{n / 1024 / 1024:.1f}"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="安装包体积构成分析")
    ap.add_argument("--release", default=str(RELEASE), help="release 目录")
    ap.add_argument("--preset", type=int, default=6, help="LZMA 预设（6≈lzma2 默认，9≈max）")
    ap.add_argument("--json", default="", help="把结果另存为 JSON")
    ap.add_argument("--top", type=int, default=60, help="表格最多输出多少行")
    args = ap.parse_args(argv)

    rows = analyze(Path(args.release), args.preset)
    raw_total = sum(r["raw"] for r in rows)
    packed_total = sum(r["packed"] for r in rows)

    print()
    print(f"release: {args.release}   LZMA preset={args.preset}")
    print(f"原始合计: {_fmt(raw_total)} MB / 压缩后估算合计: {_fmt(packed_total)} MB")
    print()
    head = f"{'类目':<46}{'文件':>7}{'原始MB':>10}{'压缩MB':>10}{'压缩率':>8}{'占压缩':>8}"
    print(head)
    print("-" * len(head))
    for r in rows[: args.top]:
        share = r["packed"] / packed_total * 100 if packed_total else 0
        print(f"{r['category']:<46}{r['files']:>7}{_fmt(r['raw']):>10}"
              f"{_fmt(r['packed']):>10}{r['ratio'] * 100:>7.0f}%{share:>7.1f}%")

    if args.json:
        Path(args.json).write_text(
            json.dumps({"release": args.release, "preset": args.preset,
                        "raw_total": raw_total, "packed_total": packed_total,
                        "rows": rows}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        print(f"\nJSON -> {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
