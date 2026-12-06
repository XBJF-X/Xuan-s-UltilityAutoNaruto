# -*- coding: utf-8 -*-
"""Qt 主窗口（M2：顶栏 + 双模式 tab + 卡片网格 + 控件样张）。

对应 docs/ui-qt-full-rewrite-plan.md 的 §2.1 首页与 §2.2 详情页骨架。
M2 只交付"能跑的壳 + 主题样张"：卡片数据是假数据（``--demo``），
真实数据要等 M3 接 ``scheduler.snapshot``。通信层已经通了（``ui/api/client.py``），
``--port`` 模式下会把 WS 连上并把日志打到标准输出。
"""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QMainWindow, QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QTableView,
    QVBoxLayout, QWidget,
)

from ui.api.client import DEFAULT_PORT, HttpClient, WsClient
from ui.resources import icons
from ui.resources.theme import COLORS, qss
from ui.views.detail import DetailPage, demo_logs, demo_tasks_for
from ui.widgets.cards import CardData, ConfigCard, make_demo_cards
from ui.widgets.common import icon_button, set_prop, text_button
from ui.widgets.table import SimpleTableModel, level_color

RESOURCES = Path(__file__).resolve().parent / "resources"


# ------------------------------------------------------------------ 基础控件
class GradientLabel(QLabel):
    """``n-gradient-text`` 的等价物：给文字画线性渐变（QSS 做不到）。"""

    def __init__(self, text: str, size: int = 23, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._size = size
        font = QFont()
        font.setPixelSize(size)
        font.setBold(True)
        self.setFont(font)
        self.setFixedHeight(size + 8)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setFont(self.font())
        gradient = QLinearGradient(0, 0, max(1, self.width()), 0)
        gradient.setColorAt(0.0, QColor(COLORS["primary"]))
        gradient.setColorAt(1.0, QColor("#36ad6a"))
        pen = QPen()
        pen.setBrush(gradient)
        painter.setPen(pen)
        painter.drawText(self.rect(), int(self.alignment()), self.text())
        painter.end()


class TopBar(QFrame):
    """顶栏：品牌 + 连接状态 + 工具按钮（对齐 Layout.vue 的 .topbar）。"""

    refresh = Signal()
    screenshot = Signal()
    feedback = Signal()
    graph = Signal()
    update = Signal()
    settings = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TopBar")
        self.setFixedHeight(58)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 8, 16, 8)
        layout.setSpacing(10)

        logo = QLabel()
        logo.setFixedSize(28, 28)
        icon_path = RESOURCES / "logo.ico"
        if icon_path.exists():
            pm = QPixmap(str(icon_path))
            if not pm.isNull():
                logo.setPixmap(pm.scaled(28, 28, Qt.AspectRatioMode.KeepAspectRatio,
                                         Qt.TransformationMode.SmoothTransformation))
        layout.addWidget(logo)

        brand = GradientLabel("Xuan-s-UltilityAutoNaruto", 23)
        brand.setCursor(Qt.CursorShape.PointingHandCursor)
        layout.addWidget(brand)

        self.conn = QLabel("● 未连接")
        self.conn.setProperty("tag", "error")
        layout.addWidget(self.conn)
        layout.addStretch(1)

        for name, tip, signal in (
            ("RefreshOutlined", "刷新", self.refresh),
            ("CameraOutlined", "截图", self.screenshot),
            ("FolderOpenOutlined", "反馈", self.feedback),
            ("HubOutlined", "场景资源", self.graph),
            ("SystemUpdateOutlined", "检查更新", self.update),
            ("SettingsOutlined", "设置", self.settings),
        ):
            btn = icon_button(name, tip)
            btn.clicked.connect(signal)
            layout.addWidget(btn)

        help_btn = icon_button("HelpOutlineOutlined", "Q&A")
        layout.addWidget(help_btn)

    def set_connected(self, ok: bool) -> None:
        self.conn.setText("● 已连接" if ok else "● 未连接")
        set_prop(self.conn, "tag", "success" if ok else "error")


class ModeTabs(QWidget):
    """账号配置 / 任务预设 双模式切换（对齐 .config-type-tabs）。"""

    changed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._buttons: dict[str, QPushButton] = {}
        for key, text in (("account", "账号配置"), ("preset", "任务预设")):
            btn = QPushButton(text)
            btn.setProperty("variant", "tab")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, k=key: self.set_current(k))
            layout.addWidget(btn)
            self._buttons[key] = btn
        layout.addStretch(1)
        self._current = "account"
        self.set_current("account", emit=False)

    @property
    def current(self) -> str:
        return self._current

    def set_current(self, key: str, emit: bool = True) -> None:
        self._current = key
        for k, btn in self._buttons.items():
            set_prop(btn, "active", "true" if k == key else "false")
        if emit:
            self.changed.emit(key)


class CardGrid(QWidget):
    """卡片网格：按窗口宽度算列数，用 QGridLayout 重排（卡片宽度固定 300）。

    ⚠️ 实测记录（M2）：这里最初用的是 Qt 官方 ``FlowLayout`` + ``QScrollArea``，
    结果**整颗窗口多出 +107MB RSS**（6 张卡本身只有 0.6MB）——FlowLayout 的
    ``heightForWidth`` 与滚动条的出现/消失互相触发，形成布局反馈环，每次都重新分配
    后备缓冲。改为「算列数 + QGridLayout 重排（列数不变就直接返回）」后回到基线。
    不要为了"看起来更优雅"换回 FlowLayout。
    """

    CARD_W = 300
    SPACING = 14

    card_clicked = Signal(str)
    card_action = Signal(str, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(self.SPACING)
        self._grid.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self._cards: dict[str, ConfigCard] = {}
        self._cols = 0

    def set_cards(self, cards: list[CardData]) -> None:
        for card in self._cards.values():
            self._grid.removeWidget(card)
            card.setParent(None)
            card.deleteLater()
        self._cards.clear()
        self._cols = 0
        for data in cards:
            card = ConfigCard(data, self)
            card.clicked.connect(self.card_clicked)
            card.action.connect(self.card_action)
            self._cards[data.id] = card
        self._relayout()

    def update_card(self, data: CardData) -> None:
        card = self._cards.get(data.id)
        if card is not None:
            card.apply(data)

    def _columns(self) -> int:
        """按可用宽度算列数。

        预留 14px 给竖向滚动条：否则"内容变高 → 出现滚动条 → 宽度变小 → 列数变少
        → 更高 → 滚动条持续存在…"会来回震荡（M2 实测：震荡期间整窗多出 ~100MB）。
        预留后列数不再受滚动条出现与否影响，位置稳定。
        """
        usable = max(1, (self.width() or self.CARD_W) - 14)
        return max(1, (usable + self.SPACING) // (self.CARD_W + self.SPACING))

    def _relayout(self) -> None:
        cols = self._columns()
        if cols == self._cols:
            return  # 列数没变就不动布局（防反馈环，见类注释）
        self._cols = cols
        for col in range(self._grid.columnCount()):
            self._grid.setColumnStretch(col, 0)
        for row in range(self._grid.rowCount()):
            self._grid.setRowStretch(row, 0)
        for index, card in enumerate(self._cards.values()):
            self._grid.addWidget(card, index // cols, index % cols)
        rows = (len(self._cards) + cols - 1) // cols if self._cards else 0
        self._grid.setColumnStretch(cols, 1)   # 右侧留白列，避免卡片被拉伸开
        if rows:
            self._grid.setRowStretch(rows, 1)  # 底部留白行

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._relayout()


class HomePage(QScrollArea):
    """首页：可滚动的卡片区。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.grid = CardGrid()
        self.setWidget(self.grid)


class SamplePanel(QFrame):
    """控件样张（只在 ``--demo`` 出现）：一次性看全按钮/输入/表格/日志的观感。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Panel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(10)

        title = QLabel("控件样张（M2 主题对照，非最终页面）")
        title.setProperty("role", "section")
        layout.addWidget(title)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(text_button("主按钮", "PlayArrowOutlined", "primary"))
        row.addWidget(text_button("次按钮"))
        row.addWidget(text_button("危险操作", "DeleteOutlined", "danger"))
        row.addWidget(text_button("文字按钮", "", "text"))
        edit = QLineEdit()
        edit.setPlaceholderText("搜索日志…")
        edit.setFixedWidth(200)
        row.addWidget(edit)
        combo = QComboBox()
        combo.addItems(["全部配置", "玄不救非", "雷电2号"])
        combo.setFixedWidth(140)
        row.addWidget(combo)
        check = QCheckBox("调试模式")
        row.addWidget(check)
        row.addStretch(1)
        layout.addLayout(row)

        tables = QHBoxLayout()
        tables.setSpacing(12)

        self.task_model = SimpleTableModel(
            ["优先级", "任务", "状态", "下次执行"],
            [["001", "每日分享", "就绪", "05:01"],
             ["002", "金币招财", "执行中", "—"],
             ["003", "任务集会所", "等待", "07:30"],
             ["004", "秘境探险", "等待", "—"],
             ["005", "叛忍来袭", "等待", "21:00"]],
        )
        task_table = QTableView()
        task_table.setModel(self.task_model)
        task_table.verticalHeader().setVisible(False)
        task_table.horizontalHeader().setStretchLastSection(True)
        task_table.setMinimumHeight(180)
        tables.addWidget(task_table, 1)

        self.log_model = SimpleTableModel(["时间", "级别", "内容"])
        self.log_model.set_colorizer(1, lambda v, row: level_color(v))
        demo_logs = [
            ("20:04:12", "INFO", "调度器已启动"),
            ("20:04:13", "DEBUG", "识别到场景: 主场景"),
            ("20:04:14", "INFO", "TransitionManager: 主场景->每日分享"),
            ("20:04:16", "WARNING", "网络不畅通 弹窗，已自动关闭"),
            ("20:04:18", "ERROR", "任务失败: 忍界指引（已挂条幅）"),
        ]
        for row in demo_logs:
            self.log_model.append_row(row)
        log_table = QTableView()
        log_table.setModel(self.log_model)
        log_table.verticalHeader().setVisible(False)
        log_table.horizontalHeader().setStretchLastSection(True)
        log_table.setMinimumHeight(180)
        tables.addWidget(log_table, 2)

        layout.addLayout(tables)


# ------------------------------------------------------------------ 主窗口
class MainWindow(QMainWindow):
    def __init__(self, port: int = DEFAULT_PORT, demo: bool = False,
                 sample: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.demo = demo
        self.setWindowTitle("Xuan 火影忍者日常助手")
        self.resize(1300, 860)

        self._all_cards = make_demo_cards() if demo else []
        self._http: HttpClient | None = None
        self._ws: WsClient | None = None

        root = QWidget()
        root.setObjectName("PageRoot")
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.topbar = TopBar()
        self.topbar.refresh.connect(lambda: self._status("刷新（M3 接后端）"))
        self.topbar.settings.connect(lambda: self._status("设置页（M4）"))
        self.topbar.update.connect(lambda: self._status("更新弹窗（M5）"))
        outer.addWidget(self.topbar)

        self.detail = DetailPage()
        self.detail.back.connect(self._back_to_home)
        self.detail.start_requested.connect(
            lambda cid: self._status(f"{cid}：启动调度器（M3 接后端）"))
        self.detail.pause_requested.connect(
            lambda cid: self._status(f"{cid}：暂停调度器（M3 接后端）"))
        self.detail.screenshot_requested.connect(
            lambda cid: self._status(f"{cid}：截图（M3 接后端）"))
        self.detail.settings_requested.connect(
            lambda cid: self._status(f"{cid}：配置参数（M4）"))
        self.detail.execute_task.connect(
            lambda cid, name: self._status(f"{cid}：立即执行 {name}（M3 接后端）"))
        self.detail.toggle_task.connect(
            lambda cid, name, on: self._status(
                f"{cid}：{'启用' if on else '禁用'} {name}（M3 接后端）"))

        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(16, 12, 16, 14)
        body_layout.setSpacing(10)

        head = QHBoxLayout()
        self.tabs = ModeTabs()
        self.tabs.changed.connect(self._on_mode_changed)
        head.addWidget(self.tabs)
        head.addStretch(1)
        self.new_btn = QPushButton("新建账号配置")
        self.new_btn.setProperty("variant", "primary")
        self.new_btn.setIcon(icons.icon("AddOutlined", "#ffffff", 16))
        self.new_btn.setIconSize(QSize(16, 16))
        self.new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        head.addWidget(self.new_btn)
        body_layout.addLayout(head)

        self.status = QLabel("—")
        self.status.setProperty("role", "tertiary")
        body_layout.addWidget(self.status)

        self.home = HomePage()
        self.home.grid.card_clicked.connect(self._on_card_clicked)
        self.home.grid.card_action.connect(self._on_card_action)
        body_layout.addWidget(self.home, 1)

        # 首页**只放卡片**（任务队列/日志属于"点击卡片进入的二级页"，见方案 §2.2）。
        # 控件样张只在 --sample 时挂出来，专门用于评审按钮/表格的观感。
        if sample:
            self.sample = SamplePanel()
            body_layout.addWidget(self.sample)
        else:
            self.sample = None

        outer.addWidget(body)
        # 首页 ↔ 二级页（点卡片进入；返回按钮回首页）
        self.stack = QStackedWidget()
        self.stack.addWidget(body)
        self.stack.addWidget(self.detail)
        self._home = body
        outer.addWidget(self.stack)
        self.setCentralWidget(root)
        self._refresh_cards()

        if not demo:
            self._http = HttpClient(port, self)
            self._http.failed.connect(lambda path, err: self._status(f"{path} 失败：{err}"))
            self._ws = WsClient(port, self)
            self._ws.connected.connect(self.topbar.set_connected)
            self._ws.notice.connect(self._status)
            self._ws.parsed.connect(self._on_parsed)
            self._ws.start()
            self._status(f"正在连接 127.0.0.1:{port} …")

    # ---- 卡片区 ----
    def _refresh_cards(self) -> None:
        kind = self.tabs.current
        cards = [c for c in self._all_cards if c.kind == "account"] \
            if kind == "account" else [c for c in self._all_cards if c.kind == "preset"]
        self.home.grid.set_cards(cards)
        self.new_btn.setText("新建账号配置" if kind == "account" else "新建任务预设")
        if self.demo:
            counts = {k: sum(1 for c in self._all_cards if c.kind == k)
                      for k in ("account", "preset")}
            self._status(f"主题样张：账号配置 {counts['account']} 个，任务预设 "
                         f"{counts['preset']} 个（M2 假数据）")

    def _on_mode_changed(self, kind: str) -> None:
        self._refresh_cards()

    def _on_card_clicked(self, card_id: str) -> None:
        self.open_detail(card_id)

    def _on_card_action(self, card_id: str, action: str) -> None:
        if action == "detail":
            self.open_detail(card_id)
            return
        self._status(f"{card_id} → {action}（M3 接后端 API）")

    def open_detail(self, card_id: str) -> None:
        """进入二级页；演示模式下顺带灌假任务与假日志。"""
        data = next((c for c in self._all_cards if c.id == card_id), None)
        if data is None:
            return
        self.detail.set_card(data)
        if self.demo:
            self.detail.load_tasks(demo_tasks_for(card_id))
            self.detail.load_logs(demo_logs())
        self.stack.setCurrentWidget(self.detail)

    def open_detail_demo(self, index: int = 0) -> None:
        """给 ``--page detail`` 用：直接打开第 N 张卡片的详情（只用于截图/评审）。"""
        kinds = [c for c in self._all_cards if c.kind == "account"]
        if 0 <= index < len(kinds):
            self.open_detail(kinds[index].id)

    def _back_to_home(self) -> None:
        self.stack.setCurrentWidget(self._home)

    # ---- 通信 ----
    def _on_parsed(self, frame: dict) -> None:
        kind = frame.get("kind")
        if kind == "logs":
            for entry in frame.get("entries") or []:
                line = f"[{entry.get('level')}] {entry.get('message')}"
                print(line)
                if self.sample is not None:
                    self.sample.log_model.append_row(
                        ["—", entry.get("level", "INFO"), entry.get("message", "")],
                        max_rows=800)
        elif kind == "message":
            msg = frame.get("message") or {}
            if msg.get("type") == "hello":
                self._status(f"已连接后端，协议 v{msg.get('protocol')}")
            elif msg.get("type") in ("status", "scheduler_snapshot"):
                self._status("收到调度器快照（M3 渲染卡片）")
        else:
            print(f"[ws] 忽略未知帧：{frame.get('type')}")

    def _status(self, text: str) -> None:
        self.status.setText(text)

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._ws is not None:
            self._ws.stop()
        super().closeEvent(event)


def build_app(argv: list[str] | None = None):
    """创建 QApplication 并套上主题（供 ``ui/main.py`` 与测试共用）。"""
    from PySide6.QtWidgets import QApplication

    from ui.resources.theme import app_font

    app = QApplication.instance() or QApplication(argv or sys.argv[:1])
    app.setFont(app_font())
    app.setStyleSheet(qss())
    return app


__all__ = ["MainWindow", "build_app", "GradientLabel", "TopBar", "ModeTabs",
           "CardGrid", "HomePage", "SamplePanel", "QTimer", "QSizePolicy"]
