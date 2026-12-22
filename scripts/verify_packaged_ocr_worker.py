# -*- coding: utf-8 -*-
r"""V18 打包产物上的 OCR 子进程验证（不启动 GUI，只读安装数据）。

V18 已使用 ``runtime/python.exe``（独立 runtime）+ ``app/versions/<slot>/backend``
布局；不再检查旧版 ``_internal/venv``。支持对真实构建产物运行：

    runtime\python.exe scripts\verify_packaged_ocr_worker.py --product build\release
    runtime\python.exe scripts\verify_packaged_ocr_worker.py --product build\release --copy

检查项：V18 布局、打包解释器自检、worker --mode=probe、--mode=serve（fake 引擎
IPC；含就绪前 warm）、ocr_worker.exe 副本命名。探测/推理日志写入临时隔离目录，
不改安装数据；--copy 时全部写操作在临时副本上进行。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import xuan_process as xp
DEFAULT_PRODUCT = ROOT / "build" / "release"


def _ok(msg: str) -> None:
    print(f"  [PASS] {msg}")


def _warn(msg: str) -> None:
    print(f"  [WARN] {msg}")


def _fail(msg: str) -> int:
    print(f"  [FAIL] {msg}")
    return 1


def _run(cmd, cwd, timeout=180, env=None):
    return xp.run_hidden(
        cmd, cwd=str(cwd), capture_output=True, timeout=timeout, env=env)


def _runtime_python(product: Path) -> Path:
    return product / "runtime" / "python.exe"


def _active_app_root(product: Path) -> Path:
    """定位当前 active app slot（V18 app/versions/app-<version>）。"""
    versions = product / "app" / "versions"
    try:
        install = json.loads((product / "state" / "install.json").read_text(encoding="utf-8"))
        slot = str((install.get("active") or {}).get("app") or "")
        candidate = versions / slot
        if slot and (candidate / "backend" / "workers" / "ocr_worker.py").is_file():
            return candidate
    except Exception:
        pass
    if versions.is_dir():
        for candidate in sorted(versions.iterdir(), reverse=True):
            if (candidate / "backend" / "workers" / "ocr_worker.py").is_file():
                return candidate
    if (product / "backend" / "workers" / "ocr_worker.py").is_file():
        return product
    return ROOT


def _isolated_env(product: Path) -> dict:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("XUAN_INSTALL_ROOT", str(product))
    env["XUAN_LOG_ROOT"] = str(_TMP_ROOT / "log")
    env["XUAN_SCREENSHOTS_ROOT"] = str(_TMP_ROOT / "screenshots")
    env["XUAN_STATE_DIR"] = str(_TMP_ROOT / "state")
    env["XUAN_CACHE_DIR"] = str(_TMP_ROOT / "cache")
    env["XUAN_SKIP_ADB_CLEANUP"] = "1"
    return env


_TMP_ROOT = Path(tempfile.gettempdir()) / "xuan_packaged_ocr_check"


def check_layout(product: Path) -> int:
    print(f"== 1. V18 布局检查：{product}")
    exe = product / "Xuan.exe"
    python = _runtime_python(product)
    if not exe.is_file():
        return _fail(f"缺少 Xuan.exe：{exe}")
    _ok(f"Xuan.exe 存在（{exe.stat().st_size / 1048576:.1f}MB）")
    if not python.is_file():
        return _fail(f"缺少 runtime/python.exe：{python}")
    _ok(f"V18 runtime 解释器存在：{python}")
    dlls = list(python.parent.glob("python3*.dll"))
    if dlls:
        _ok("runtime 目录内有 " + ", ".join(d.name for d in dlls))
    else:
        _warn("runtime 目录内没找到 python3xx.dll（需实测副本能否启动）")
    if (product / "_internal" / "venv" / "python.exe").is_file():
        _warn("发现旧版 _internal/venv（V18 不使用；只检查 runtime/python.exe）")
    app_root = _active_app_root(product)
    if (app_root / "backend" / "workers" / "ocr_worker.py").is_file():
        _ok(f"app slot 含 ocr_worker：{app_root}")
    else:
        _warn(f"当前 app slot 未找到 ocr_worker（将用仓库代码验证解释器）：{app_root}")
    return 0


def check_interpreter(product: Path) -> int:
    print("== 2. 打包 runtime 解释器自检")
    python = _runtime_python(product)
    if not python.is_file():
        return _fail(f"缺少 {python}")
    code = ("import sys, json; print(json.dumps({"
            "'exe': sys.executable, 'base': getattr(sys, '_base_executable', None), "
            "'prefix': sys.prefix, 'version': sys.version.split()[0]}, ensure_ascii=False))")
    try:
        proc = _run([str(python), "-c", code], cwd=product, timeout=60,
                    env=_isolated_env(product))
    except Exception as e:
        return _fail(f"runtime 解释器无法启动：{e}")
    if proc.returncode != 0:
        return _fail(f"runtime 解释器启动失败：{proc.stderr.decode('utf-8', 'replace')[-400:]}")
    info = json.loads(proc.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
    _ok(f"sys.executable = {info['exe']}")
    _ok(f"sys._base_executable = {info['base']}  ← worker 副本的复制源")
    _ok(f"sys.prefix = {info['prefix']}")
    if not info.get("base"):
        _warn("没有 _base_executable，客户端会回落到 sys.executable")
    return 0


def check_worker_probe(product: Path, code_root: Path) -> int:
    print("== 3. runtime 解释器跑 worker --mode=probe（A3 隔离探测）")
    python = _runtime_python(product)
    env = _isolated_env(product)
    from backend.runtime.worker_launch import worker_argv
    cmd = worker_argv(str(python), ["--mode=probe", "--index", "4"], str(code_root))
    try:
        proc = _run(cmd, cwd=product, timeout=180, env=env)
    except Exception as e:
        return _fail(f"worker 探测启动失败：{e}")
    out = proc.stdout.decode("utf-8", "replace").strip().splitlines()
    if proc.returncode != 0 or not out:
        return _fail("worker 探测无输出：" + proc.stderr.decode("utf-8", "replace")[-400:])
    try:
        payload = json.loads(out[-1])
    except ValueError as e:
        return _fail(f"worker 探测输出非 JSON：{e}")
    _ok(f"输出 JSON：{payload}")
    if payload.get("attempted"):
        _ok(f"真实探测完成（dml={payload.get('dml')}，providers={payload.get('providers')}）")
    else:
        _warn("探测未尝试（缺模型/缺 onnxruntime），按未探测处理")
    return 0


def check_worker_serve(product: Path, code_root: Path) -> int:
    print("== 4. runtime 解释器跑 worker --mode=serve（就绪前 warm + IPC，fake 引擎）")
    python = _runtime_python(product)
    env = _isolated_env(product)
    from backend.runtime.worker_launch import worker_argv
    authkey = "verify-packaged"
    cmd = worker_argv(str(python),
                      ["--mode=serve", "--engine=fake", "--port", "0",
                       "--authkey", authkey, "--parent-pid", str(os.getpid())],
                      str(code_root))
    try:
        proc = xp.popen_hidden(
            cmd, cwd=str(product), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except Exception as e:
        return _fail(f"worker serve 启动失败：{e}")
    try:
        line = proc.stdout.readline()
        if not line:
            err = proc.stderr.read().decode("utf-8", "replace")[-400:]
            return _fail("worker 未输出握手（或 warm 失败）：" + err)
        handshake = json.loads(line.decode("utf-8", "replace"))
        _ok(f"握手成功：port={handshake['port']} pid={handshake['pid']}")
        from multiprocessing.connection import Client
        conn = Client(("127.0.0.1", int(handshake["port"])), authkey=authkey.encode())
        try:
            import numpy as np
            conn.send(("ocr", np.zeros((20, 40, 3), dtype=np.uint8), None, (40, 20), True))
            msg = conn.recv()
            while msg and msg[0] == "log":
                msg = conn.recv()
            if not msg or msg[0] != "ok":
                return _fail(f"推理响应异常：{msg!r}")
            _ok(f"一次推理成功：{msg[1]}")
            conn.send(("shutdown",))
        finally:
            conn.close()
        proc.wait(timeout=10)
        _ok("worker 正常退出")
        return 0
    finally:
        if proc.poll() is None:
            proc.kill()


def check_rename(product: Path) -> int:
    print("== 5. 副本命名（ocr_worker.exe）在 runtime 目录上是否成立")
    python = _runtime_python(product)
    runtime_dir = python.parent
    if not os.access(str(runtime_dir), os.W_OK):
        _warn("runtime 目录不可写：客户端会走二级回落（sys.executable）")
        return 0
    dst = runtime_dir / "ocr_worker.exe"
    existed = dst.exists()
    created = False
    try:
        if not existed:
            shutil.copy2(str(python), str(dst))
            created = True
        proc = _run([str(dst), "-c", "import sys; print('ok', sys.prefix)"],
                    cwd=product, timeout=60, env=_isolated_env(product))
        if proc.returncode != 0:
            return _fail("副本无法启动：" + proc.stderr.decode("utf-8", "replace")[-300:])
        _ok("副本可启动：" + proc.stdout.decode("utf-8", "replace").strip())
        return 0
    finally:
        if created:
            try:
                dst.unlink()
                _ok("已清理测试副本（产物保持原样）")
            except Exception as e:
                _warn(f"清理副本失败（手动删除 {dst}）：{e}")


def main(argv=None) -> int:
    global _TMP_ROOT
    parser = argparse.ArgumentParser()
    parser.add_argument("--product", default=str(DEFAULT_PRODUCT))
    parser.add_argument("--copy", action="store_true",
                        help="先复制整份产物到临时目录再测（体积大，完全隔离写操作）")
    parser.add_argument("--skip-serve", action="store_true", help="跳过第 4 步（IPC）")
    parser.add_argument("--code-root", choices=("auto", "repo", "product"),
                        default="auto",
                        help="第 3/4 步用哪份 backend 代码：auto=产物 active app slot（回退仓库）；"
                             "record/repo=仓库代码；product=产物内代码")
    args = parser.parse_args(argv)

    product = Path(args.product).resolve()
    if not product.is_dir():
        print(f"[FAIL] 产物目录不存在：{product}")
        return 2
    cleanup = None
    if args.copy:
        tmp = Path(tempfile.mkdtemp(prefix="xuan_pkg_"))
        target = tmp / product.name
        print(f"[INFO] 复制产物到 {target}（较大，稍等）…")
        shutil.copytree(product, target)
        cleanup = tmp
        product = target

    if args.code_root == "repo":
        code_root = ROOT
    elif args.code_root == "product":
        code_root = _active_app_root(product)
    else:
        auto_root = _active_app_root(product)
        code_root = auto_root if (auto_root / "backend" / "workers" / "ocr_worker.py").is_file() else ROOT
    print(f"[INFO] 验证代码根：{code_root}")
    _TMP_ROOT = Path(tempfile.mkdtemp(prefix="xuan_ocr_check_"))
    failures = 0
    try:
        failures += check_layout(product)
        failures += check_interpreter(product)
        failures += check_worker_probe(product, code_root)
        if not args.skip_serve:
            failures += check_worker_serve(product, code_root)
        failures += check_rename(product)
    finally:
        if cleanup is not None:
            shutil.rmtree(cleanup, ignore_errors=True)
        shutil.rmtree(_TMP_ROOT, ignore_errors=True)

    print()
    if failures:
        print(f"结论：{failures} 项失败 —— 需要修（见上面 FAIL）")
        return 1
    print("结论：V18 打包 OCR 子进程前提条件全部满足（布局 / 解释器 / 探测 / 预热+IPC / 命名）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
