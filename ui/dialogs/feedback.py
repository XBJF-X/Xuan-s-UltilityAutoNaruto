# -*- coding: utf-8 -*-
"""反馈打包对话框（对应统一待办 U1 / `ui-qt-full-rewrite-plan.md` §11.32）。

以前二级页那颗「反馈」按钮只会**打开日志目录**：用户要自己挑文件、压成 zip，
还得讲清楚是哪个配置哪一天。后端其实早就有整套接口
（`/api/utils/feedback/options` → `/feedback/package` → `/feedback/package-status`，
内容：Xuan.log* + 截图 + Main/launcher/backend 日志），这一层把流程接到 Qt 上：

1. 打开即拉「日期 → 截图任务」选项（`feedback/options`）；
2. 选日期、勾要带的截图任务、选保存位置；
3. `System.log` **默认不勾**（含进程名/内存占用，勾选后弹隐私提示 —— v18 的约定）；
4. 开始打包后轮询进度条，完成后显示 zip 路径并可一键打开所在目录。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QProgressBar, QVBoxLayout, QWidget,
)

from ui.api.client import HttpClient
from ui.resources.theme import px
from ui.widgets.checkbox import CheckMark
from ui.widgets.common import compact_button, text_button
from ui.widgets.controls import DenseDialog

#: 轮询间隔（打包在后台线程里做，进度条要跟手）
POLL_MS = 700

#: System.log 的隐私提示（v0.18 约定：默认不打包、勾选必须二次确认）
SYSTEM_LOG_TIP = ("System.log 含进程名与内存占用等信息；仅排查性能问题时勾选。"
                  "打包内容只留在本机，不会自动上传。")


class FeedbackDialog(DenseDialog):
    """生成反馈包：选日期/截图 → 打包 → 进度 → 打开目录。"""

    def __init__(self, http: HttpClient, config_id: str, username: str = "",
                 parent: QWidget | None = None, *, mode: str = "feedback") -> None:
        super().__init__(parent)
        self.mode = "log" if str(mode) == "log" else "feedback"
        self._log_mode = self.mode == "log"
        self.setWindowTitle("日志打包" if self._log_mode else "生成反馈包")
        self.resize(px(560), px(430))
        self._http = http
        self.config_id = config_id
        self._username = username
        self._dates: list[dict] = []
        self._screenshots: dict[str, list[str]] = {}
        self._tasks: list[str] = []
        self._log_dir = ""
        self._date_dirs: dict[str, str] = {}
        self._running = False
        self._output = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(px(16), px(14), px(16), px(14))
        root.setSpacing(px(10))

        head = QHBoxLayout()
        self.title = QLabel(self._title_text())
        self.title.setProperty("role", "title")
        head.addWidget(self.title)
        head.addStretch(1)
        self.browse_logs_btn = compact_button("浏览日志文件", "FolderOpenOutlined")
        self.browse_logs_btn.setToolTip("打开当前选中日期的日志目录")
        self.browse_logs_btn.setEnabled(False)
        self.browse_logs_btn.clicked.connect(self._browse_logs)
        head.addWidget(self.browse_logs_btn)
        root.addLayout(head)

        self.hint = QLabel(
            "把该配置当天的日志与截图打成一个 zip，方便反馈问题时一起发。"
            if not self._log_mode else
            "把该配置当天的日志与截图打成一个 zip；右上角可直接浏览日志文件。")
        self.hint.setProperty("role", "tertiary")
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)

        # ---- 日期 ----
        row_date = QHBoxLayout()
        row_date.addWidget(QLabel("日志日期"))
        self.date_box = QComboBox()
        self.date_box.setEditable(False)
        self.date_box.setMinimumWidth(px(180))
        self.date_box.currentIndexChanged.connect(self._on_date_changed)
        row_date.addWidget(self.date_box)
        row_date.addStretch(1)
        root.addLayout(row_date)

        # ---- 截图任务（可多选）----
        label_tasks = QLabel("附带截图（可多选，默认全选）")
        label_tasks.setProperty("role", "secondary")
        root.addWidget(label_tasks)
        self.tasks = QListWidget()
        self.tasks.setMaximumHeight(px(110))
        self.tasks.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        root.addWidget(self.tasks)

        # ---- System.log（默认不勾）----
        self.system_log = CheckMark("包含 System.log（进程/内存监控）")
        self.system_log.setChecked(False)
        self.system_log.setToolTip("默认不打包：含进程名与内存占用，仅在排查性能问题时勾选")
        self.system_log.toggled.connect(self._on_system_log_toggled)
        root.addWidget(self.system_log)

        # ---- 保存位置 ----
        row_path = QHBoxLayout()
        row_path.addWidget(QLabel("保存到"))
        self.save_path = QLineEdit("")
        self.save_path.setPlaceholderText("选择保存 zip 的目录")
        self.save_path.setMinimumWidth(px(300))
        row_path.addWidget(self.save_path, 1)
        browse = text_button("浏览…")
        browse.clicked.connect(self._browse_save_path)
        row_path.addWidget(browse)
        root.addLayout(row_path)

        # ---- 进度 ----
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(False)
        root.addWidget(self.progress)
        self.status = QLabel("")
        self.status.setProperty("role", "tertiary")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        # ---- 底部 ----
        footer = QHBoxLayout()
        self.open_dir_btn = text_button("打开所在目录", "FolderOpenOutlined")
        self.open_dir_btn.setVisible(False)
        self.open_dir_btn.clicked.connect(self._open_output_dir)
        footer.addWidget(self.open_dir_btn)
        footer.addStretch(1)
        close = text_button("关闭")
        close.clicked.connect(self.reject)
        footer.addWidget(close)
        self.start_btn = text_button("开始打包", "CheckCircleOutlined", "primary")
        self.start_btn.clicked.connect(self._on_start)
        footer.addWidget(self.start_btn)
        root.addLayout(footer)

        # http=None 只用于离线截图/评审，不发请求
        if self._http is not None:
            self._http.json_ready.connect(self._on_json)
            self._http.failed.connect(self._on_failed)
            self._timer = QTimer(self)
            self._timer.setInterval(POLL_MS)
            self._timer.timeout.connect(self._poll_status)
            self._load_options()
        else:
            self.hint.setText("未连接后端：无法生成反馈包（界面预览）")

    def _title_text(self) -> str:
        prefix = "日志打包" if self._log_mode else "生成反馈包"
        return f"{prefix} · {self._username}" if self._username else prefix

    def _browse_logs(self) -> None:
        path = self._date_dirs.get(self.selected_date()) or self._log_dir
        if not path:
            self.status.setText("还没有可浏览的日志目录")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    # ---------------------------------------------------------------- 选项
    def _load_options(self) -> None:
        self.status.setText("正在读取可用日志…")
        self._http.get(f"/api/utils/feedback/options?config_id={self.config_id}",
                       timeout=15.0)

    def _apply_options(self, data: dict) -> None:
        if not data.get("ok"):
            self.hint.setText(f"无法读取日志：{data.get('message') or '未知原因'}")
            self.status.setText("")
            return
        self._username = str(data.get("username") or self._username)
        self._dates = list(data.get("dates") or [])
        self._screenshots = {
            str(k): [str(x) for x in (v or [])]
            for k, v in (data.get("screenshots") or {}).items()
        }
        self._log_dir = str(data.get("log_dir") or "")
        self._date_dirs = {
            str(k): str(v) for k, v in (data.get("date_dirs") or {}).items()
        }
        self.title.setText(self._title_text())
        self.browse_logs_btn.setEnabled(bool(self._log_dir or self._date_dirs))
        self.date_box.blockSignals(True)
        self.date_box.clear()
        for item in self._dates:
            label = str(item.get("label") or item.get("date") or "")
            self.date_box.addItem(label, str(item.get("date") or ""))
        self.date_box.blockSignals(False)
        if not self._dates:
            self.hint.setText("该配置还没有日志目录（先跑一次任务再来）")
            self.start_btn.setEnabled(False)
            self.status.setText("")
            return
        self._on_date_changed(self.date_box.currentIndex())

    def _on_date_changed(self, _index: int) -> None:
        date = self.selected_date()
        tasks = []
        for item in self._dates:
            if str(item.get("date") or "") == date:
                tasks = [str(x) for x in item.get("tasks") or []]
                break
        if not tasks:
            # 兼容旧后端/字段缺失：从 screenshots 映射兜底
            tasks = list(self._screenshots.get(date) or [])
        self._tasks = tasks
        self.tasks.clear()
        if not tasks:
            placeholder = QListWidgetItem("该日期没有截图")
            placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
            self.tasks.addItem(placeholder)
            self.status.setText("")
            return
        for name in tasks:
            item = QListWidgetItem(name)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            self.tasks.addItem(item)
        self.status.setText("")

    def selected_date(self) -> str:
        return str(self.date_box.currentData() or "")

    def selected_tasks(self) -> list[str]:
        out: list[str] = []
        for index in range(self.tasks.count()):
            item = self.tasks.item(index)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                out.append(item.text())
        # 没有截图的日期：占位项不是任务名，统一返回空列表
        return [name for name in out if name in self._tasks]

    def _on_system_log_toggled(self, on: bool) -> None:
        self.status.setText(SYSTEM_LOG_TIP if on else "")

    # ---------------------------------------------------------------- 打包
    def _browse_save_path(self) -> None:
        start = self.save_path.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "选择保存目录", start)
        if chosen:
            self.save_path.setText(chosen)

    def payload(self) -> dict:
        return {
            "config_id": self.config_id,
            "date": self.selected_date(),
            "task_names": self.selected_tasks(),
            "save_path": self.save_path.text().strip(),
            "include_system_log": bool(self.system_log.isChecked()),
        }

    def _on_start(self) -> None:
        if self._http is None or self._running:
            return                      # 连点保护：打包中不重复发起
        data = self.payload()
        if not data["date"]:
            self.status.setText("请先选择日志日期")
            return
        if not data["save_path"]:
            self.status.setText("请先选择保存目录")
            return
        self.start_btn.setEnabled(False)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.status.setText("正在启动打包…")
        self._running = True
        self._http.post("/api/utils/feedback/package", data, timeout=30.0)
        if hasattr(self, "_timer"):
            self._timer.start()

    def _poll_status(self) -> None:
        if self._http is not None and self._running:
            self._http.get("/api/utils/feedback/package-status", timeout=10.0)

    def _apply_status(self, data: dict) -> None:
        percent = int(data.get("percent") or 0)
        self.progress.setValue(max(0, min(100, percent)))
        current = str(data.get("current") or "")
        message = str(data.get("message") or "")
        error = str(data.get("error") or "")
        if error:
            self.progress.setVisible(False)
            self.status.setText(f"打包失败：{error}")
            self.start_btn.setEnabled(True)
            self._stop_polling()
            return
        if current:
            self.status.setText(f"{current}（{percent}%）")
        elif message:
            self.status.setText(message)
        output = str(data.get("output") or "")
        if output:
            self._output = output
            self.progress.setValue(100)
            self.progress.setVisible(False)
            self.status.setText(f"已生成：{output}")
            self.open_dir_btn.setVisible(True)
            self.start_btn.setEnabled(True)
            self._stop_polling()
        elif not data.get("running"):
            # 已经开始但既没 output 也没 error：等下一拍
            pass

    def _stop_polling(self) -> None:
        self._running = False
        if hasattr(self, "_timer"):
            self._timer.stop()

    def _open_output_dir(self) -> None:
        if not self._output:
            return
        folder = Path(self._output).parent
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    # ---------------------------------------------------------------- 响应
    def _on_json(self, path: str, data) -> None:
        route = path.split("?")[0]
        if route.endswith("/feedback/options"):
            self._apply_options(data if isinstance(data, dict) else {})
            return
        if route.endswith("/feedback/package"):
            result = data if isinstance(data, dict) else {}
            if not result.get("ok"):
                self.progress.setVisible(False)
                self.status.setText(f"打包未启动：{result.get('message') or '未知原因'}")
                self.start_btn.setEnabled(True)
                self._stop_polling()
            return
        if route.endswith("/feedback/package-status"):
            self._apply_status(data if isinstance(data, dict) else {})

    def _on_failed(self, path: str, message: str) -> None:
        if "/feedback/" in path:
            self.progress.setVisible(False)
            self.status.setText(f"请求失败：{message}")
            self.start_btn.setEnabled(True)
            self._stop_polling()


__all__ = ["FeedbackDialog", "SYSTEM_LOG_TIP", "POLL_MS"]
