# -*- coding: utf-8 -*-
"""OCR 子进程入口（`ocr_worker`）：`--mode=probe`（A3 设备探测）/ `--mode=serve`（F 常驻推理）。

## 为什么要有这个文件
DirectML 的设备/堆是**进程级**的：进程内探测完即使 `del session` 也不归还内存
（实测 +66~91MB 永久常驻）。放到子进程里做，设备随进程退出由系统回收。

## 双模式
- `--mode=probe --index N`：建一次 DML 会话 → stdout 输出一行 JSON → 退出。
  输出：`{"dml": true|false, "providers": [...], "attempted": true}`
  不可探测（缺模型/缺 ort）输出 `attempted: false, dml: null`（父进程按"未探测"处理）。
- `--mode=serve`：常驻 OCR 推理（B+F 项，后续实现；当前先返回显式错误）。

> 子进程必须**不产生副作用**：不写 System.log、不落缓存、不往 stdout 打印非 JSON 行
> （日志一律走 stderr）。
"""
from __future__ import annotations

import argparse
import json
import logging
import sys


def _setup_logging() -> None:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] ocr_worker: %(message)s",
    )


def _cmd_probe(index: int) -> int:
    """探测并输出一行 JSON（stdout 只允许这一行）。"""
    payload = {"dml": None, "providers": [], "attempted": False}
    try:
        from backend.runtime.gpu_adapters import _probe_dml_session
        attempted, providers = _probe_dml_session(index)
        payload["attempted"] = bool(attempted)
        if attempted:
            payload["providers"] = list(providers or [])
            payload["dml"] = bool(providers) and ("DmlExecutionProvider" in providers)
    except Exception as e:  # 探测失败也必须有 JSON 输出（父进程据此判断）
        logging.getLogger("ocr_worker").warning("探测异常: %s", e)
        payload["error"] = f"{type(e).__name__}: {e}"
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def _cmd_serve(_args) -> int:
    logging.getLogger("ocr_worker").error(
        "--mode=serve 尚未实现（B+F 项）；本进程当前只支持 --mode=probe")
    return 2


def main(argv=None) -> int:
    _setup_logging()
    parser = argparse.ArgumentParser(prog="ocr_worker")
    parser.add_argument("--mode", choices=("probe", "serve"), default="probe")
    parser.add_argument("--index", type=int, default=0)
    args = parser.parse_args(argv)
    if args.mode == "probe":
        return _cmd_probe(args.index)
    return _cmd_serve(args)


if __name__ == "__main__":
    sys.exit(main())
