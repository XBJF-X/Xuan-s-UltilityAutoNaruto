"""
Xuan 引导器（Release 打包入口）

职责：
  1. 单实例检查，杀死旧进程
  2. 以后台隐藏进程方式启动 Python 后端（uvicorn，自动选择空闲端口）
  3. 等待端口就绪
  4. 以子进程拉起 Qt UI（``python -m ui.main --port N``）——v0.18 起唯一界面
  5. 关闭窗口时结束 UI 与后端进程

打包说明：
  - PyInstaller onedir 仅打包本文件 + Python 解释器 + 运行时依赖（不打包项目代码）
  - 项目代码（backend/ui/src 等）以源码形式放在安装目录，支持热更新
  - 打包时需将 python.exe 复制进 _internal/，由本引导器用其运行外部后端源码
  - v0.18 不需要 Vue 回退：安装包不携带 ``frontend/``，也不再依赖 WebView2/pywebview

用法：
  python launcher.py            # 正常启动（后端 + Qt 窗口）
  python launcher.py --selftest # 无窗口自检：启动后端 → 等端口 → 退出（构建验证用）
"""
import contextlib
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import signal
from datetime import datetime
from pathlib import Path

DEFAULT_PORT = 4199
BACKEND_TIMEOUT = 60
MAX_PORT_ATTEMPTS = 10

LOG = logging.getLogger("Launcher")

def _setup_logging(log_path: str):
    from logging.handlers import RotatingFileHandler
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[RotatingFileHandler(
            log_path, maxBytes=10 * 1024 * 1024, backupCount=5,
            encoding="utf-8")],
    )


def _day_log_dir(log_dir: str) -> str:
    """程序级日志按日期目录：log/<YYYY-MM-DD>/。"""
    day = datetime.now().strftime("%Y-%m-%d")
    path = os.path.join(log_dir, day)
    os.makedirs(path, exist_ok=True)
    return path


def _read_project_file(base_dir: str, name: str) -> str:
    """读取安装根或 active app slot 下的文本文件；失败返回空串。"""
    candidates = [os.path.join(base_dir, name)]
    try:
        state = _load_install_state(base_dir)
        app_dir = _v18_app_dir(base_dir, state)
        if app_dir:
            candidates.append(os.path.join(app_dir, name))
    except Exception:
        pass
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
        except Exception:
            continue
    return ""


def _get_client_version(base_dir: str) -> str:
    """读取 _version.py 中的客户端版本号；失败返回 unknown。"""
    import re
    text = _read_project_file(base_dir, "_version.py")
    m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
    return m.group(1).strip() if m else "unknown"


def _get_runtime_commit(base_dir: str) -> str:
    """获取本次运行**实时**的 commit。

    优先级：git rev-parse（开发模式）→ version.json（热更新写入的目标提交）→
    _build_info.py（构建快照，仅兜底）。``_build_info.py`` 是打包时的静态快照，
    热更新不会重写；此前把它放最前，导致安装版横幅永远是构建时的 commit。
    """
    import re
    # 1) 开发模式：本地仓库 HEAD 最真实
    try:
        if os.path.isdir(os.path.join(base_dir, ".git")):
            r = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"], cwd=base_dir,
                capture_output=True, text=True, timeout=5,
                encoding="utf-8", errors="ignore",
            )
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()[:12]
    except Exception:
        pass
    # 2) 安装版：热更新成功后写入的 version.json（需排除安装目录残留的旧记录）
    try:
        import json
        text = _read_project_file(base_dir, "version.json")
        if text:
            data = json.loads(text) or {}
            sha = str((data.get("commit") or {}).get("sha") or "").strip()
            if re.fullmatch(r"[0-9a-fA-F]{7,40}", sha):
                trusted = data.get("updated_by") == "hot-update"
                if not trusted:
                    build_info = os.path.join(base_dir, "_build_info.py")
                    version_file = os.path.join(base_dir, "version.json")
                    trusted = (not os.path.exists(build_info)
                               or os.path.getmtime(version_file) >= os.path.getmtime(build_info))
                if trusted:
                    return sha[:12]
    except Exception:
        pass
    # 3) 构建快照兜底
    text = _read_project_file(base_dir, "_build_info.py")
    m = re.search(r'__commit__\s*=\s*["\']([^"\']*)["\']', text)
    if m and m.group(1).strip():
        return m.group(1).strip()
    return "unknown"


def _find_bundled_adb(base_dir: str = "") -> str:
    """查找依赖库自带的 adb.exe（adbutils/binaries），找不到返回空串。

    与 `backend/runtime/adb_env.py` 保持同一策略，但 launcher 在冻结环境里
    先于后端启动，不能依赖 backend 包已被 sys.path 收录，因此这里用纯路径扫描。
    """
    exe_name = "adb.exe" if os.name == "nt" else "adb"
    env_path = os.environ.get("ADBUTILS_ADB_PATH")
    candidates = []
    if env_path:
        candidates.append(env_path)
    for entry in sys.path:
        if entry:
            candidates.append(os.path.join(entry, "adbutils", "binaries", exe_name))
    if base_dir:
        candidates.append(os.path.join(
            base_dir, "_internal", "venv", "Lib", "site-packages",
            "adbutils", "binaries", exe_name))
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    candidates.extend([
        os.path.join(exe_dir, "adbutils", "binaries", exe_name),
        os.path.join(exe_dir, "Lib", "site-packages", "adbutils", "binaries", exe_name),
        os.path.join(exe_dir, "_internal", "venv", "Lib", "site-packages",
                     "adbutils", "binaries", exe_name),
    ])
    seen = set()
    for path in candidates:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        if os.path.isfile(path):
            return path
    return ""


def _ensure_bundled_adb_env(base_dir: str = "") -> str:
    """把 adb 固定为依赖库自带版本，并通过环境变量传给后端子进程。"""
    exe = _find_bundled_adb(base_dir)
    if exe:
        os.environ["ADBUTILS_ADB_PATH"] = exe
        LOG.info("使用项目自带 adb: %s", exe)
        return exe
    LOG.warning("未找到依赖库自带的 adb（adbutils/binaries），回退使用 PATH 中的 adb")
    return "adb"



def _startup_banner(base_dir: str, component: str = "Xuan Launcher") -> str:
    """生成启动横幅（启动时间 / 客户端版本 / Commit），写入 launcher.log。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"==================== {component} 启动 ====================",
        f"启动时间: {now}",
        f"客户端版本: {_get_client_version(base_dir)}",
        f"Commit: {_get_runtime_commit(base_dir)}",
    ]
    width = max(len(l) for l in lines)
    lines.append("=" * width)
    return "\n".join(lines)


def _exit_banner(base_dir: str, reason: str = "") -> str:
    """生成退出横幅（退出时间 / 退出原因），写入 launcher.log。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        "==================== Xuan Launcher 退出 ====================",
        f"退出时间: {now}",
    ]
    if reason:
        lines.append(f"退出原因: {reason}")
    width = max(len(l) for l in lines)
    lines.append("=" * width)
    return "\n".join(lines)


def get_base_dir() -> str:
    """运行根目录：打包后为 exe 所在目录；开发模式为项目根。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def get_python_and_internal(base_dir: str):
    """返回 (python 可执行文件, site-packages 路径)。

    打包模式：使用 PyInstaller 打进 _internal/venv 的可移植 Python 环境
    （python.exe 与 python312.dll、Lib、DLLs 同目录，python312._pth 以相对
    路径指定 sys.path，无构建机硬编码，换电脑仍可运行）；
    兜底：冻结环境自身（仅打包错误时，无法运行外部源码）。
    """
    if getattr(sys, "frozen", False):
        # V18: 应用运行时独立在安装根 runtime/，不嵌入 _internal/venv
        runtime_py = os.path.join(base_dir, "runtime", "python.exe")
        if os.path.exists(runtime_py):
            return runtime_py, os.path.join(base_dir, "runtime", "Lib", "site-packages")
        # 兼容旧安装/开发
        internal = getattr(sys, "_MEIPASS", None) or os.path.join(base_dir, "_internal")
        venv_py = os.path.join(internal, "venv", "python.exe")
        if os.path.exists(venv_py):
            return venv_py, os.path.join(internal, "venv", "Lib", "site-packages")
        return sys.executable, internal
    return sys.executable, os.path.dirname(sys.executable)


def wait_port(port: int, timeout: float = BACKEND_TIMEOUT, proc: subprocess.Popen | None = None) -> bool:
    """等待端口就绪；若传入后端进程 proc，其提前退出时立即返回失败，避免干等满超时。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            LOG.error("后端进程提前退出 (returncode=%s)", proc.poll())
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.3)
    return False


def find_available_port(start_port: int, max_attempts: int = MAX_PORT_ATTEMPTS) -> int | None:
    """从 start_port 开始查找第一个未被占用的端口，最多尝试 max_attempts 个。"""
    for port in range(start_port, start_port + max_attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:  # 端口空闲
                return port
    return None


def check_dependencies(py_exe: str, base_dir: str, internal: str) -> bool:
    """检查 Python 环境中是否包含运行后端所需的依赖。"""
    env = dict(os.environ)
    paths = [base_dir]
    if internal and os.path.isdir(internal):
        paths.append(internal)
    env["PYTHONPATH"] = os.pathsep.join(paths)

    check_cmd = [
        py_exe, "-c",
        "import uvicorn, fastapi; print('OK')"
    ]
    try:
        result = subprocess.run(
            check_cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
        )
        if result.returncode == 0 and "OK" in result.stdout:
            LOG.info("依赖检查通过 (uvicorn + fastapi)")
            return True
        else:
            LOG.error("依赖检查失败，返回码=%d, stderr=%s", result.returncode, result.stderr.strip())
            return False
    except Exception as e:
        LOG.error("依赖检查异常: %s", e)
        return False


def check_qt_ui(py_exe: str, base_dir: str, internal: str) -> tuple[bool, str]:
    """检查 Qt UI 是否可启动：PySide6 + shiboken6 + ``ui.main`` 源码都在。

    U4/M8 的验收点：v0.18 起 Qt 是正式界面，安装包漏了 PySide6 或 ``ui/`` 源码
    时程序**没有界面可退**（v0.18 已移除 Vue 回退）。这里在启动前显式检查，
    失败返回 ``(False, 原因)``，由调用方决定回退还是报错。
    """
    env = dict(os.environ)
    paths = [base_dir]
    if internal and os.path.isdir(internal):
        paths.append(internal)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    env["QT_QPA_PLATFORM"] = "offscreen"      # 只验证导入，不真的开窗
    check_cmd = [
        py_exe, "-X", "utf8", "-B", "-c",
        "import PySide6, shiboken6, ui.main\n"
        "from PySide6 import QtWidgets, QtSvg, QtNetwork\n"
        "print('QT_OK', PySide6.__version__)",
    ]
    try:
        result = subprocess.run(
            check_cmd, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
        if result.returncode == 0 and "QT_OK" in (result.stdout or ""):
            LOG.info("Qt UI 自检通过 (%s)", (result.stdout or "").strip())
            return True, ""
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        reason = detail[-1] if detail else f"返回码={result.returncode}"
        LOG.warning("Qt UI 自检失败：%s", reason)
        return False, reason
    except Exception as e:
        LOG.warning("Qt UI 自检异常: %s", e)
        return False, str(e)


def kill_process(pid: int):
    """强制终止指定 PID 的进程树（Windows 用 /T 连带子进程，避免 uvicorn 残留）。"""
    try:
        if sys.platform == "win32":
            # /T 结束整个进程树：旧实例启动的 uvicorn 后端子进程一并终止
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           check=False, capture_output=True)
        else:
            os.kill(pid, signal.SIGTERM)
            time.sleep(0.3)
            # 如果还在，强制 kill
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    except Exception as e:
        LOG.warning("终止进程 %d 失败: %s", pid, e)


def _tasklist_image(pid: int) -> str | None:
    """返回 Windows 下 PID 对应的进程映像名；进程不存在或查询失败返回 None。"""
    if sys.platform != "win32" or pid <= 0:
        return None
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="gbk", errors="replace",
            timeout=10, creationflags=flags,
        )
        for line in r.stdout.splitlines():
            parts = line.strip().strip('"').split('","')
            if len(parts) >= 2 and parts[1].strip() == str(pid):
                return parts[0].strip()
        return None
    except Exception:
        return None


def _pid_is_alive(pid: int) -> bool:
    """判断进程是否存在（跨平台）。"""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        return _tasklist_image(pid) is not None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _find_listener_pid(port: int) -> int | None:
    """返回监听 127.0.0.1:<port> 的进程 PID；无监听或出错返回 None。"""
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True, text=True, encoding="gbk", errors="replace",
            timeout=15, creationflags=flags,
        )
        needle = f"127.0.0.1:{port}"
        for line in r.stdout.splitlines():
            if "LISTENING" in line and needle in line:
                parts = line.split()
                if parts:
                    try:
                        return int(parts[-1])
                    except ValueError:
                        return None
        return None
    except Exception:
        return None


def _ensure_default_port_free():
    """清理占用默认端口的残留后端进程（launcher 崩溃后 uvicorn 孤儿），避免新实例端口漂移。"""
    listener = _find_listener_pid(DEFAULT_PORT)
    if listener is None:
        return
    image = _tasklist_image(listener) if sys.platform == "win32" else None
    if image is not None and image.lower() in ("python.exe", "pythonw.exe"):
        LOG.info("端口 %d 被残留后端占用 (PID=%d, %s)，正在终止...", DEFAULT_PORT, listener, image)
        kill_process(listener)
        time.sleep(0.5)
    else:
        LOG.warning("端口 %d 被其他程序占用 (PID=%d, %s)，本实例将改用空闲端口",
                    DEFAULT_PORT, listener, image or "?")


def _remove_pid_file(base_dir: str):
    """尽力删除 pid 文件（失败不报错，例如目录只读）。"""
    try:
        os.remove(os.path.join(base_dir, "xuan.pid"))
    except OSError:
        pass



def _notify_existing_ui() -> bool:
    """把已有窗口拉到最前（Qt 侧 QLocalServer 在 Windows 上就是一个命名管道）。

    不依赖 PySide6：launcher 是 PyInstaller 冻结包，里面没有 Qt。直接往
    ``\\\\.\\pipe\\Xuan-UI`` 写一条 "raise" 即可（QLocalSocket 读到的就是原始字节）。
    """
    if sys.platform != "win32":
        return False
    try:
        with open(r"\\.\pipe\Xuan-UI", "wb", buffering=0) as pipe:
            pipe.write(b"raise")
        return True
    except OSError as e:
        LOG.debug("通知已有窗口失败（可能 UI 未启动）: %s", e)
        return False


def ensure_single_instance(base_dir: str, interactive: bool = True,
                           force_restart: bool = False,
                           notify_existing: bool = True):
    """保证单实例：已有实例就**直接退出**（幂等），不再询问/杀进程。

    * 默认（``force_restart=False``）：发现存活实例 → 尽力把它的窗口拉到最前 → 退出 0；
    * ``force_restart=True``（更新器 / 手动 ``--force-restart``）：保留旧的"杀掉再启动"，
      用于热更新后必须换进程的场景；
    * ``notify_existing=False``：被任务计划唤醒拉起的子进程发现已有实例时静默退出，
      不发 raise（避免并发唤醒把托盘里的窗口弹出来）。

    两条防线：
      1. pid 文件记录的旧启动器进程（校验映像名，避免 PID 复用误杀其他程序）
      2. 默认端口被残留后端（python 进程）占用时清理，保证端口不漂移
    """
    pid_file = os.path.join(base_dir, "xuan.pid")
    if os.path.exists(pid_file):
        old_pid = None
        try:
            with open(pid_file, "r") as f:
                old_pid = int(f.read().strip())
        except (ValueError, OSError) as e:
            LOG.warning("pid 文件内容无效，将忽略: %s", e)
        if old_pid is not None and _pid_is_alive(old_pid):
            image = _tasklist_image(old_pid) if sys.platform == "win32" else None
            allow_python = os.environ.get("XUAN_SCHEDULED_WAKE") == "1"
            image_ok = (image is None or "xuan" in image.lower()
                        or (allow_python and "python" in image.lower()))
            if image_ok:
                if not force_restart:
                    LOG.info("检测到已在运行的实例 (PID=%d)，本次启动直接退出", old_pid)
                    if notify_existing and _notify_existing_ui():
                        LOG.info("已请求把现有窗口置于最前")
                    sys.exit(0)
                LOG.info("--force-restart：终止旧进程 (PID=%d) ...", old_pid)
                kill_process(old_pid)
                time.sleep(0.5)  # 等待进程完全退出
            else:
                LOG.warning("PID %d 已被其他程序占用（%s），跳过终止", old_pid, image)
        _remove_pid_file(base_dir)
    # 端口占用兜底：清理残留的 uvicorn 孤儿进程（launcher 崩溃时 pid 文件无法记录）
    _ensure_default_port_free()
    # 写入当前进程 PID（失败不阻塞启动，例如安装在只读目录）
    try:
        with open(pid_file, "w") as f:
            f.write(str(os.getpid()))
    except OSError as e:
        LOG.warning("无法写入 pid 文件 %s: %s", pid_file, e)
    LOG.info("当前进程 PID=%d", os.getpid())


def _graceful_stop_backend(proc, port: int, shutdown_token: str, log_file,
                           timeout: float = 8.0) -> None:
    """先请求后端优雅退出（lifespan 清理），超时才 terminate/kill。"""
    if proc is None:
        return
    if shutdown_token and proc.poll() is None:
        try:
            import requests

            resp = requests.post(
                f"http://127.0.0.1:{int(port)}/api/admin/shutdown",
                json={"token": shutdown_token}, timeout=3.0)
            if getattr(resp, "status_code", 0) >= 400:
                LOG.warning("后端拒绝优雅关闭（HTTP %s），将回退 terminate: %s",
                            resp.status_code, getattr(resp, "text", ""))
            else:
                LOG.info("已请求后端优雅关闭（port=%d）", port)
        except Exception as e:
            LOG.warning("请求后端优雅关闭失败（将回退 terminate）: %s", e)
    try:
        proc.wait(timeout=timeout)
        LOG.info("后端已优雅退出")
    except subprocess.TimeoutExpired:
        LOG.warning("后端在 %.1fs 内未退出，执行 terminate", timeout)
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    try:
        log_file.close()
    except Exception:
        pass


def wait_ready(port: int, timeout: float = BACKEND_TIMEOUT,
               proc: subprocess.Popen | None = None) -> bool:
    """轮询 /api/ready：端口通 + DB/关键模块就绪，替代裸 TCP connect。"""
    deadline = time.time() + timeout
    import requests

    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            LOG.error("后端进程提前退出 (returncode=%s)", proc.poll())
            return False
        try:
            resp = requests.get(f"http://127.0.0.1:{int(port)}/api/ready", timeout=1.0)
            if resp.status_code == 200:
                data = resp.json()
                if str(data.get("status") or "") in ("ok", "degraded"):
                    if data.get("failed_modules"):
                        LOG.warning("后端就绪但部分模块导入失败: %s", data["failed_modules"])
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def _load_install_state(base_dir: str) -> dict:
    """读取 V18 state/install.json（不存在返回空 dict）。"""
    path = os.path.join(base_dir, "state", "install.json")
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        LOG.debug("读取 V18 install.json 失败（按未初始化处理）: %s", e)
        return {}


def _v18_app_dir(base_dir: str, state: dict) -> str:
    app_state = state.get("app") if isinstance(state.get("app"), dict) else {}
    slot = str(state.get("active", {}).get("app")
               if isinstance(state.get("active"), dict) else "")
    slot = slot or str(app_state.get("slot") or "")
    if not slot:
        return ""
    path = os.path.join(base_dir, "app", "versions", slot)
    return path if os.path.isdir(path) else ""


def _v18_deps_dir(base_dir: str, state: dict) -> str:
    deps_state = state.get("deps") if isinstance(state.get("deps"), dict) else {}
    slot = str(state.get("active", {}).get("deps")
               if isinstance(state.get("active"), dict) else "")
    slot = slot or str(deps_state.get("slot") or "")
    if not slot:
        return ""
    path = os.path.join(base_dir, "deps", "versions", slot)
    return path if os.path.isdir(path) else ""


def _v18_assets_dir(base_dir: str, state: dict) -> str:
    assets_state = state.get("assets") if isinstance(state.get("assets"), dict) else {}
    slot = str(state.get("active", {}).get("assets")
               if isinstance(state.get("active"), dict) else "")
    slot = slot or str(assets_state.get("slot") or "")
    if not slot:
        return ""
    path = os.path.join(base_dir, "assets", "versions", slot)
    return path if os.path.isdir(path) else ""


def _apply_v18_env(env: dict, base_dir: str, state: dict) -> None:
    """把 V18 安装布局注入后端子进程环境；未初始化时保持旧开发布局。"""
    app_dir = _v18_app_dir(base_dir, state)
    if not app_dir:
        return
    env["XUAN_INSTALL_ROOT"] = base_dir
    env["XUAN_APP_DIR"] = app_dir
    env["XUAN_DATA_ROOT"] = os.path.join(base_dir, "data")
    env["XUAN_STATE_DIR"] = os.path.join(base_dir, "state")
    env["XUAN_CACHE_DIR"] = os.path.join(base_dir, "cache")
    env["XUAN_RUNTIME_DIR"] = os.path.join(base_dir, "runtime")
    deps_dir = _v18_deps_dir(base_dir, state)
    if deps_dir:
        env["XUAN_DEPS_DIR"] = deps_dir
    assets_dir = _v18_assets_dir(base_dir, state)
    if assets_dir:
        env["XUAN_ASSETS_DIR"] = assets_dir


def _v18_python_paths(base_dir: str, internal: str, state: dict) -> list[str]:
    """V18 子进程 sys.path 顺序：app → deps → 旧 runtime → bootstrap internal。"""
    paths: list[str] = []
    app_dir = _v18_app_dir(base_dir, state)
    if app_dir:
        paths.append(app_dir)
        deps_dir = _v18_deps_dir(base_dir, state)
        if deps_dir:
            paths.append(os.path.join(deps_dir, "Lib", "site-packages"))
            paths.append(deps_dir)
    paths.append(base_dir)
    if internal and os.path.isdir(internal):
        paths.append(internal)
    seen: set[str] = set()
    unique: list[str] = []
    for item in paths:
        key = os.path.normcase(os.path.abspath(item))
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def _ensure_app_on_sys_path(base_dir: str) -> str:
    """launcher 进程自己 import backend 前，把 active app slot 放进 sys.path。"""
    app_dir = _v18_app_dir(base_dir, _load_install_state(base_dir))
    if app_dir and app_dir not in sys.path:
        sys.path.insert(0, app_dir)
    return app_dir


def _run_first_v18_migration(base_dir: str) -> dict:
    """安装版首次启动：迁移 V17 config/setting.ini（不碰旧 database/截图）。"""
    if not getattr(sys, "frozen", False) and os.environ.get("XUAN_V18_MIGRATE") != "1":
        return {}
    try:
        _ensure_app_on_sys_path(base_dir)
        from backend.runtime.legacy_migration import (
            find_legacy_root, migrate_legacy_data,
        )
        legacy = find_legacy_root(base_dir, base_dir)
        LOG.info("legacy_root=%s", legacy)
        if legacy is None:
            return {}
        result = migrate_legacy_data(base_dir, legacy)
        LOG.info("V18 旧配置迁移结果: status=%s configs=%s",
                 result.get("status"), result.get("config_files"))
        return result
    except Exception as e:
        LOG.exception("V18 旧配置迁移失败（保留旧文件）: %s", e)
        return {"ok": False, "status": "failed", "errors": [str(e)]}


def _run_legacy_cleanup_after_ready(base_dir: str, state: dict) -> None:
    """配置加载成功后清理旧程序文件；只在 V18 app 已切到 app/versions 时执行。"""
    app_dir = _v18_app_dir(base_dir, state)
    if not app_dir:
        return
    try:
        _ensure_app_on_sys_path(base_dir)
        from backend.runtime.legacy_cleanup import cleanup_legacy
        from backend.runtime.legacy_migration import (
            load_migration_state, mark_cleaned,
        )
        migration_state = load_migration_state(base_dir)
        if str(migration_state.get("status") or "") not in ("validated", "loaded"):
            return
        result = cleanup_legacy(base_dir, base_dir)
        LOG.info("V18 旧文件清理完成: removed=%s failed=%s",
                 result.get("removed"), result.get("failed"))
        mark_cleaned(base_dir)
    except Exception as e:
        LOG.warning("V18 旧文件清理失败（不影响启动）: %s", e)


def start_backend(base_dir: str, py_exe: str, internal: str, log_dir: str,
                  shutdown_token: str = ""):
    """隐藏窗口启动后端子进程，自动选择空闲端口，将 stdout/stderr 重定向到日志文件。"""
    used_port = find_available_port(DEFAULT_PORT)
    if used_port is None:
        LOG.error("无法找到可用端口 (从 %d 起尝试了 %d 个)", DEFAULT_PORT, MAX_PORT_ATTEMPTS)
        return None, None, None

    env = dict(os.environ)
    install_state = _load_install_state(base_dir)
    _apply_v18_env(env, base_dir, install_state)
    paths = _v18_python_paths(base_dir, internal, install_state)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    # 强制后端子进程 stdout/stderr 以 UTF-8 输出（backend.log 以 utf-8 打开），
    # 否则子进程按系统 ANSI 代码页（如 GBK）编码，中文日志（如启动横幅）在文件中乱码
    env["PYTHONIOENCODING"] = "utf-8"
    # 关闭 token 必须真正注入后端子进程；否则 /api/admin/shutdown 会 403，
    # launcher 只能等 8s 后 terminate，lifespan 的设备/DB/adb 清理不会执行。
    if shutdown_token:
        env["XUAN_SHUTDOWN_TOKEN"] = str(shutdown_token)

    flags = 0
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        flags |= getattr(subprocess, "CREATE_NO_WINDOW")

    backend_log = os.path.join(_day_log_dir(log_dir), "backend.log")
    log_file = open(backend_log, "a", encoding="utf-8", buffering=1)
    log_file.write(
        "\n==================== Xuan Backend 进程启动 ====================\n"
        f"启动时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"日志目录: {backend_log}\n"
        "===============================================================\n")
    log_file.flush()

    LOG.info("启动后端: %s -m uvicorn backend.main:app --port %d (cwd=%s)", py_exe, used_port, base_dir)
    proc = subprocess.Popen(
        [py_exe, "-m", "uvicorn", "backend.main:app",
         "--host", "127.0.0.1", "--port", str(used_port)],
        cwd=base_dir,
        env=env,
        creationflags=flags,
        stdout=log_file,
        stderr=log_file,
    )
    return proc, log_file, used_port


def _schedule_autoclose(window, seconds: int):
    """测试/演示用：N 秒后自动关闭窗口（正常使用不传 --autoclose）。

    ``window`` 是 Qt UI 子进程的 ``subprocess.Popen``（见 ``_close_ui``）。
    """
    if seconds and seconds > 0:
        def _closer():
            time.sleep(seconds)
            _close_ui(window)
        threading.Thread(target=_closer, daemon=True).start()


def _remove_restart_request(base_dir: str):
    """删除重启请求文件（log/restart_request.json）。"""
    try:
        req_path = os.path.join(base_dir, "log", "restart_request.json")
        if os.path.exists(req_path):
            os.remove(req_path)
            LOG.info("已移除重启请求文件")
    except Exception as e:
        LOG.warning("移除重启请求文件失败: %s", e)


def _relaunch_cmd(base_dir: str) -> list:
    """返回重启当前程序的命令：打包模式启动 Xuan.exe；开发模式重新运行 launcher.py。"""
    if getattr(sys, "frozen", False):
        return [os.path.join(base_dir, "Xuan.exe")]
    return [sys.executable, os.path.join(base_dir, "launcher.py")]


def stop_adb_server(base_dir: str = ""):
    """程序退出时停止全局 adb server，避免退出后残留 adb 进程（issue #4）。

    必须使用**项目自带**的 adb：用户的本地 adb（不同版本）与本程序使用的
    server 可能是两个进程，用错二进制会杀掉/干扰另一个 server。
    清理失败不影响程序退出，但会记录日志供排查。
    """
    exe = _find_bundled_adb(base_dir or get_base_dir()) or "adb"
    # adb.exe 是控制台程序；Xuan.exe（windowed launcher）直接 spawn 时，Windows
    # 会为它新开一个控制台/Windows Terminal 窗口，关闭程序时黑框一闪（0.18.5 实测）。
    # 必须 CREATE_NO_WINDOW；capture_output 仍可正常读取输出。
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [exe, "kill-server"], capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="ignore",
            creationflags=no_window,
        )
        if result.returncode == 0:
            LOG.info("adb server 已停止（adb kill-server）")
        else:
            LOG.warning(
                "adb kill-server 返回非零（%s）：%s", result.returncode,
                (result.stdout + result.stderr).strip()[:300],
            )
    except FileNotFoundError:
        LOG.info("未找到 adb，跳过 adb server 清理")
    except subprocess.TimeoutExpired:
        LOG.warning("adb kill-server 执行超时，可能仍有 adb 进程残留")
    except Exception as e:
        LOG.warning("adb kill-server 执行异常: %s", e)


def _read_json(path: str) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_atomic(path: str, payload: dict) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, target)


def _mark_v18_healthy(base_dir: str) -> None:
    install_path = os.path.join(base_dir, "state", "install.json")
    install_state = _read_json(install_path)
    if not install_state.get("pending_health"):
        return
    install_state["pending_health"] = False
    install_state["health_attempted"] = False
    install_state["healthy_at"] = datetime.now().isoformat(timespec="seconds")
    _write_json_atomic(install_path, install_state)
    state_path = os.path.join(base_dir, "state", "update.json")
    update_state = _read_json(state_path)
    if update_state:
        update_state.update({"phase": "done", "error": ""})
        _write_json_atomic(state_path, update_state)


def _recover_pending_v18_update(base_dir: str) -> bool:
    """上次应用后未通过健康检查：启动时切回 previous active slot。"""
    install_path = os.path.join(base_dir, "state", "install.json")
    install_state = _read_json(install_path)
    if not install_state.get("pending_health"):
        return False
    if not install_state.get("health_attempted"):
        # 应用后的第一次启动：先尝试新 slot；失败/崩溃后下一次启动才回滚
        install_state["health_attempted"] = True
        _write_json_atomic(install_path, install_state)
        return False
    previous = install_state.get("previous") or {}
    if not previous:
        return False
    for key in ("app", "deps", "assets"):
        if previous.get(key):
            install_state[key] = previous[key]
    if previous.get("active"):
        install_state["active"] = previous["active"]
    install_state["pending_health"] = False
    install_state["health_attempted"] = False
    install_state["recovered_at"] = datetime.now().isoformat(timespec="seconds")
    _write_json_atomic(install_path, install_state)
    state_path = os.path.join(base_dir, "state", "update.json")
    update_state = _read_json(state_path)
    if update_state:
        update_state.update({"phase": "failed",
                             "error": "new slot failed health check; rolled back"})
        _write_json_atomic(state_path, update_state)
    LOG.warning("V18 上次更新未通过健康检查，已切回 previous slot")
    return True


def _verify_staged_manifest(base_dir: str, update_state: dict,
                            *, expect_version: bool = True) -> bool:
    """launcher 最终验签：用当前 runtime 的旧 app（可信）验证已暂存 envelope。

    ``expect_version=False`` 用于回滚：回滚目标是旧版本，但 envelope 仍然是
    触发本次更新的新版本 manifest，不能要求 manifest.version == target.version。
    """
    envelope = update_state.get("manifest_envelope") or {}
    if not envelope:
        # 兼容无 envelope 的旧测试/本地状态；真实更新必须携带
        return True
    state = _load_install_state(base_dir)
    runtime_py = os.path.join(base_dir, "runtime", "python.exe")
    if not os.path.exists(runtime_py):
        LOG.error("V18 更新验签失败：runtime/python.exe 不存在")
        return False
    env = dict(os.environ)
    _apply_v18_env(env, base_dir, state)
    env.pop("PYTHONPATH", None)  # 隔离解释器用 sitecustomize 的 active 路径
    script = (
        "import sys\n"
        "from backend.services.update_v18.manifest import load_envelope, public_keys_from_env\n"
        "try:\n"
        "    data = load_envelope(sys.stdin.buffer.read(), public_keys=public_keys_from_env())\n"
        "    print(str((data.get('release') or {}).get('version') or ''))\n"
        "except Exception as e:\n"
        "    print('VERIFY_ERROR:' + str(e))\n"
        "    raise SystemExit(2)\n"
    )
    try:
        result = subprocess.run(
            [runtime_py, "-B", "-c", script], input=json.dumps(
                envelope, ensure_ascii=False).encode("utf-8"),
            env=env, cwd=base_dir, capture_output=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (result.stdout or b"").decode("utf-8", errors="replace").strip()
        if result.returncode != 0 or not out:
            detail = (result.stderr or b"").decode("utf-8", errors="replace")[-1000:]
            LOG.error("V18 更新 manifest 验签失败: %s %s", out, detail)
            return False
        target_version = str((update_state.get("target") or {}).get("version") or "")
        if expect_version and target_version and out != target_version:
            LOG.error("V18 manifest 版本不匹配: manifest=%s target=%s", out, target_version)
            return False
        LOG.info("V18 更新 manifest 验签通过: version=%s", out)
        return True
    except Exception as e:
        LOG.warning("V18 更新 manifest 验签异常: %s", e)
        return False


def _apply_staged_v18_update(base_dir: str) -> bool:
    """应用 backend 暂存的 app/deps/assets；只由 launcher 在进程停止后调用。"""
    state_path = os.path.join(base_dir, "state", "update.json")
    update_state = _read_json(state_path)
    if str(update_state.get("phase") or "") not in ("apply-requested", "staged"):
        return False
    staging = Path(str(update_state.get("staged_dir") or ""))
    if not staging.is_dir():
        LOG.error("V18 更新暂存目录不存在: %s", staging)
        update_state.update({"phase": "failed", "error": "staging missing"})
        _write_json_atomic(state_path, update_state)
        return False
    if not _verify_staged_manifest(base_dir, update_state):
        update_state.update({"phase": "failed", "error": "manifest signature verification failed"})
        _write_json_atomic(state_path, update_state)
        return False
    install_path = os.path.join(base_dir, "state", "install.json")
    install_state = _read_json(install_path)
    backups = Path(base_dir) / "state" / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    if Path(install_path).is_file():
        shutil.copy2(install_path,
                     backups / ("install-" + datetime.now().strftime("%Y%m%d%H%M%S") + ".json"))
    target = update_state.get("target") or {}
    version = str(target.get("version") or "")
    previous = {
        "active": dict(install_state.get("active") or {}),
        "app": dict(install_state.get("app") or {}),
        "deps": dict(install_state.get("deps") or {}),
        "assets": dict(install_state.get("assets") or {}),
    }
    try:
        for kind in ("app", "deps", "assets"):
            artifact_id = str(target.get(f"{kind}_id") or "")
            if not artifact_id:
                continue
            source = staging / kind / "unpacked"
            if not source.is_dir():
                source = staging / kind
            if not source.is_dir():
                raise RuntimeError(f"缺少 {kind} 暂存目录")
            target_dir = Path(base_dir) / kind / "versions" / artifact_id
            target_dir.parent.mkdir(parents=True, exist_ok=True)
            if target_dir.exists():
                shutil.rmtree(target_dir)
            # 同一卷内优先 rename；失败则 copy
            try:
                os.replace(str(source), str(target_dir))
            except OSError:
                shutil.copytree(source, target_dir)
            install_state.setdefault("active", {})[kind] = artifact_id
            if kind == "app":
                # V18 数据库由开发者维护：app 更新同步覆盖 data/database.db
                db_src = target_dir / "src" / "database.db"
                if db_src.is_file():
                    data_dir = Path(base_dir) / "data"
                    data_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(db_src, data_dir / "database.db")
                install_state["app"] = {
                    "id": artifact_id,
                    "version": version,
                    "commit": str(target.get("commit") or ""),
                    "channel": str(target.get("channel") or "stable"),
                    "slot": artifact_id,
                }
            elif kind in ("deps", "assets"):
                install_state[kind] = {"id": artifact_id, "slot": artifact_id}
        install_state.setdefault("schema", 1)
        install_state["updated_at"] = datetime.now().isoformat(timespec="seconds")
        install_state["pending_health"] = True
        install_state["previous"] = previous
        _write_json_atomic(install_path, install_state)
        update_state.update({"phase": "applied", "error": ""})
        _write_json_atomic(state_path, update_state)
        LOG.info("V18 更新已应用: version=%s", version)
        return True
    except Exception as e:
        LOG.exception("V18 更新应用失败: %s", e)
        update_state.update({"phase": "failed", "error": str(e)})
        _write_json_atomic(state_path, update_state)
        return False


def _check_v18_update_request(base_dir: str) -> dict:
    """返回需要 launcher 处理的更新/回滚请求。"""
    update_state = _read_json(os.path.join(base_dir, "state", "update.json"))
    phase = str(update_state.get("phase") or "")
    if phase == "apply-requested":
        installer = str(update_state.get("installer") or "")
        if installer:
            return {"mode": "full", "installer": installer, "source": "v18",
                    "update_state": update_state}
        return {"mode": "v18-update", "source": "v18", "update_state": update_state}
    if phase == "rollback-requested":
        return {"mode": "v18-rollback", "source": "v18", "target": update_state.get("target") or {}}
    return {}


def _apply_v18_rollback(base_dir: str) -> bool:
    """把 active.app 切到指定 app slot（回滚只需改指针）。"""
    state_path = os.path.join(base_dir, "state", "update.json")
    update_state = _read_json(state_path)
    target_version = str((update_state.get("target") or {}).get("version") or "")
    if not _verify_staged_manifest(base_dir, update_state, expect_version=False):
        update_state.update({"phase": "failed", "error": "manifest signature verification failed"})
        _write_json_atomic(state_path, update_state)
        return False
    install_path = os.path.join(base_dir, "state", "install.json")
    install_state = _read_json(install_path)
    app_root = Path(base_dir) / "app" / "versions"
    candidates = [p.name for p in app_root.iterdir() if p.is_dir()] if app_root.is_dir() else []
    slot = ""
    for name in candidates:
        if target_version and name == f"app-{target_version}":
            slot = name
            break
    if not slot and candidates:
        # 不限版本：优先选择不是当前 active 的最新 slot
        current = str((install_state.get("active") or {}).get("app") or "")
        slot = next((name for name in sorted(candidates, reverse=True)
                     if name != current), "")
    if not slot:
        LOG.error("V18 回滚失败：没有可用的 app slot")
        return False
    # 回滚后 install.json 的 app.version 必须跟实际运行的新 slot 一致；
    # 否则下一次检查更新会误判当前版本，UI/更新横幅也会显示错误版本。
    import re
    app_state = install_state.setdefault("app", {})
    app_state["id"] = slot
    app_state["slot"] = slot
    app_state["version"] = target_version or slot.removeprefix("app-")
    try:
        build_info = (app_root / slot / "_build_info.py").read_text(encoding="utf-8")
        commit = re.search(r'__commit__\s*=\s*["\']([^"\']+)["\']', build_info)
        if commit:
            app_state["commit"] = commit.group(1).strip()
    except Exception:
        pass
    install_state.setdefault("active", {})["app"] = slot
    _write_json_atomic(install_path, install_state)
    update_state.update({"phase": "done", "error": "",
                         "message": f"已回滚到 {slot}"})
    _write_json_atomic(state_path, update_state)
    LOG.info("V18 已回滚到 app slot=%s", slot)
    return True


def _poll_restart_request(window, base_dir: str, pending_restart: dict):
    """后台线程轮询 log/restart_request.json，检测到更新重启请求后关闭 UI。

    ``window`` 是 Qt UI 的 ``subprocess.Popen``（有 ``terminate()``）。
    """
    req_path = os.path.join(base_dir, "log", "restart_request.json")
    while True:
        try:
            v18_request = _check_v18_update_request(base_dir)
            if v18_request:
                LOG.info("检测到 V18 更新/回滚请求: %s", v18_request.get("mode"))
                pending_restart.update(v18_request)
                _close_ui(window)
                return
            if os.path.exists(req_path):
                with open(req_path, "r", encoding="utf-8") as f:
                    req = json.load(f)
                if req and req.get("mode") in ("hot", "full"):
                    LOG.info("检测到更新重启请求: %s", req)
                    pending_restart.update(req)
                    _close_ui(window)
                    return
        except Exception as e:
            # 轮询是后台守护线程：单次异常不该让它静默退出（否则更新后不重启）
            LOG.debug("轮询重启请求异常: %s", e)
        time.sleep(1)


def _close_ui(window) -> None:
    """关闭 UI：v0.18 起只有 Qt UI 子进程（``subprocess.Popen.terminate()``）。"""
    terminate = getattr(window, "terminate", None)
    if callable(terminate):
        try:
            terminate()
            LOG.info("已结束 Qt UI 子进程")
        except Exception as e:
            LOG.warning("结束 Qt UI 子进程失败: %s", e)


def _ui_mode(base_dir: str = "") -> str:
    """UI 后端：**v0.18 起固定 ``qt``**（Vue/pywebview 回退已移除）。

    保留函数是为了兼容历史配置与回归用例：旧的 ``XUAN_UI=vue`` 或
    ``setting.ini [助手设置] UI后端=vue`` 一律忽略并记录一次警告。
    """
    env = (os.environ.get("XUAN_UI") or "").strip().lower()
    if env and env != "qt":
        LOG.warning("忽略 XUAN_UI=%s：v0.18 已移除 Vue 回退，强制使用 Qt", env)
    try:
        import configparser
        ini = os.path.join(base_dir, "setting.ini") if base_dir else ""
        parser = configparser.ConfigParser()
        if ini:
            parser.read(ini, encoding="utf-8")
        value = (parser.get("助手设置", "UI后端", fallback="") or "").strip().lower()
        if value and value != "qt":
            LOG.warning("忽略 setting.ini UI后端=%s：v0.18 已移除 Vue 回退", value)
    except Exception as e:
        LOG.debug("读取 UI后端 设置失败（按 qt 处理）: %s", e)
    return "qt"


def _launcher_log_dir(base_dir: str) -> str:
    """V18 布局下 launcher 日志也进 data/log；升级前/开发模式仍用根 log。"""
    if _load_install_state(base_dir):
        return os.path.join(base_dir, "data", "log")
    return os.path.join(base_dir, "log")


def _setup_launcher_logging(base_dir: str) -> str:
    log_dir = _launcher_log_dir(base_dir)
    os.makedirs(log_dir, exist_ok=True)
    _setup_logging(os.path.join(_day_log_dir(log_dir), "launcher.log"))
    return log_dir


def _schedule_config_dir(base_dir: str) -> str:
    """预约字段所在配置目录：V18 安装版 data/config，开发/旧布局 config。"""
    if _load_install_state(base_dir) or os.path.isdir(
            os.path.join(base_dir, "data", "config")):
        return os.path.join(base_dir, "data", "config")
    return os.path.join(base_dir, "config")


def _find_schedule_entry(base_dir: str, entry_id: str):
    """在配置 JSON 的「预约启动」字段里找条目，返回 (config_id, entry) 或 None。

    这里只读配置，不启动后端：任务计划唤醒进程必须足够短、足够可靠。
    """
    eid = str(entry_id or "").strip()
    if not eid:
        return None
    cfg_dir = _schedule_config_dir(base_dir)
    if not os.path.isdir(cfg_dir):
        return None
    try:
        paths = sorted(Path(cfg_dir).glob("*.json"))
    except OSError as e:
        LOG.warning("读取配置目录失败（%s）: %s", cfg_dir, e)
        return None
    for path in paths:
        if path.name.endswith(".bak"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception as e:
            LOG.debug("忽略无法解析的配置 %s: %s", path.name, e)
            continue
        if not isinstance(data, dict):
            continue
        entries = data.get("预约启动")
        if not isinstance(entries, list):
            continue
        for raw in entries:
            if (isinstance(raw, dict)
                    and str(raw.get("id") or "").strip() == eid):
                return path.stem, raw
    return None


def _existing_instance_pid(base_dir: str) -> int | None:
    """检查已有 Xuan 实例（仅看 pid 存活+映像名，不杀进程/不清理端口）。"""
    pid_file = os.path.join(base_dir, "xuan.pid")
    try:
        with open(pid_file, "r") as f:
            pid = int(f.read().strip())
    except (ValueError, OSError):
        return None
    if not _pid_is_alive(pid):
        return None
    image = _tasklist_image(pid) if sys.platform == "win32" else None
    if image is None:
        return pid
    low = image.lower()
    if "xuan" in low or "python" in low:
        return pid
    return None


@contextlib.contextmanager
def _scheduled_wake_mutex(timeout_ms: int = 5000):
    """同一会话内串行化“检查实例 → 拉起正常实例”，降低并发唤醒重复 spawn。"""
    if os.name != "nt":
        yield
        return
    handle = None
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        k32.CreateMutexW.restype = ctypes.c_void_p
        handle = k32.CreateMutexW(None, False, "Local\\Xuan-ScheduledWake")
        if handle:
            k32.WaitForSingleObject(ctypes.c_void_p(handle), int(timeout_ms))
    except Exception as e:
        LOG.debug("预约唤醒互斥锁不可用（继续执行）: %s", e)
        handle = None
    try:
        yield
    finally:
        if handle:
            try:
                import ctypes

                k32 = ctypes.windll.kernel32
                k32.ReleaseMutex(ctypes.c_void_p(handle))
                k32.CloseHandle(ctypes.c_void_p(handle))
            except Exception:
                pass


def _launcher_command(base_dir: str) -> list[str]:
    """与当前启动方式一致的正常 launcher 命令（安装版 Xuan.exe；开发=python launcher.py）。"""
    exe = os.path.join(base_dir, "Xuan.exe")
    if os.path.isfile(exe):
        return [exe]
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, os.path.join(base_dir, "launcher.py")]


def _run_scheduled_wake(entry_id: str) -> int:
    """任务计划动作：短生命周期检查 + 必要时拉起正常 Xuan（不启动后端/不执行启动链）。

    - 条目不存在/已取消：直接退出 0；
    - 已有实例：退出 0，不发 raise，不打扰托盘；运行中的内存定时器会处理；
    - 无实例：detached 启动正常 launcher（带 XUAN_SCHEDULED_WAKE=1 → UI --tray），
      本进程退出；正常实例加载配置后由 StartSchedule.check_due 补跑/触发。
    """
    base_dir = get_base_dir()
    _setup_launcher_logging(base_dir)
    eid = str(entry_id or "").strip()
    LOG.info("--scheduled-wake 启动（entry=%s）", eid or "<empty>")
    if not eid:
        LOG.error("--scheduled-wake 缺少预约条目 id")
        return 2
    with _scheduled_wake_mutex():
        found = _find_schedule_entry(base_dir, eid)
        if found is None:
            LOG.info("预约条目不存在或已取消（%s），无需唤醒", eid)
            return 0
        config_id, _entry = found
        pid = _existing_instance_pid(base_dir)
        if pid is not None:
            LOG.info("已有 Xuan 实例运行（PID=%s），任务计划仅唤醒："
                     "交由运行中的内存定时器处理（不置前）", pid)
            return 0
        cmd = _launcher_command(base_dir)
        env = dict(os.environ)
        env["XUAN_SCHEDULED_WAKE"] = "1"
        env["XUAN_SCHEDULED_WAKE_ENTRY"] = eid
        flags = 0
        if sys.platform == "win32":
            flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                     | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                     | getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            proc = subprocess.Popen(
                cmd, cwd=base_dir, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True, creationflags=flags)
            LOG.info("已唤起正常 Xuan 实例（pid=%s，config=%s，entry=%s），"
                     "本进程退出；由新实例加载预约并触发", proc.pid, config_id, eid)
        except Exception as e:
            LOG.error("拉起正常 Xuan 实例失败: %s", e)
            return 1
        # 等一下 pid 文件出现（最多 3s）：减少并发唤醒重复拉起，也让单实例稳定接管
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            if _existing_instance_pid(base_dir) is not None:
                break
            time.sleep(0.1)
        return 0


def _start_qt_ui(base_dir: str, py_exe: str, internal: str, port: int,
                 *, tray: bool = False):
    """以子进程启动 Qt UI（``python -m ui.main --port N``），返回 Popen 或 None。

    ``tray=True``（由任务计划唤醒拉起）：UI 启动后隐藏到托盘，不弹主窗口。
    """
    env = dict(os.environ)
    install_state = _load_install_state(base_dir)
    _apply_v18_env(env, base_dir, install_state)
    paths = _v18_python_paths(base_dir, internal, install_state)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    env["PYTHONIOENCODING"] = "utf-8"
    cwd = _v18_app_dir(base_dir, install_state) or base_dir
    cmd = [py_exe, "-X", "utf8", "-m", "ui.main", "--port", str(port)]
    if tray:
        cmd.append("--tray")
    try:
        # Qt UI 是 console 子进程；不隐藏会留下一个空白命令行窗口。
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, creationflags=flags,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except Exception as e:
        LOG.error("启动 Qt UI 失败: %s", e)
        return None
    LOG.info("Qt UI 已启动 (pid=%s, port=%d)", proc.pid, port)
    return proc


def _run(show_window: bool, autoclose: int = 0, force_restart: bool = False) -> int:
    base_dir = get_base_dir()
    scheduled_wake = os.environ.get("XUAN_SCHEDULED_WAKE") == "1"
    log_dir = _setup_launcher_logging(base_dir)

    # 启动横幅（启动时间 / 客户端版本 / Commit），便于在 launcher.log 中快速定位每次运行
    LOG.info("%s", _startup_banner(base_dir))
    if scheduled_wake:
        LOG.info("本次为任务计划唤醒启动：UI 最小化到托盘（entry=%s）",
                 os.environ.get("XUAN_SCHEDULED_WAKE_ENTRY") or "")

    # 统一 adb 路径（必须在后端子进程启动前写入环境，子进程继承 ADBUTILS_ADB_PATH）
    _ensure_bundled_adb_env(base_dir)

    # 统一退出出口：记录退出横幅（时间 + 原因）后返回退出码
    def _finish(exit_code: int, reason: str) -> int:
        LOG.info("%s", _exit_banner(base_dir, reason))
        return exit_code

    # 单实例检测（必须在日志初始化之后，但要在其他操作之前）
    # 任务计划唤醒拉起的子进程发现已有实例时静默退出（不发 raise，不弹托盘窗口）
    ensure_single_instance(base_dir, interactive=show_window,
                           force_restart=force_restart,
                           notify_existing=not scheduled_wake)

    py_exe, internal = get_python_and_internal(base_dir)
    LOG.info("base_dir=%s python=%s", base_dir, py_exe)

    # 依赖检查
    if not check_dependencies(py_exe, base_dir, internal):
        LOG.error("Python 环境缺少必要依赖 (uvicorn / fastapi)，请确保已安装或打包正确。")
        _remove_pid_file(base_dir)
        return _finish(1, "启动失败：Python 环境缺少必要依赖 (uvicorn / fastapi)")

    # UI 可用性检查（U4b）：v0.18 起 Qt 是唯一入口、没有 Vue 回退。打包漏了
    # PySide6/ui 源码时必须提前失败，而不是让用户看到一个白窗口。
    ui_mode = _ui_mode(base_dir)
    qt_ok, qt_error = check_qt_ui(py_exe, base_dir, internal)
    if not qt_ok:
        _remove_pid_file(base_dir)
        return _finish(1, f"启动失败：Qt UI 不可用（{qt_error}）")
    LOG.info("UI 后端: %s", ui_mode)

    # V18 上次应用后若未完成健康检查，先回滚 active slot
    _recover_pending_v18_update(base_dir)
    # V18 首次启动：迁移 V17 用户配置（仅 config/setting.ini；失败保留旧文件）
    _run_first_v18_migration(base_dir)
    install_state = _load_install_state(base_dir)

    # 启动后端（临时关闭 token 只传给后端子进程；launcher 退出时用它请求优雅关闭）
    shutdown_token = secrets.token_urlsafe(24)
    proc, log_file, used_port = start_backend(
        base_dir, py_exe, internal, log_dir, shutdown_token=shutdown_token)
    if proc is None:
        _remove_pid_file(base_dir)
        return _finish(1, "启动失败：无法启动后端进程")

    # 等待端口就绪（后端进程提前退出时立即失败，避免干等满超时）
    if not wait_ready(used_port, timeout=BACKEND_TIMEOUT, proc=proc):
        LOG.error("后端在 %s 秒内未能就绪 (端口 %d)，请查看 %s 获取详细错误",
                  BACKEND_TIMEOUT, used_port,
                  os.path.join(_day_log_dir(log_dir), "backend.log"))
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()
        _remove_pid_file(base_dir)
        return _finish(1, f"启动失败：后端在 {BACKEND_TIMEOUT} 秒内未就绪（端口 {used_port}）")

    LOG.info("后端已就绪 http://127.0.0.1:%d", used_port)
    _mark_v18_healthy(base_dir)
    # 配置加载成功后才清理旧程序文件；未初始化 V18 app slot 时不清理
    install_state = _load_install_state(base_dir)
    _run_legacy_cleanup_after_ready(base_dir, install_state)

    if not show_window:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()
        _remove_pid_file(base_dir)
        # 自检也可能触发 adb server 启动（如 /serial-list），退出前统一清理
        stop_adb_server()
        LOG.info("自检完成：后端就绪 + UI 模式=%s", ui_mode)
        return _finish(0, f"自检完成（UI={ui_mode}），正常退出")

    # 正常模式：启动 Qt UI 子进程（v0.18 起唯一界面）
    pending_restart: dict = {}
    LOG.info("UI 后端: %s", ui_mode)

    ui_handle = _start_qt_ui(base_dir, py_exe, internal, used_port,
                             tray=scheduled_wake)
    if ui_handle is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()
        _remove_pid_file(base_dir)
        return _finish(1, "启动失败：Qt UI 子进程未能启动")

    _schedule_autoclose(ui_handle, autoclose)
    threading.Thread(
        target=_poll_restart_request, args=(ui_handle, base_dir, pending_restart),
        daemon=True).start()
    exit_code = ui_handle.wait()
    LOG.info("Qt UI 已退出 (exit=%s)", exit_code)

    # 窗口关闭后清理后端：优先走 /api/admin/shutdown，让 lifespan 释放设备/DB/adb
    _graceful_stop_backend(proc, used_port, shutdown_token, log_file)
    _remove_pid_file(base_dir)

    # 程序退出时清理 adb server（issue #4：避免退出后残留 adb 进程）
    stop_adb_server()

    # 处理更新后的自动重启
    mode = pending_restart.get("mode")
    if mode:
        _remove_restart_request(base_dir)
        if mode == "hot":
            LOG.info("热更新完成，自动重启程序 ...")
            subprocess.Popen(_relaunch_cmd(base_dir))
        elif mode == "full":
            installer = pending_restart.get("installer")
            if pending_restart.get("source") == "v18":
                if not _verify_staged_manifest(
                        base_dir, pending_restart.get("update_state") or {}):
                    LOG.error("V18 安装包 manifest 验签失败，拒绝启动安装器")
                    installer = ""
            if installer and os.path.exists(installer):
                if pending_restart.get("source") == "v18":
                    ustate = dict(pending_restart.get("update_state") or {})
                    ustate.update({"phase": "installing",
                                   "error": ""})
                    _write_json_atomic(
                        os.path.join(base_dir, "state", "update.json"), ustate)
                LOG.info("大更新：启动安装器静默安装并重启：%s", installer)
                # Inno Setup 静默参数（替代 NSIS /S）：/VERYSILENT 无界面、/SUPPRESSMSGBOXES
                # 抑制对话框、/NORESTART 不重启；/AUTOSTART 为自定义参数，安装完成后自动启动 Xuan
                subprocess.Popen([installer, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/AUTOSTART"])
            else:
                LOG.error("大更新安装包缺失，跳过自动重启（%s）", installer)
        elif mode == "v18-update":
            ok = _apply_staged_v18_update(base_dir)
            LOG.info("V18 更新应用%s，自动重启程序", "成功" if ok else "失败")
            subprocess.Popen(_relaunch_cmd(base_dir))
        elif mode == "v18-rollback":
            _apply_v18_rollback(base_dir)
            subprocess.Popen(_relaunch_cmd(base_dir))
    LOG.info("已退出")
    if mode == "hot":
        return _finish(0, "热更新完成，自动重启程序")
    if mode == "full":
        return _finish(0, "大更新完成，自动重启程序")
    if mode == "v18-update":
        return _finish(0, "V18 更新完成，自动重启程序")
    if mode == "v18-rollback":
        return _finish(0, "V18 回滚完成，自动重启程序")
    return _finish(0, "窗口关闭，正常退出")


def main():
    args = sys.argv[1:]
    autoclose = 0
    force_restart = "--force-restart" in args
    scheduled_entry = None
    for i, a in enumerate(args):
        if a == "--scheduled-wake":
            scheduled_entry = args[i + 1] if i + 1 < len(args) else ""
            break
        if a.startswith("--scheduled-wake="):
            scheduled_entry = a.split("=", 1)[1]
            break
    if scheduled_entry is not None:
        try:
            return _run_scheduled_wake(scheduled_entry)
        except Exception:
            LOG.exception("--scheduled-wake 处理异常")
            return 1
    for i, a in enumerate(args):
        if a == "--autoclose" and i + 1 < len(args):
            try:
                autoclose = int(args[i + 1])
            except ValueError:
                pass
    try:
        return _run(show_window="--selftest" not in args, autoclose=autoclose,
                    force_restart=force_restart)
    except Exception:
        # 未捕获异常：记录退出横幅（含原因）后以失败码退出，便于在 launcher.log 定位
        LOG.exception("程序异常退出")
        try:
            LOG.info("%s", _exit_banner(get_base_dir(), reason=f"程序异常退出：{sys.exc_info()[1]}"))
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
