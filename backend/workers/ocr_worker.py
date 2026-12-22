# -*- coding: utf-8 -*-
"""OCR 子进程入口（ocr_worker）：--mode=probe（A3 设备探测）/ --mode=serve（F 常驻推理）。

## 为什么要有这个文件
DirectML 的设备/堆是**进程级**的：进程内探测完即使 del session 也不归还内存
（实测 +66~91MB 永久常驻）。放到子进程里做，设备随进程退出由系统回收。

## 双模式
- --mode=probe --index N：建一次 DML 会话 → stdout 输出一行 JSON → 退出。
- --mode=serve：常驻 OCR 推理服务。
  * 监听 127.0.0.1 的临时端口（multiprocessing.connection，带 authkey），把端口写到
    stdout 第一行，父进程据此连上来；
  * 请求：("ocr", image, box, image_size, raw_json) / ("shutdown",)
  * 响应：("ok", result) / ("err", message) / ("log", levelno, msg)（日志回流）
  * 父进程死亡时自行退出（父进程 PID 看门狗线程），避免孤儿进程。

## 测试位
--engine=fake 用假引擎（返回固定结果），仅用于离线回归 IPC 协议；生产默认 auto。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from typing import Any, List, Optional

logger = logging.getLogger("ocr_worker")

# 连接断开后多久没有新连接就退出（父进程被硬杀时不会再来连，worker 必须自己走）
RECONNECT_GRACE_SECONDS = 60.0
WARM_TIMEOUT = 25.0
PARENT_WATCH_INTERVAL = 0.5

# 当前连接（用于把日志回流给父进程；None 表示还没连上）
_conn = None
_conn_lock = threading.Lock()


class _RelayHandler(logging.Handler):
    """把 worker 的日志通过当前连接回传给父进程（父进程用同名 logger 重放）。"""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)

    def emit(self, record: logging.LogRecord) -> None:
        conn = _conn
        if conn is None:
            return
        try:
            msg = record.getMessage()
            with _conn_lock:
                conn.send(("log", record.levelno, msg))
        except Exception:
            # 父进程已断开/管道关闭：日志退回 stderr 即可，不影响推理
            pass


def _setup_logging() -> None:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] ocr_worker: %(message)s",
    )
    logging.getLogger().addHandler(_RelayHandler())


def _build_engine(kind: str):
    """构建 OCR 引擎：auto=真实 OnnxOcr；fake=测试用假引擎。"""
    if kind == "fake":
        return _FakeEngine()
    from backend.core.legacy.OnnxOcr import get_shared_onnx_ocr
    return get_shared_onnx_ocr()


class _FakeEngine:
    """测试用假引擎：返回固定结果，形状与 OnnxOcr.ocr 一致。"""

    def ocr(self, image, box=None, image_size=(1600, 900), raw_json=False) -> Any:
        rows = [{"text": "FAKE", "score": 1.0,
                 "box": [[0, 0], [10, 0], [10, 10], [0, 10]]}]
        if raw_json:
            return rows
        return "".join(r["text"] for r in rows)


def _parent_create_time(parent_pid: int) -> float:
    """父进程的创建时间（用于识别 PID 复用）；拿不到返回 0。"""
    try:
        import psutil
        return float(psutil.Process(parent_pid).create_time())
    except Exception as e:
        logger.debug("读取父进程创建时间失败（忽略）: %s", e)
        return 0.0


def _parent_alive(parent_pid: int, expected_create: float) -> bool:
    """父进程是否还活着。

    为什么要 psutil：Windows 上父进程被硬杀后 os.getppid() 仍返回旧 PID，
    老实现（比较 getppid）因此永远判定"父进程还在"，worker 会永久驻留
    —— 2026-12-05 实测泄漏 365MB（孤儿 worker 从 20:50 活到 23:10）。
    """
    try:
        import psutil
    except Exception:
        return os.getppid() == parent_pid      # 没 psutil 时退回旧口径（仅兜底）
    try:
        proc = psutil.Process(parent_pid)
        if not proc.is_running():
            return False
        if expected_create and abs(proc.create_time() - expected_create) > 1.0:
            return False                       # PID 被别的进程复用了
        return True
    except Exception:
        return False


def _watch_parent(parent_pid: int, interval: float = PARENT_WATCH_INTERVAL) -> None:
    """父进程死亡即退出（Windows 上子进程不会自动被回收）。"""
    if parent_pid <= 0:
        return
    expected = _parent_create_time(parent_pid)

    def _loop() -> None:
        while True:
            time.sleep(interval)
            if not _parent_alive(parent_pid, expected):
                logger.warning("父进程已退出（pid=%s），worker 自行结束", parent_pid)
                os._exit(0)

    threading.Thread(target=_loop, name="ocr-worker-parent-watch", daemon=True).start()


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
        logger.warning("探测异常: %s", e)
        payload["error"] = f"{type(e).__name__}: {e}"
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def _cmd_serve(args) -> int:
    """常驻推理：监听本地端口 → 收请求 → 回结果（父进程负责起停）。"""
    global _conn
    from multiprocessing.connection import Listener

    authkey = (args.authkey or "").encode("utf-8")
    if not authkey:
        logger.error("--mode=serve 必须带 --authkey（否则本机任何进程都能连上来）")
        return 2
    # M-32：看门狗必须在引擎构建之前启动（覆盖模型初始化卡死阶段），
    # 不能只覆盖握手完成后的推理期。
    if int(getattr(args, "parent_pid", 0) or 0) > 0:
        interval = float(getattr(args, "parent_watch_interval",
                                 PARENT_WATCH_INTERVAL) or PARENT_WATCH_INTERVAL)
        _watch_parent(int(args.parent_pid), interval=max(0.1, interval))
    engine = _build_engine(args.engine)
    # P6.1：就绪握手前先 warm（真实/假引擎均执行一次轻量推理），成功后才报 ready；
    # 父进程拿到握手时首帧成本已经付掉。
    warm_timeout = float(getattr(args, "warm_timeout", WARM_TIMEOUT)
                         or WARM_TIMEOUT)
    if not _warm_engine(engine, timeout=warm_timeout):
        logger.error("OCR worker 预热失败或超时（%.1fs），不报告 ready", warm_timeout)
        return 3
    listener = Listener(("127.0.0.1", int(args.port)), authkey=authkey)
    host, port = listener.address[0], listener.address[1]
    # 第一行 stdout 必须是握手 JSON（父进程按行读取）
    sys.stdout.write(json.dumps({"port": int(port), "pid": os.getpid(),
                                 "engine": args.engine}, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    logger.info("ocr_worker 推理服务就绪 %s:%d pid=%d engine=%s",
                host, port, os.getpid(), args.engine)
    grace = max(0.0, float(getattr(args, "reconnect_grace", RECONNECT_GRACE_SECONDS)))
    idle_timer = None

    def _exit_if_no_reconnect() -> None:
        with _conn_lock:
            connected = _conn is not None
        if not connected:
            logger.warning("父进程连接已断开且 %.0fs 内没有重连，worker 退出", grace)
            os._exit(0)

    while True:
        try:
            conn = listener.accept()
        except OSError as e:  # 监听被关闭（父进程杀进程前先 close 也可能走到这里）
            logger.warning("accept 失败，退出: %s", e)
            return 0
        if idle_timer is not None:
            idle_timer.cancel()
            idle_timer = None
        with _conn_lock:
            _conn = conn
        try:
            while True:
                try:
                    msg = conn.recv()
                except (EOFError, OSError):
                    break  # 父进程断开：等下一次连接（父进程会重连或杀掉本进程）
                if not msg:
                    continue
                kind = msg[0]
                if kind == "shutdown":
                    logger.info("收到 shutdown，worker 退出")
                    return 0
                if kind != "ocr":
                    conn.send(("err", f"未知请求: {kind!r}"))
                    continue
                _, image, box, image_size, raw_json = msg
                try:
                    result = engine.ocr(image, box, image_size, raw_json=raw_json)
                except Exception as e:
                    logger.warning("推理失败: %s", e)
                    conn.send(("err", f"{type(e).__name__}: {e}"))
                    continue
                conn.send(("ok", result))
        finally:
            with _conn_lock:
                _conn = None
            try:
                conn.close()
            except Exception:
                pass
            if grace > 0:
                idle_timer = threading.Timer(grace, _exit_if_no_reconnect)
                idle_timer.daemon = True
                idle_timer.start()


def _warm_engine(engine, timeout: float = WARM_TIMEOUT) -> bool:
    """构建引擎后、握手前跑一帧极小输入；失败/超时返回 False。"""
    try:
        try:
            import numpy as _np
            dummy = _np.zeros((16, 16, 3), dtype=_np.uint8)
        except Exception:
            dummy = None
        done = threading.Event()
        errors: List[BaseException] = []

        def _work() -> None:
            try:
                engine.ocr(dummy, None, (16, 16), raw_json=True)
            except Exception as exc:  # noqa: BLE001 - 回传父线程分类
                errors.append(exc)
            finally:
                done.set()

        worker = threading.Thread(target=_work, name="ocr-worker-warm",
                                  daemon=True)
        worker.start()
        if not done.wait(max(0.1, float(timeout))):
            logger.error("OCR worker 预热超时 %.1fs", timeout)
            return False
        if errors:
            logger.warning("OCR worker 预热异常: %s", errors[0])
            return False
        return True
    except Exception as e:
        logger.warning("OCR worker 预热调度异常: %s", e)
        return False


def main(argv: Optional[List[str]] = None) -> int:
    _setup_logging()
    parser = argparse.ArgumentParser(prog="ocr_worker")
    parser.add_argument("--mode", choices=("probe", "serve"), default="probe")
    parser.add_argument("--index", type=int, default=0)
    parser.add_argument("--engine", choices=("auto", "fake"), default="auto")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--authkey", default="")
    parser.add_argument("--parent-pid", type=int, default=0)
    parser.add_argument("--reconnect-grace", type=float, default=RECONNECT_GRACE_SECONDS,
                        help="连接断开后多久没有重连就退出（秒，0=不退出）")
    parser.add_argument("--parent-watch-interval", type=float,
                        default=PARENT_WATCH_INTERVAL,
                        help="父进程存活检查间隔（秒）")
    parser.add_argument("--warm-timeout", type=float, default=WARM_TIMEOUT,
                        help="worker 就绪前预热超时（秒）")
    args = parser.parse_args(argv)
    if args.mode == "probe":
        return _cmd_probe(args.index)
    return _cmd_serve(args)


if __name__ == "__main__":
    sys.exit(main())
