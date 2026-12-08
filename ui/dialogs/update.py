# -*- coding: utf-8 -*-
"""更新弹窗（顶栏"检查更新"）。

对接的是既有更新链路，不新增后端接口：

| 动作 | 接口 |
|---|---|
| 检查更新 | ``GET /api/utils/check-update?branch=`` → ``{has_update, update_type, current_sha, latest_sha, commits[], full{...}, message}`` |
| 拉取（热更新） | ``POST /api/utils/apply-update`` ``{"sha","branch"}`` |
| 大更新（整包） | ``POST /api/utils/apply-release-update`` |
| 进度 | ``GET /api/utils/update-status`` → ``{running, phase, percent, message, error}`` |
| 回滚候选 | ``GET /api/utils/update-packages`` → ``{packages: [...]}`` |
| 回滚 | ``POST /api/utils/rollback`` ``{"sha"}`` |

注意：**大更新（``update_type == "full"``）不能靠热更新**——它需要下载安装包；
弹窗里会明确提示并把按钮换成"下载并安装"，避免用户点"拉取"却什么也没发生。
"""

from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QComboBox, QHBoxLayout, QLabel, QProgressBar, QTableView, QVBoxLayout, QWidget, QHeaderView,
)

from ui.api.client import HttpClient
from ui.resources.theme import COLORS, px
from ui.widgets.common import text_button
from ui.widgets.controls import DenseDialog
from ui.widgets.table import SimpleTableModel

BRANCHES = ["v18", "dev", "master"]


def branches_for(version: str) -> list[str]:
    """按客户端版本推当前版本线（后端规则：只允许同线分支 + dev）。

    版本形如 ``0.18.1`` / ``v0.18.0`` → 版本线 ``v18``（取次版本号）。
    取不到就退回 ``v17``（老客户端），避免给一个后端必然拒绝的默认值。
    """
    parts = (version or "").strip().lstrip("vV").split(".")
    line = f"v{parts[1]}" if len(parts) > 1 and parts[1].isdigit() else "v17"
    branches = [line, "dev", "master"]
    return branches


class UpdateDialog(DenseDialog):
    def __init__(self, http: HttpClient, current_version: str = "",
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("检查更新")
        self.resize(px(760), px(560))
        self._http = http
        self._commits: list[dict] = []
        self._packages: list[dict] = []
        self._running = False

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(14), px(16), px(14))
        root.setSpacing(px(10))

        # ---- 顶部：版本 + 分支 + 检查 ----
        head = QHBoxLayout()
        self.version_label = QLabel(f"当前版本 {current_version or '—'}")
        self.version_label.setProperty("role", "title")
        head.addWidget(self.version_label)
        self.sha_label = QLabel("")
        self.sha_label.setProperty("role", "tertiary")
        head.addWidget(self.sha_label)
        head.addStretch(1)
        head.addWidget(QLabel("分支"))
        self.branch = QComboBox()
        self.branch.setEditable(False)
        self._branches = branches_for(current_version)
        self.branch.addItems(self._branches)
        head.addWidget(self.branch)
        self.check_btn = text_button("检查更新", "RefreshOutlined")
        self.check_btn.clicked.connect(self.check_update)
        head.addWidget(self.check_btn)
        root.addLayout(head)

        # ---- 状态 ----
        self.status = QLabel("尚未检查")
        self.status.setProperty("role", "secondary")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        # ---- 提交表 ----
        self.model = SimpleTableModel(["提交", "说明", "日期", "作者"])
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        root.addWidget(self.table, 1)

        row = QHBoxLayout()
        self.pull_btn = text_button("拉取选中的提交")
        self.pull_btn.setMinimumWidth(px(140))
        self.pull_btn.setEnabled(False)
        self.pull_btn.clicked.connect(self._on_pull_selected)
        row.addWidget(self.pull_btn)
        # 不带图标：这一行控件多，带图标会把文字挤成"拉取最"
        self.latest_btn = text_button("拉取最新", variant="primary")
        self.latest_btn.setMinimumWidth(px(110))
        self.latest_btn.setEnabled(False)
        self.latest_btn.clicked.connect(self._on_pull_latest)
        row.addWidget(self.latest_btn)
        self.release_btn = text_button("下载并安装（大更新）")
        self.release_btn.setVisible(False)
        self.release_btn.clicked.connect(self._on_apply_release)
        row.addWidget(self.release_btn)
        row.addStretch(1)
        row.addWidget(QLabel("回滚到"))
        self.packages = QComboBox()
        self.packages.setEditable(False)
        self.packages.setMinimumWidth(px(220))
        row.addWidget(self.packages)
        self.rollback_btn = text_button("回滚")
        self.rollback_btn.setEnabled(False)
        self.rollback_btn.clicked.connect(self._on_rollback)
        row.addWidget(self.rollback_btn)
        root.addLayout(row)

        # ---- 进度 ----
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(False)
        root.addWidget(self.progress)
        self.progress_text = QLabel("")
        self.progress_text.setProperty("role", "tertiary")
        root.addWidget(self.progress_text)

        # ---- 底部 ----
        footer = QHBoxLayout()
        footer.addStretch(1)
        close = text_button("关闭")
        close.clicked.connect(self.accept)
        footer.addWidget(close)
        root.addLayout(footer)

        self.table.selectionModel().selectionChanged.connect(self._on_selection)
        # http=None 只用于截图/评审（不连后端），此时不订阅任何信号
        if self._http is not None:
            self._http.json_ready.connect(self._on_json)
            self._http.failed.connect(self._on_failed)
        self._timer = QTimer(self)
        self._timer.setInterval(800)
        self._timer.timeout.connect(self._poll_status)

        if self._http is not None:
            self._load_packages()
            QTimer.singleShot(0, self.check_update)
        else:
            self.status.setText("未连接后端：只能查看界面（检查更新需要后端）")

    # ---------------------------------------------------------------- 请求
    def check_update(self) -> None:
        branch = self.branch.currentText().strip() or "v17"
        self.status.setText("正在检查更新…")
        self.check_btn.setEnabled(False)
        self._http.get(f"/api/utils/check-update?branch={branch}", timeout=30.0)

    def _load_packages(self) -> None:
        self._http.get("/api/utils/update-packages")

    def _poll_status(self) -> None:
        self._http.get("/api/utils/update-status")

    def _on_pull_selected(self) -> None:
        index = self.table.currentIndex()
        if not index.isValid() or not (0 <= index.row() < len(self._commits)):
            return
        self._apply(self._commits[index.row()].get("sha", ""))

    def _on_pull_latest(self) -> None:
        self._apply("")

    def _apply(self, sha: str) -> None:
        branch = self.branch.currentText().strip() or "v17"
        self._start_progress("正在拉取更新…")
        self._http.post("/api/utils/apply-update", {"sha": sha, "branch": branch},
                        timeout=30.0)

    def _on_apply_release(self) -> None:
        self._start_progress("正在下载安装包…")
        self._http.post("/api/utils/apply-release-update", {}, timeout=30.0)

    def _on_rollback(self) -> None:
        sha = self.packages.currentData() or ""
        if not sha:
            return
        self._start_progress(f"正在回滚到 {sha[:7]}…")
        self._http.post("/api/utils/rollback", {"sha": sha}, timeout=30.0)

    def _start_progress(self, text: str) -> None:
        self._running = True
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.progress_text.setText(text)
        self._timer.start()

    # ---------------------------------------------------------------- 响应
    def _on_json(self, path: str, data) -> None:
        route = path.split("?")[0]
        if route.endswith("/check-update"):
            self._on_update_info(data if isinstance(data, dict) else {})
        elif route.endswith("/apply-update"):
            message = (data or {}).get("message") or "已开始拉取"
            self._start_progress(str(message))
        elif route.endswith("/apply-release-update"):
            message = (data or {}).get("message") or "已开始下载安装包"
            self._start_progress(str(message))
        elif route.endswith("/update-status"):
            self._on_status(data if isinstance(data, dict) else {})
        elif route.endswith("/update-packages"):
            self._on_packages(data if isinstance(data, dict) else {})
        elif route.endswith("/rollback"):
            message = (data or {}).get("message") or "已开始回滚"
            self._start_progress(str(message))

    def _on_failed(self, path: str, message: str) -> None:
        route = path.split("?")[0]
        if any(route.endswith(x) for x in ("check-update", "apply-update", "update-status",
                                           "update-packages", "rollback",
                                           "apply-release-update")):
            self.status.setText(f"{route.rsplit('/', 1)[-1]} 失败：{message}")
            self.check_btn.setEnabled(True)

    def _on_update_info(self, info: dict) -> None:
        self.check_btn.setEnabled(True)
        if not info.get("ok") and info.get("message"):
            self.status.setText(str(info.get("message")))
            return
        branch = str(info.get("branch") or self.branch.currentText())
        local = str(info.get("current_sha") or "")
        latest = str(info.get("latest_sha") or "")
        self.sha_label.setText(f"本地 {local[:7] or '—'} · 最新 {latest[:7] or '—'}")
        update_type = str(info.get("update_type") or "none")
        message = str(info.get("message") or "")
        self.status.setText(f"[{branch}] {message}")
        self.latest_btn.setEnabled(bool(info.get("has_update")))
        self.release_btn.setVisible(update_type == "full")
        self.latest_btn.setVisible(update_type != "full")
        self.pull_btn.setEnabled(False)
        if update_type == "full":
            self.progress_text.setText(
                "这是大更新（含依赖库/安装包），不能热更新：请点「下载并安装（大更新）」")

        commits = info.get("commits") or []
        self._commits = [c for c in commits if isinstance(c, dict)]
        rows = [[str(c.get("short_sha") or str(c.get("sha") or "")[:7]),
                 str(c.get("message") or ""),
                 str(c.get("date") or "")[:16].replace("T", " "),
                 str(c.get("author") or "")] for c in self._commits]
        self.model.set_rows(rows)
        if not rows:
            self.status.setText(self.status.text() + "（没有更早的提交）")

    def _on_status(self, status: dict) -> None:
        running = bool(status.get("running"))
        percent = int(status.get("percent") or 0)
        phase = str(status.get("phase") or "")
        message = str(status.get("message") or "")
        error = str(status.get("error") or "")
        if running:
            self.progress.setVisible(True)
            self.progress.setValue(max(0, min(100, percent)))
            self.progress_text.setText(" · ".join(x for x in (phase, message) if x))
            return
        # 非运行态：无论是不是本窗口发起的更新，都把最终状态显示出来
        # （用户可能中途才打开弹窗，此时 _running 还是 False）
        self._running = False
        self._timer.stop()
        if message or error:
            self.progress.setVisible(True)
            self.progress.setValue(100 if not error else self.progress.value())
            self.progress_text.setText(error or message)
        if error:
            self.status.setText(f"更新失败：{error}")

    def _on_packages(self, data: dict) -> None:
        packages = data.get("packages") or []
        self._packages = [p for p in packages if isinstance(p, dict)]
        self.packages.clear()
        for item in self._packages:
            sha = str(item.get("sha") or "")
            label = str(item.get("label") or item.get("message") or sha[:7] or "未知")
            self.packages.addItem(f"{label}（{sha[:7]}）", sha)
        self.rollback_btn.setEnabled(bool(self._packages))
        if not self._packages:
            self.packages.addItem("没有可回滚的更新包", "")

    def _on_selection(self, *_args) -> None:
        index = self.table.currentIndex()
        self.pull_btn.setEnabled(index.isValid() and 0 <= index.row() < len(self._commits))


__all__ = ["UpdateDialog", "BRANCHES", "branches_for", "COLORS"]
