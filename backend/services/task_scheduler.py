# -*- coding: utf-8 -*-
"""Windows 任务计划接入（预约启动的“到点唤醒”层）。

设计边界（2026-12-15 定稿，见 docs/schedule-start-windows-task-scheduler.md）：

* **任务计划只负责唤醒**：动作固定为 ``Xuan.exe --scheduled-wake <entry_id>``；
  启动模拟器/火影/调度器由 Xuan 自己的 ``launch-chain`` 执行，任务计划不碰业务。
* 预约数据存在各配置的 ``预约启动`` 字段；任务名由条目 id 派生：
  ``Xuan-ScheduleStart-<id>``；任务计划状态实时查询，不重复存盘。
* 任务以当前交互用户登记（InteractiveToken / LeastPrivilege），不要求管理员；
  只在该用户已登录会话中有效。
* 查询/登记/删除失败抛 :class:`TaskSchedulerError` —— 上层必须显式处理，
  不能吞掉异常假装成功（注册失败时不允许写入预约）。
* 测试隔离：``XUAN_TEST_ISOLATION=1`` 默认注入内存 fake；也可用
  ``XUAN_SCHEDULE_TASK_BACKEND=fake|windows`` 显式指定。测试绝不创建真实任务。
"""
from __future__ import annotations

import base64
import copy
import json
import locale
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable
from xml.sax.saxutils import escape as _xml_escape

logger = logging.getLogger("TaskScheduler")

TASK_PREFIX = "Xuan-ScheduleStart-"
TASK_DESCRIPTION = "Xuan 预约启动唤醒（到点仅拉起 Xuan；启动链由 Xuan 自己执行）"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_NOW_FMT = "%Y-%m-%d %H:%M"
_START_FMT = "%Y-%m-%dT%H:%M:%S"


class TaskSchedulerError(RuntimeError):
    """Windows 任务计划操作失败（带可读原因）。"""


def task_name_for(entry_id: Any) -> str:
    """由预约条目 id 生成稳定的任务计划名称。"""
    raw = str(entry_id or "").strip()
    safe = "".join(ch for ch in raw if ch.isalnum() or ch in "-_")
    if not safe:
        raise TaskSchedulerError("预约条目缺少有效 id，无法生成任务计划名称")
    return f"{TASK_PREFIX}{safe[:80]}"


def _parse_entry_at(entry: dict) -> datetime:
    value = entry.get("at")
    if isinstance(value, datetime):
        return value.replace(second=0, microsecond=0)
    text = str(value or "").strip().replace("T", " ")
    try:
        return datetime.strptime(text[:16], _NOW_FMT)
    except ValueError as e:
        raise TaskSchedulerError(f"预约时间格式不正确：{value!r}") from e


def wake_launcher(base_dir: str | Path | None = None,
                  python_exe: str | None = None) -> tuple[str, list[str], str]:
    """返回 ``(command, base_args, working_dir)``：任务计划动作 / 唤醒拉起用。

    - 安装版：``<install_root>/Xuan.exe``（窗口化薄引导器）；
    - 开发/未打包环境：``pythonw.exe``（优先，避免任务计划弹控制台）+ ``launcher.py``。
    """
    if base_dir is None:
        from backend.runtime import app_paths

        base = app_paths.install_root()
    else:
        base = Path(base_dir)
    base = Path(base)

    exe = base / "Xuan.exe"
    if exe.is_file():
        return str(exe), [], str(base)

    py = Path(python_exe or sys.executable)
    if py.name.lower() == "python.exe":
        pyw = py.with_name("pythonw.exe")
        if pyw.is_file():
            py = pyw
    script = base / "launcher.py"
    return str(py), [str(script)], str(base)


def wake_command_for(entry_id: Any, base_dir: str | Path | None = None,
                     python_exe: str | None = None) -> tuple[str, str, str]:
    """返回任务计划动作的 ``(command, arguments, working_dir)``。"""
    command, base_args, cwd = wake_launcher(base_dir, python_exe=python_exe)
    args = [*base_args, "--scheduled-wake", str(entry_id)]
    return command, subprocess.list2cmdline(args), cwd


def _xml_text(value: Any) -> str:
    return _xml_escape(str(value or ""), {'"': "&quot;", "'": "&apos;"})


def build_task_xml(entry: dict, *, user_id: str, command: str,
                   arguments: str, working_dir: str) -> str:
    """构造任务计划 XML（Task Scheduler 1.2 schema）。

    关键设置：
    - 主体当前用户、交互式令牌、最低权限；
    - ``StartWhenAvailable=true``（错过时间下次会话补触发，交给 Xuan 的迟到补跑）；
    - ``WakeToRun=true``（尝试睡眠唤醒；实际能否唤醒由电源/硬件决定）；
    - 执行时限 1 分钟（``--scheduled-wake`` 是短进程）。
    """
    at = _parse_entry_at(entry)
    mode = str(entry.get("mode") or "once")
    start = at.strftime(_START_FMT)
    if mode == "daily":
        trigger = (
            "<CalendarTrigger>"
            f"<StartBoundary>{start}</StartBoundary>"
            "<Enabled>true</Enabled>"
            "<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>"
            "</CalendarTrigger>"
        )
    else:
        trigger = (
            "<TimeTrigger>"
            f"<StartBoundary>{start}</StartBoundary>"
            "<Enabled>true</Enabled>"
            "</TimeTrigger>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" '
        'xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        f"    <Description>{_xml_text(TASK_DESCRIPTION)}</Description>\n"
        f"    <Author>{_xml_text(user_id)}</Author>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        f"    {trigger}\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        f"      <UserId>{_xml_text(user_id)}</UserId>\n"
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <IdleSettings>\n"
        "      <StopOnIdleEnd>false</StopOnIdleEnd>\n"
        "      <RestartOnIdle>false</RestartOnIdle>\n"
        "    </IdleSettings>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>false</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <WakeToRun>true</WakeToRun>\n"
        "    <ExecutionTimeLimit>PT1M</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{_xml_text(command)}</Command>\n"
        f"      <Arguments>{_xml_text(arguments)}</Arguments>\n"
        f"      <WorkingDirectory>{_xml_text(working_dir)}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def _default_run(args: list[str], timeout: float = 20.0):
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding=locale.getpreferredencoding(False) or "mbcs",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )


def _default_whoami() -> str:
    try:
        res = subprocess.run(
            ["whoami"], capture_output=True, text=True,
            encoding=locale.getpreferredencoding(False) or "mbcs",
            errors="replace", timeout=8.0, creationflags=CREATE_NO_WINDOW)
        value = (res.stdout or "").strip()
        if res.returncode == 0 and value:
            return value
    except Exception as e:  # pragma: no cover - 兜底环境变量
        logger.debug("whoami 失败（改用环境变量）: %s", e)
    domain = str(os.environ.get("USERDOMAIN") or "").strip()
    user = str(os.environ.get("USERNAME") or "").strip()
    if not user:
        raise TaskSchedulerError("无法确定当前 Windows 用户名")
    return f"{domain}\\{user}" if domain else user


def _default_powershell() -> str:
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("powershell.exe") or shutil.which("powershell")
    if found:
        return found
    raise TaskSchedulerError("找不到 PowerShell（无法查询 Windows 任务计划状态）")


_LIST_TASKS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$items = @()
Get-ScheduledTask -TaskName 'Xuan-ScheduleStart-*' -ErrorAction SilentlyContinue | ForEach-Object {
  $t = $_
  $info = $null
  try { $info = $t | Get-ScheduledTaskInfo -ErrorAction SilentlyContinue } catch { $info = $null }
  $last = ''
  if ($info -and $info.LastRunTime -and $info.LastRunTime.Year -gt 1999) {
    $last = $info.LastRunTime.ToString('yyyy-MM-dd HH:mm:ss')
  }
  $next = ''
  if ($info -and $info.NextRunTime -and $info.NextRunTime.Year -gt 1999) {
    $next = $info.NextRunTime.ToString('yyyy-MM-dd HH:mm:ss')
  }
  $items += [pscustomobject]@{
    name = [string]$t.TaskName
    state = [string]$t.State
    last_run = $last
    last_task_result = if ($info) { [int64]$info.LastTaskResult } else { $null }
    next_run = $next
    missed_runs = if ($info) { [int]$info.NumberOfMissedRuns } else { 0 }
  }
}
ConvertTo-Json -InputObject @($items) -Compress
"""


class WindowsTaskSchedulerBackend:
    """真实 Windows 任务计划后端：schtasks 登记/删除 + PowerShell 查询状态。

    ``run_fn`` / ``whoami_fn`` / ``powershell_fn`` 可注入用于单测，绝不要求单测创建真实任务。
    """

    def __init__(self, *, base_dir: str | Path | None = None,
                 python_exe: str | None = None,
                 run_fn: Callable[..., Any] | None = None,
                 whoami_fn: Callable[[], str] | None = None,
                 powershell_fn: Callable[[], str] | None = None,
                 schtasks_exe: str = "schtasks",
                 timeout: float = 20.0):
        self._base_dir = base_dir
        self._python_exe = python_exe
        self._run_fn = run_fn or _default_run
        self._whoami_fn = whoami_fn or _default_whoami
        self._powershell_fn = powershell_fn or _default_powershell
        self._schtasks = schtasks_exe
        self._timeout = float(timeout)
        self._lock = threading.Lock()
        self.logger = logging.getLogger("TaskScheduler")

    # ------------------------------------------------------------ 底层
    def _run(self, args: list[str], timeout: float | None = None):
        try:
            return self._run_fn(args, timeout=timeout or self._timeout)
        except subprocess.TimeoutExpired as e:
            raise TaskSchedulerError(f"任务计划命令超时：{args[0]}") from e
        except FileNotFoundError as e:
            raise TaskSchedulerError(f"找不到命令：{args[0]}") from e
        except OSError as e:
            raise TaskSchedulerError(f"执行任务计划命令失败：{e}") from e

    @staticmethod
    def _detail(res) -> str:
        text = "\n".join(
            part.strip() for part in (getattr(res, "stderr", ""), getattr(res, "stdout", ""))
            if part and str(part).strip())
        if not text:
            return f"exit={getattr(res, 'returncode', '?')}"
        return " ".join(text.split())[:400]

    def _wake_spec(self, entry_id: str) -> tuple[str, str, str]:
        return wake_command_for(entry_id, base_dir=self._base_dir,
                                python_exe=self._python_exe)

    # ------------------------------------------------------------ 增删查
    def create(self, entry: dict) -> dict:
        entry_id = str(entry.get("id") or "")
        name = task_name_for(entry_id)
        command, arguments, cwd = self._wake_spec(entry_id)
        user = str(self._whoami_fn() or "").strip()
        if not user:
            raise TaskSchedulerError("无法确定当前 Windows 用户名，不能注册任务计划")
        xml = build_task_xml(entry, user_id=user, command=command,
                             arguments=arguments, working_dir=cwd)
        tmp_path = ""
        try:
            with tempfile.NamedTemporaryFile(
                    mode="w", suffix=".xml", prefix="xuan-task-",
                    delete=False, encoding="utf-16") as fh:
                fh.write(xml)
                tmp_path = fh.name
            res = self._run([self._schtasks, "/Create", "/TN", name,
                             "/XML", tmp_path, "/F"])
            if getattr(res, "returncode", 1) != 0:
                raise TaskSchedulerError(
                    f"注册 Windows 任务计划失败：{self._detail(res)}")
            self.logger.info("已注册 Windows 任务计划：%s (mode=%s, at=%s)",
                             name, entry.get("mode"), entry.get("at"))
            return {"name": name}
        except OSError as e:
            raise TaskSchedulerError(f"写任务计划 XML 失败：{e}") from e
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def delete(self, name: str) -> bool:
        """删除任务；不存在返回 False；删除失败抛错。"""
        name = str(name or "").strip()
        if not name:
            return False
        with self._lock:
            try:
                existing = self.list_tasks()
            except TaskSchedulerError:
                # 查询失败不能当作“不存在”静默成功，继续尝试 delete 并报告真实错误
                existing = None
            if existing is not None and name not in existing:
                return False
            res = self._run([self._schtasks, "/Delete", "/TN", name, "/F"])
            if getattr(res, "returncode", 1) != 0:
                # 并发窗口里可能已不存在：再查一次确认，避免误报失败
                try:
                    now = self.list_tasks()
                except TaskSchedulerError:
                    now = None
                if now is not None and name not in now:
                    return False
                raise TaskSchedulerError(
                    f"删除 Windows 任务计划失败：{self._detail(res)}")
            self.logger.info("已删除 Windows 任务计划：%s", name)
            return True

    def list_tasks(self) -> dict[str, dict]:
        """查询本应用前缀的全部任务计划（名称 → 状态）。"""
        ps = self._powershell_fn()
        encoded = base64.b64encode(
            _LIST_TASKS_SCRIPT.encode("utf-16-le")).decode("ascii")
        res = self._run(
            [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-EncodedCommand", encoded])
        rc = getattr(res, "returncode", 1)
        if rc != 0:
            raise TaskSchedulerError(
                f"查询 Windows 任务计划失败：{self._detail(res)}")
        out = str(getattr(res, "stdout", "") or "").strip()
        if not out:
            return {}
        try:
            data = json.loads(out)
        except Exception as e:
            raise TaskSchedulerError(
                f"解析 Windows 任务计划状态失败：{e}") from e
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise TaskSchedulerError("Windows 任务计划状态格式异常")
        tasks: dict[str, dict] = {}
        for item in data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name or not name.startswith(TASK_PREFIX):
                continue
            tasks[name] = {
                "name": name,
                "state": str(item.get("state") or ""),
                "last_run": str(item.get("last_run") or ""),
                "last_task_result": item.get("last_task_result"),
                "next_run": str(item.get("next_run") or ""),
                "missed_runs": int(item.get("missed_runs") or 0),
            }
        return tasks


class FakeTaskSchedulerBackend:
    """测试/隔离用内存后端：不调用 schtasks / PowerShell。"""

    def __init__(self):
        self.tasks: dict[str, dict] = {}
        self.created: list[str] = []
        self.deleted: list[str] = []
        self.fail_create: str = ""
        self.fail_delete: str = ""
        self.fail_list: str = ""
        self._lock = threading.Lock()

    def create(self, entry: dict) -> dict:
        if self.fail_create:
            raise TaskSchedulerError(f"注册 Windows 任务计划失败：{self.fail_create}")
        name = task_name_for(entry.get("id"))
        at = _parse_entry_at(entry)
        with self._lock:
            if name in self.tasks:
                raise TaskSchedulerError(f"模拟任务计划已存在：{name}")
            self.tasks[name] = {
                "name": name,
                "state": "Ready",
                "last_run": "",
                "last_task_result": None,
                "next_run": at.strftime("%Y-%m-%d %H:%M:%S"),
                "missed_runs": 0,
            }
            self.created.append(name)
        return {"name": name}

    def delete(self, name: str) -> bool:
        if self.fail_delete:
            raise TaskSchedulerError(f"删除 Windows 任务计划失败：{self.fail_delete}")
        with self._lock:
            if name not in self.tasks:
                return False
            self.tasks.pop(name, None)
            self.deleted.append(name)
            return True

    def list_tasks(self) -> dict[str, dict]:
        if self.fail_list:
            raise TaskSchedulerError(f"查询 Windows 任务计划失败：{self.fail_list}")
        with self._lock:
            return copy.deepcopy(self.tasks)


class TaskSchedulerService:
    """任务计划门面：注册、删除、状态描述、启动对账。"""

    def __init__(self, backend, *, cache_seconds: float = 3.0,
                 clock: Callable[[], float] = time.monotonic):
        self._backend = backend
        self._cache_seconds = max(0.0, float(cache_seconds))
        self._clock = clock
        self._lock = threading.RLock()
        self._cache: dict[str, dict] | None = None
        self._cache_at = 0.0
        self.logger = logging.getLogger("TaskScheduler")

    @property
    def backend(self):
        return self._backend

    def _invalidate(self) -> None:
        with self._lock:
            self._cache = None
            self._cache_at = 0.0

    def _all_tasks(self, *, force: bool = False) -> dict[str, dict]:
        with self._lock:
            now = self._clock()
            if (not force and self._cache is not None
                    and now - self._cache_at <= self._cache_seconds):
                return copy.deepcopy(self._cache)
            try:
                tasks = self._backend.list_tasks()
            except TaskSchedulerError:
                self._cache = None
                self._cache_at = 0.0
                raise
            except Exception as e:
                self._cache = None
                self._cache_at = 0.0
                raise TaskSchedulerError(f"查询 Windows 任务计划失败：{e}") from e
            if not isinstance(tasks, dict):
                raise TaskSchedulerError("查询 Windows 任务计划失败：返回格式异常")
            self._cache = copy.deepcopy(tasks)
            self._cache_at = now
            return copy.deepcopy(tasks)

    # ------------------------------------------------------------ 操作
    def register(self, entry: dict) -> dict:
        try:
            result = self._backend.create(entry)
        except TaskSchedulerError:
            raise
        except Exception as e:
            raise TaskSchedulerError(f"注册 Windows 任务计划失败：{e}") from e
        self._invalidate()
        return result if isinstance(result, dict) else {"name": task_name_for(entry.get("id"))}

    def unregister(self, entry: dict) -> bool:
        name = task_name_for(entry.get("id"))
        try:
            deleted = self._backend.delete(name)
        except TaskSchedulerError:
            raise
        except Exception as e:
            raise TaskSchedulerError(f"删除 Windows 任务计划失败：{e}") from e
        self._invalidate()
        return bool(deleted)

    def describe(self, entries: Iterable[dict]) -> dict[str, dict]:
        """返回 {entry_id: task 状态}；查询失败时 registered=None + error。"""
        entries = list(entries or [])
        if not entries:
            return {}
        names: list[tuple[str, str]] = []
        for entry in entries:
            eid = str(entry.get("id") or "")
            if not eid:
                continue
            try:
                names.append((eid, task_name_for(eid)))
            except TaskSchedulerError as e:
                names.append((eid, ""))
                self.logger.warning("任务名生成失败：%s", e)
        try:
            tasks = self._all_tasks()
            err = ""
        except TaskSchedulerError as e:
            tasks = {}
            err = str(e)
        result: dict[str, dict] = {}
        for eid, name in names:
            if not name:
                result[eid] = {"name": "", "registered": None, "error": "任务名无效"}
                continue
            if err:
                result[eid] = {"name": name, "registered": None, "error": err}
                continue
            info = tasks.get(name)
            if info is None:
                result[eid] = {
                    "name": name, "registered": False, "state": "Missing",
                    "last_run": "", "last_task_result": None,
                    "next_run": "", "missed_runs": 0,
                    "error": "任务计划中不存在该任务",
                }
                continue
            result[eid] = {
                "name": name,
                "registered": True,
                "state": str(info.get("state") or ""),
                "last_run": str(info.get("last_run") or ""),
                "last_task_result": info.get("last_task_result"),
                "next_run": str(info.get("next_run") or ""),
                "missed_runs": int(info.get("missed_runs") or 0),
                "error": "",
            }
        return result

    def reconcile(self, entries: Iterable[dict]) -> dict:
        """启动对账：删除无主任务、补齐缺失任务；单条失败记录日志不抛出。"""
        entries = list(entries or [])
        expected: dict[str, dict] = {}
        for entry in entries:
            try:
                expected[task_name_for(entry.get("id"))] = entry
            except TaskSchedulerError as e:
                self.logger.warning("对账跳过无效预约条目：%s", e)
        report = {"created": [], "deleted": [], "errors": []}
        try:
            tasks = self._all_tasks(force=True)
        except TaskSchedulerError as e:
            self.logger.warning("预约启动任务计划对账查询失败：%s", e)
            report["errors"].append(str(e))
            return report
        for name in sorted(tasks):
            if not name.startswith(TASK_PREFIX) or name in expected:
                continue
            try:
                if self._backend.delete(name):
                    report["deleted"].append(name)
                    self.logger.info("已清理无主任务计划：%s", name)
            except Exception as e:
                msg = f"清理无主任务计划 {name} 失败：{e}"
                self.logger.warning(msg)
                report["errors"].append(msg)
        for name, entry in expected.items():
            if name in tasks:
                continue
            try:
                self._backend.create(entry)
                report["created"].append(name)
                self.logger.info("已补齐缺失任务计划：%s", name)
            except Exception as e:
                msg = f"补齐任务计划 {name} 失败：{e}"
                self.logger.warning(msg)
                report["errors"].append(msg)
        self._invalidate()
        return report


# ---------------------------------------------------------------- 单例
_service: TaskSchedulerService | None = None
_service_lock = threading.Lock()


def _backend_from_env():
    mode = str(os.environ.get("XUAN_SCHEDULE_TASK_BACKEND") or "").strip().lower()
    isolated = str(os.environ.get("XUAN_TEST_ISOLATION") or "").strip().lower() in (
        "1", "true", "yes", "on")
    if mode == "fake" or (not mode and isolated):
        return FakeTaskSchedulerBackend()
    return WindowsTaskSchedulerBackend()


def get_task_scheduler_service() -> TaskSchedulerService:
    """进程级单例：生产用 Windows 后端；测试隔离环境用内存 fake。"""
    global _service
    with _service_lock:
        if _service is None:
            _service = TaskSchedulerService(_backend_from_env())
        return _service


def reset_task_scheduler_service() -> None:
    """测试用：丢弃单例，下次按当前环境重建。"""
    global _service
    with _service_lock:
        _service = None


__all__ = [
    "TASK_PREFIX", "TASK_DESCRIPTION", "CREATE_NO_WINDOW",
    "TaskSchedulerError", "task_name_for", "wake_launcher", "wake_command_for",
    "build_task_xml", "WindowsTaskSchedulerBackend", "FakeTaskSchedulerBackend",
    "TaskSchedulerService", "get_task_scheduler_service",
    "reset_task_scheduler_service",
]
