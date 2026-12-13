# -*- coding: utf-8 -*-
"""V18 更新弹窗：只读签名 manifest，不再按分支热更新。"""
from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QProgressBar, QVBoxLayout, QWidget,
)

from ui.api.client import HttpClient
from ui.resources.theme import px
from ui.widgets.common import text_button
from ui.widgets.controls import DenseDialog


class UpdateDialogV18(DenseDialog):
    def __init__(self, http: HttpClient | None, current_version: str = "",
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("检查更新")
        self.resize(px(640), px(360))
        self._http = http
        self._latest: dict = {}
        self._plan: dict = {}
        self._phase = ""
        self._installing = False

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(14), px(16), px(14))
        root.setSpacing(px(12))

        head = QHBoxLayout()
        self.version_label = QLabel(f"当前版本 {current_version or '—'}")
        self.version_label.setProperty("role", "title")
        head.addWidget(self.version_label)
        head.addStretch(1)
        self.check_btn = text_button("检查更新", "RefreshOutlined")
        self.check_btn.clicked.connect(self.check_update)
        head.addWidget(self.check_btn)
        root.addLayout(head)

        self.status = QLabel("尚未检查")
        self.status.setWordWrap(True)
        self.status.setProperty("role", "secondary")
        root.addWidget(self.status)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(False)
        root.addWidget(self.progress)

        row = QHBoxLayout()
        row.addStretch(1)
        self.install_btn = text_button("下载并安装", variant="primary")
        self.install_btn.setEnabled(False)
        self.install_btn.clicked.connect(self._on_install)
        row.addWidget(self.install_btn)
        close = text_button("关闭")
        close.clicked.connect(self.accept)
        row.addWidget(close)
        root.addLayout(row)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._poll_status)

        if http is not None:
            http.json_ready.connect(self._on_json)
            http.failed.connect(self._on_failed)
            QTimer.singleShot(0, self.check_update)
        else:
            self.status.setText("未连接后端：只能查看界面")

    def check_update(self) -> None:
        if self._http is None:
            return
        self.check_btn.setEnabled(False)
        self.status.setText("正在读取签名 manifest…")
        self._http.get("/api/update/check?channel=stable", timeout=30.0)

    def _poll_status(self) -> None:
        if self._http is not None:
            self._http.get("/api/update/status")

    def _on_install(self) -> None:
        if self._http is None:
            return
        if self._phase in ("staged", "staged-installer", ""):
            if self._phase == "":
                self.status.setText("正在下载并暂存更新…")
                self.progress.setVisible(True)
                self.progress.setValue(10)
                self.install_btn.setEnabled(False)
                self._http.post("/api/update/stage", {"channel": "stable"}, timeout=30.0)
                self._timer.start()
                return
        if self._phase in ("staged", "staged-installer"):
            self._installing = True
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
                self.status.setText(str(data.get("message") or "启动下载失败"))
                self.check_btn.setEnabled(True)
        elif route.endswith("/update/status"):
            self._on_status(data)
        elif route.endswith("/update/apply"):
            if data.get("ok"):
                self.status.setText("更新已提交，程序即将重启并应用；请不要强制结束进程。")
            else:
                self.status.setText(str(data.get("message") or "应用失败"))
                self.install_btn.setEnabled(True)

    def _on_failed(self, path: str, message: str) -> None:
        if "/update/" in path:
            self.status.setText(f"更新失败：{message}")
            self.check_btn.setEnabled(True)

    def _on_check(self, data: dict) -> None:
        self.check_btn.setEnabled(True)
        if not data.get("ok"):
            self.status.setText(str(data.get("message") or "检查更新失败"))
            return
        self._latest = data.get("latest") or {}
        self._plan = data.get("plan") or {}
        version = str(self._latest.get("version") or "")
        if self._plan.get("noop"):
            self.status.setText(f"已是最新版本（{version or '当前版本'}）")
            self.install_btn.setEnabled(False)
            return
        mode = str(self._plan.get("mode") or "app")
        if mode == "installer":
            self.status.setText(
                f"发现 V18 {version} 完整安装包。热更新不适用于跨运行时/启动器更新，"
                "请下载安装包。")
        else:
            kinds = " / ".join(a.get("kind", "") for a in self._plan.get("artifacts") or [])
            self.status.setText(f"发现 V18 {version} 更新（{kinds}）。")
        self.install_btn.setText("下载并安装" if mode != "installer" else "下载安装包")
        self.install_btn.setEnabled(True)

    def _on_status(self, data: dict) -> None:
        phase = str(data.get("phase") or "")
        self._phase = phase
        if phase:
            self.status.setText(str(data.get("message") or phase))
        if phase in ("staged", "staged-installer"):
            self.progress.setVisible(True)
            self.progress.setValue(100)
            self._timer.stop()
            self.install_btn.setEnabled(True)
            self.install_btn.setText("立即重启并安装")
        elif phase == "apply-requested":
            self._timer.stop()
            self.install_btn.setEnabled(False)
            self.status.setText("正在等待程序重启并应用更新…")
        elif phase in ("error", "failed"):
            self._timer.stop()
            self.progress.setVisible(False)
            self.install_btn.setEnabled(True)
            self.check_btn.setEnabled(True)


__all__ = ["UpdateDialogV18"]
