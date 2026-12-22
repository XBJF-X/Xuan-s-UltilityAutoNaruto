# -*- coding: utf-8 -*-
"""V18 更新弹窗：只读签名 manifest，不再按分支热更新。

布局（2026-12-15 优化）：小窗口、垂直依次排列：

    当前版本：0.18.4
    [检查更新]
    最新版本：0.18.5 / 已是最新版本 / 错误提示
    [更新] [取消]

「更新」按钮只在检查到新版本后出现；下载失败时变成「重试更新」。
查询版本或下载失败且属于网络/GitHub 不可达时，给出检查网络与科学上网加速提示。
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QProgressBar, QVBoxLayout, QWidget,
)

from ui.api.client import HttpClient
from ui.resources.theme import px
from ui.widgets.common import text_button
from ui.widgets.controls import DenseDialog

NETWORK_GUIDANCE = (
    "请检查网络，确保当前网络能够连接 GitHub；"
    "如连接不稳定，建议使用科学上网/代理加速后重试。"
)

_NETWORK_ERROR_MARKERS = (
    "manifest 源不可用",
    "httpsconnectionpool",
    "read timed out",
    "connecttimeout",
    "max retries exceeded",
    "nameresolutionerror",
    "name or service not known",
    "temporary failure in name resolution",
    "proxyerror",
    "sslerror",
    "network is unreachable",
    "connection refused",
    "connection reset",
    "connection aborted",
    "timed out",
    "timeout",
    "超时",
    "winerror 10054",
    "winerror 10060",
    "winerror 10061",
    "远程主机强迫关闭",
    "连接超时",
    "无法连接",
)


def is_network_error(message: str) -> bool:
    """判断错误是否属于网络/GitHub 不可达类（用于给用户可操作提示）。"""
    text = str(message or "").lower()
    return any(marker in text for marker in _NETWORK_ERROR_MARKERS)


def friendly_update_error(action: str, message: str) -> str:
    """把底层异常转成用户能看懂的错误；网络类附上 GitHub 访问提示。"""
    raw = str(message or "").strip() or "未知错误"
    if is_network_error(raw):
        return f"{action}失败：无法连接 GitHub。\n{NETWORK_GUIDANCE}"
    return f"{action}失败：{raw}"


class UpdateDialogV18(DenseDialog):
    def __init__(self, http: HttpClient | None, current_version: str = "",
                 parent: QWidget | None = None,
                 initial_check: dict | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("检查更新")
        self.resize(px(380), px(230))
        self.setMinimumWidth(px(340))
        self._http = http
        self._latest: dict = {}
        self._plan: dict = {}
        self._phase = ""
        self._installing = False

        root = QVBoxLayout(self)
        root.setContentsMargins(px(24), px(20), px(24), px(18))
        root.setSpacing(px(10))

        # 1) 当前版本
        self.version_label = QLabel(f"当前版本：{current_version or '—'}")
        self.version_label.setProperty("role", "title")
        self.version_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.version_label)

        # 2) 检查更新按钮（独立一行，居中）
        self.check_btn = text_button("检查更新", "RefreshOutlined")
        self.check_btn.clicked.connect(self.check_update)
        root.addWidget(self.check_btn, 0, Qt.AlignmentFlag.AlignHCenter)

        # 3) 检查结果：最新版本 / 已是最新版本 / 错误提示
        self.status = QLabel("尚未检查")
        self.status.setWordWrap(True)
        self.status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status.setProperty("role", "secondary")
        root.addWidget(self.status)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setFormat("%p%")
        self.progress.setValue(0)
        self.progress.setAccessibleName("更新下载进度")
        self.progress.setVisible(False)
        root.addWidget(self.progress)
        root.addStretch(1)

        # 4) 更新按钮（仅在有更新时显示）+ 取消按钮
        row = QHBoxLayout()
        row.addStretch(1)
        self.install_btn = text_button("更新", variant="primary")
        self.install_btn.setEnabled(False)
        self.install_btn.setVisible(False)
        self.install_btn.clicked.connect(self._on_install)
        row.addWidget(self.install_btn)
        self.cancel_btn = text_button("取消")
        self.cancel_btn.clicked.connect(self.reject)
        row.addWidget(self.cancel_btn)
        row.addStretch(1)
        root.addLayout(row)

        self._timer = QTimer(self)
        # 后端以 200ms 节流写进度；本地状态轮询 250ms 足够顺滑且开销很小
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._poll_status)

        if http is not None:
            http.json_ready.connect(self._on_json)
            http.failed.connect(self._on_failed)
            if isinstance(initial_check, dict) and initial_check:
                # 自动更新设置触发时已经拿到 check 回执：直接展示，不必再点一次；
                # 手动打开/点击「检查更新」仍走按钮触发。
                QTimer.singleShot(0, lambda: self._on_check(initial_check))
        else:
            self.status.setText("未连接后端：只能查看界面")
            self.check_btn.setEnabled(False)

    def reject(self) -> None:
        """关闭弹窗：停止状态轮询，避免关闭后继续请求后端。"""
        self._timer.stop()
        super().reject()

    def _hide_install(self) -> None:
        self.install_btn.setVisible(False)
        self.install_btn.setEnabled(False)
        self.install_btn.setToolTip("")

    def _reset_progress(self, *, visible: bool = False) -> None:
        self.progress.setRange(0, 100)
        self.progress.setFormat("%p%")
        self.progress.setTextVisible(True)
        self.progress.setValue(0)
        self.progress.setVisible(visible)

    def _set_progress_determinate(self, percent) -> None:
        self.progress.setRange(0, 100)
        self.progress.setFormat("%p%")
        self.progress.setTextVisible(True)
        try:
            value = int(float(percent))
        except (TypeError, ValueError):
            value = 0
        self.progress.setValue(max(0, min(100, value)))

    def _set_progress_busy(self) -> None:
        """总大小未知：用 Qt 的忙碌动画，不显示假的 0%/百分比。"""
        self.progress.setRange(0, 0)
        self.progress.setFormat("")
        self.progress.setTextVisible(False)

    @staticmethod
    def _int_or_none(value):
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _show_error(self, action: str, message: str, *, retry: bool) -> None:
        raw = str(message or "").strip() or "未知错误"
        self.status.setText(friendly_update_error(action, raw))
        self.status.setToolTip(raw)
        self._phase = ""
        self._installing = False
        self._timer.stop()
        self._reset_progress()
        self.check_btn.setEnabled(self._http is not None)
        if retry:
            self.install_btn.setVisible(True)
            self.install_btn.setEnabled(True)
            self.install_btn.setText("重试更新")
        else:
            self._hide_install()

    def check_update(self) -> None:
        if self._http is None:
            return
        self._phase = ""
        self._latest = {}
        self._plan = {}
        self._installing = False
        self._reset_progress()
        self._hide_install()
        self.status.setToolTip("")
        self.check_btn.setEnabled(False)
        self.status.setText("正在读取签名 manifest…")
        self._http.get("/api/update/check?channel=stable", timeout=30.0)

    def _poll_status(self) -> None:
        if self._http is not None:
            self._http.get("/api/update/status")

    def _on_install(self) -> None:
        if self._http is None:
            return
        if self._phase == "":
            self.status.setToolTip("")
            self.status.setText("正在准备下载更新…")
            self._reset_progress(visible=True)
            self.install_btn.setEnabled(False)
            self.check_btn.setEnabled(False)
            self._http.post("/api/update/stage", {"channel": "stable"}, timeout=30.0)
            self._timer.start()
            return
        if self._phase in ("staged", "staged-installer"):
            self._installing = True
            self.status.setToolTip("")
            self.status.setText("正在请求重启安装…")
            self.install_btn.setEnabled(False)
            self._http.post("/api/update/apply", {}, timeout=30.0)

    def _on_json(self, path: str, data) -> None:
        route = path.split("?")[0]
        data = data if isinstance(data, dict) else {}
        if route.endswith("/update/check"):
            self._on_check(data)
        elif route.endswith("/update/stage"):
            if not data.get("ok"):
                self._show_error(
                    "下载更新", str(data.get("message") or "启动下载失败"),
                    retry=True)
        elif route.endswith("/update/status"):
            self._on_status(data)
        elif route.endswith("/update/apply"):
            if data.get("ok"):
                self.status.setToolTip("")
                self.status.setText(
                    "更新已提交，程序即将重启并应用；请不要强制结束进程。")
            else:
                self._show_error(
                    "应用更新", str(data.get("message") or "应用失败"),
                    retry=True)

    def _on_failed(self, path: str, message: str) -> None:
        if "/update/" not in path:
            return
        if "/update/check" in path:
            action, retry = "检查更新", False
        elif "/update/apply" in path:
            action, retry = "应用更新", True
        else:
            action, retry = "下载更新", True
        self._show_error(action, message, retry=retry)

    def _on_check(self, data: dict) -> None:
        self.check_btn.setEnabled(self._http is not None)
        if not data.get("ok"):
            self._show_error(
                "检查更新", str(data.get("message") or "检查更新失败"),
                retry=False)
            return
        self._latest = data.get("latest") or {}
        self._plan = data.get("plan") or {}
        self._phase = ""
        self._installing = False
        self.status.setToolTip("")
        self._reset_progress()
        version = str(self._latest.get("version") or "")
        if self._plan.get("noop"):
            self.status.setText("已是最新版本")
            self._hide_install()
            return
        mode = str(self._plan.get("mode") or "app")
        self.status.setText(f"最新版本：{version or '—'}")
        self.install_btn.setText("更新")
        self.install_btn.setToolTip(
            "将下载完整安装包" if mode == "installer" else "将下载增量更新")
        self.install_btn.setVisible(True)
        self.install_btn.setEnabled(True)

    def _on_status(self, data: dict) -> None:
        phase = str(data.get("phase") or "")
        if phase in ("error", "failed"):
            raw = str(data.get("error") or data.get("message") or "未知错误")
            self._show_error("下载更新", raw, retry=True)
            return
        self._phase = phase
        if phase:
            self.status.setToolTip("")
            self.status.setText(str(data.get("message") or phase))
        percent = self._int_or_none(data.get("percent"))
        total = self._int_or_none(data.get("total"))
        if phase == "checking":
            self.progress.setVisible(True)
            self._set_progress_busy()
            return
        if phase in ("downloading-installer", "downloading", "extracting"):
            self.progress.setVisible(True)
            if percent is not None and total is not None and total > 0:
                self._set_progress_determinate(percent)
            else:
                self._set_progress_busy()
            return
        if phase in ("staged", "staged-installer"):
            self.progress.setVisible(True)
            self._set_progress_determinate(100)
            self._timer.stop()
            self.install_btn.setVisible(True)
            self.install_btn.setEnabled(True)
            self.install_btn.setText("立即重启并安装")
        elif phase == "apply-requested":
            self._timer.stop()
            self.install_btn.setEnabled(False)
            if not self.progress.isHidden():
                self._set_progress_determinate(100)
            self.status.setText("正在等待程序重启并应用更新…")


__all__ = [
    "UpdateDialogV18", "NETWORK_GUIDANCE", "is_network_error",
    "friendly_update_error",
]
