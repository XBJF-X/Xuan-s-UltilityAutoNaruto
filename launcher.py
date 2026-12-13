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
import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import signal
from datetime import datetime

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
    """读取项目根目录下的文本文件；不存在或读取失败返回空串。"""
    try:
        path = os.path.join(base_dir, name)
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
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
            check_cmd, env=env, capture_output=True, text=True, timeout=30,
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
            capture_output=True, text=True, timeout=10, creationflags=flags,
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
            capture_output=True, text=True, timeout=15, creationflags=flags,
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
                           force_restart: bool = False):
    """保证单实例：已有实例就**直接退出**（幂等），不再询问/杀进程。

    * 默认（``force_restart=False``）：发现存活实例 → 尽力把它的窗口拉到最前 → 退出 0；
    * ``force_restart=True``（更新器 / 手动 ``--force-restart``）：保留旧的"杀掉再启动"，
      用于热更新后必须换进程的场景。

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
            if image is None or "xuan" in image.lower():
                if not force_restart:
                    LOG.info("检测到已在运行的实例 (PID=%d)，本次启动直接退出", old_pid)
                    if _notify_existing_ui():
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


def start_backend(base_dir: str, py_exe: str, internal: str, log_dir: str,
                  shutdown_token: str = ""):
    """隐藏窗口启动后端子进程，自动选择空闲端口，将 stdout/stderr 重定向到日志文件。"""
    used_port = find_available_port(DEFAULT_PORT)
    if used_port is None:
        LOG.error("无法找到可用端口 (从 %d 起尝试了 %d 个)", DEFAULT_PORT, MAX_PORT_ATTEMPTS)
        return None, None, None

    env = dict(os.environ)
    paths = [base_dir]
    if internal and os.path.isdir(internal):
        paths.append(internal)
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
    try:
        result = subprocess.run(
            [exe, "kill-server"], capture_output=True, text=True, timeout=15,
            encoding="utf-8", errors="ignore",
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


def _poll_restart_request(window, base_dir: str, pending_restart: dict):
    """后台线程轮询 log/restart_request.json，检测到更新重启请求后关闭 UI。

    ``window`` 是 Qt UI 的 ``subprocess.Popen``（有 ``terminate()``）。
    """
    req_path = os.path.join(base_dir, "log", "restart_request.json")
    while True:
        try:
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


def _start_qt_ui(base_dir: str, py_exe: str, internal: str, port: int):
    """以子进程启动 Qt UI（``python -m ui.main --port N``），返回 Popen 或 None。"""
    env = dict(os.environ)
    paths = [base_dir]
    if internal and os.path.isdir(internal):
        paths.append(internal)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [py_exe, "-X", "utf8", "-m", "ui.main", "--port", str(port)]
    try:
        proc = subprocess.Popen(cmd, cwd=base_dir, env=env)
    except Exception as e:
        LOG.error("启动 Qt UI 失败: %s", e)
        return None
    LOG.info("Qt UI 已启动 (pid=%s, port=%d)", proc.pid, port)
    return proc


def _run(show_window: bool, autoclose: int = 0, force_restart: bool = False) -> int:
    base_dir = get_base_dir()
    log_dir = os.path.join(base_dir, "log")
    os.makedirs(log_dir, exist_ok=True)
    _setup_logging(os.path.join(_day_log_dir(log_dir), "launcher.log"))

    # 启动横幅（启动时间 / 客户端版本 / Commit），便于在 launcher.log 中快速定位每次运行
    LOG.info("%s", _startup_banner(base_dir))

    # 统一 adb 路径（必须在后端子进程启动前写入环境，子进程继承 ADBUTILS_ADB_PATH）
    _ensure_bundled_adb_env(base_dir)

    # 统一退出出口：记录退出横幅（时间 + 原因）后返回退出码
    def _finish(exit_code: int, reason: str) -> int:
        LOG.info("%s", _exit_banner(base_dir, reason))
        return exit_code

    # 单实例检测（必须在日志初始化之后，但要在其他操作之前）
    # 交互模式（有窗口）检测到旧进程时弹窗询问；--selftest 不弹窗，自动清理旧进程
    ensure_single_instance(base_dir, interactive=show_window, force_restart=force_restart)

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

    ui_handle = _start_qt_ui(base_dir, py_exe, internal, used_port)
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
            if installer and os.path.exists(installer):
                LOG.info("大更新：启动安装器静默安装并重启：%s", installer)
                # Inno Setup 静默参数（替代 NSIS /S）：/VERYSILENT 无界面、/SUPPRESSMSGBOXES
                # 抑制对话框、/NORESTART 不重启；/AUTOSTART 为自定义参数，安装完成后自动启动 Xuan
                subprocess.Popen([installer, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/AUTOSTART"])
            else:
                LOG.error("大更新安装包缺失，跳过自动重启（%s）", installer)
    LOG.info("已退出")
    if mode == "hot":
        return _finish(0, "热更新完成，自动重启程序")
    if mode == "full":
        return _finish(0, "大更新完成，自动重启程序")
    return _finish(0, "窗口关闭，正常退出")


def main():
    args = sys.argv[1:]
    autoclose = 0
    force_restart = "--force-restart" in args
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
