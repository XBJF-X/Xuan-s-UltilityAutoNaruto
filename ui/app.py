# -*- coding: utf-8 -*-
"""Qt 主窗口（M2：顶栏 + 双模式 tab + 卡片网格 + 控件样张）。

对应 docs/ui-qt-full-rewrite-plan.md 的 §2.1 首页与 §2.2 详情页骨架。
M2 只交付"能跑的壳 + 主题样张"：卡片数据是假数据（``--demo``），
真实数据要等 M3 接 ``scheduler.snapshot``。通信层已经通了（``ui/api/client.py``），
``--port`` 模式下会把 WS 连上并把日志打到标准输出。
"""

from __future__ import annotations

import logging
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

from PySide6.QtCore import (
    QEasingCurve, QEvent, QSize, Qt, QTimer, QUrl, QVariantAnimation, Signal,
)
from PySide6.QtGui import (
    QColor, QDesktopServices, QFont, QGuiApplication, QIcon, QLinearGradient,
    QPainter, QPen, QPixmap, QPixmapCache,
)
from PySide6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMainWindow, QPushButton, QSizePolicy, QSplitter, QStackedWidget,
    QTableView, QVBoxLayout, QWidget,
)

from ui.api.client import DEFAULT_HOST, DEFAULT_PORT, HttpClient, WsClient
from ui.api.thumbs import ThumbnailPoller
from ui.dialogs import confirm as confirm_dialog
from ui.state.config_store import ConfigStore
from ui.state.config_ui_state import is_active_failure, runtime_state_message
from ui.resources import icons
from ui.resources.theme import COLORS, px
from ui.views.detail import DetailPage, demo_logs, demo_tasks_for
from ui.views.preset_detail import PresetDetailPage
from ui.views.settings import SettingsPage
from ui.widgets.card_size_selector import CardSizeSelector
from ui.widgets.card_view import CardModel, CardView, cards_from_configs
from ui.widgets.cards import make_demo_cards, normalize_card_mode
from ui.widgets.checkbox import CheckMark
from ui.widgets.common import icon_button, set_prop, text_button
from ui.widgets.log_view import LogRow, LogView
from ui.widgets.task_notice import TaskNoticeBanner
from ui.widgets.toast import ToastManager
from ui.widgets.table import SimpleTableModel, level_color

RESOURCES = Path(__file__).resolve().parent / "resources"

#: 顶栏 GitHub 按钮打开的项目主页（与 README 一致）
GITHUB_URL = "https://github.com/XBJF-X/Xuan-s-UltilityAutoNaruto"
#: 顶栏 Q&A 按钮打开的 README「常见问题和注意事项」锚点
QA_URL = GITHUB_URL + "#常见问题和注意事项"

#: 右键菜单动作 → 状态栏提示文案
ACTION_LABEL = {
    "start": "启动调度器",
    "pause": "暂停调度器",
    "run_once": "执行一次",
    "emu_start": "启动模拟器",
    "emu_stop": "关闭模拟器",
    "game_start": "启动火影",
    "launch_chain": "一键启动",
    "stop_launch_chain": "停止一键启动",
    "copy": "复制配置",
    "rename": "重命名",
    "delete": "删除",
    "open_log": "日志打包",
    "reset_corrupt": "重置损坏配置",
}


#: 一键启动链路里的动作：彼此互斥（"一键启动"已经包含开模拟器/开火影/启动调度器）
LAUNCH_ACTIONS = {"start", "run_once", "emu_start", "game_start", "launch_chain"}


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
        gradient.setColorAt(1.0, QColor(COLORS["brand_grad_end"]))
        pen = QPen()
        pen.setBrush(gradient)
        painter.setPen(pen)
        painter.drawText(self.rect(), int(self.alignment()), self.text())
        painter.end()


class TopBar(QFrame):
    """顶栏：品牌 + 连接状态 + 工具按钮（对齐 Layout.vue 的 .topbar）。

    **只属于首页**：二级页有自己的头部（返回/配置名/状态/启动暂停/截图/日志/配置设置），
    否则用户会以为"更新日志"在二级页也能看到（实际归主程序日志）。
    """

    graph = Signal()
    update = Signal()
    settings = Signal()
    github = Signal()
    help = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TopBar")
        self.setFixedHeight(px(50))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(px(16), px(6), px(16), px(6))
        layout.setSpacing(px(10))

        logo = QLabel()
        logo.setFixedSize(px(24), px(24))
        icon_path = RESOURCES / "logo.ico"
        if icon_path.exists():
            pm = QPixmap(str(icon_path))
            if not pm.isNull():
                logo.setPixmap(pm.scaled(px(24), px(24), Qt.AspectRatioMode.KeepAspectRatio,
                                         Qt.TransformationMode.SmoothTransformation))
        layout.addWidget(logo)

        brand = GradientLabel("Xuan-s-UltilityAutoNaruto", px(19))
        brand.setCursor(Qt.CursorShape.PointingHandCursor)
        layout.addWidget(brand)

        self.conn = QLabel("未连接")
        self.conn.setProperty("tag", "error")
        self.conn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        layout.addWidget(self.conn)
        layout.addStretch(1)

        from ui.widgets.theme_button import ThemeButton

        # 顺序：深浅切换 → GitHub 主页 → Q&A → 场景资源 → 检查更新 → 设置
        self.theme_btn = ThemeButton()
        layout.addWidget(self.theme_btn)

        self.github_btn = icon_button("GitHub", "打开 GitHub 项目页")
        self.github_btn.clicked.connect(self.github)
        layout.addWidget(self.github_btn)

        self.help_btn = icon_button("QuestionAnswerOutlined", "Q&A")
        self.help_btn.clicked.connect(self.help)
        layout.addWidget(self.help_btn)

        self.graph_btn = icon_button("AccountTreeOutlined", "场景资源")
        self.graph_btn.clicked.connect(self.graph)
        layout.addWidget(self.graph_btn)

        self.update_btn = icon_button("CloudDownloadOutlined", "检查更新")
        self.update_btn.clicked.connect(self.update)
        layout.addWidget(self.update_btn)

        self.settings_btn = icon_button("SettingsOutlined", "设置")
        self.settings_btn.clicked.connect(self.settings)
        layout.addWidget(self.settings_btn)

    def set_connected(self, ok: bool) -> None:
        self.conn.setText("已连接" if ok else "未连接")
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


class SamplePanel(QFrame):
    """控件样张（只在 ``--sample`` 出现）：一次性看全按钮/输入/表格/日志的观感。

    历史结论（docs/ui-qt-full-rewrite-plan.md §10.7/§10.8）——别再走回去：
    * FlowLayout + QScrollArea 因 heightForWidth 与滚动条互相触发 → +107MB；
    * "一行一个 QWidget" 的卡片网格（QGridLayout）≥2 行时仍多出 ~100MB；
    * 最终方案：``QListView`` IconMode + 自绘 delegate（首页卡片墙，
      ``ui/widgets/card_view.py``），74MB / 私有 36MB，且不随配置数增长。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Panel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(px(14), px(12), px(14), px(14))
        layout.setSpacing(px(10))

        title = QLabel("控件样张（M2 主题对照，非最终页面）")
        title.setProperty("role", "section")
        layout.addWidget(title)

        row = QHBoxLayout()
        row.setSpacing(px(8))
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
        check = CheckMark("调试模式")
        row.addWidget(check)
        row.addStretch(1)
        layout.addLayout(row)

        tables = QHBoxLayout()
        tables.setSpacing(px(12))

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
        # 状态仓先于下面的 _all_cards/_snapshots 等赋值创建；属性 setter 转发到它
        self._store = ConfigStore(make_demo_cards() if demo else [])
        self.setWindowTitle("Xuan 火影忍者日常助手")
        self.resize(px(1120), px(560))
        # 最小尺寸：宽到能放下 3 张卡片（约 1000px），高不再撑满屏幕
        self.setMinimumSize(px(800), px(520))

        self._detail_cid = ""
        self._config_tasks: dict[str, dict] = {}
        self._config_detail: dict[str, dict] = {}
        #: 每配置最近一次 alerts（失败条幅/失败标签；停止/旧缓存回退时保留）
        self._alerts: dict[str, list] = {}
        #: 每配置任务预设队列缓存（实时拖拽/拖入/移除后立即更新，不从旧 config 回退覆盖）
        self._preset_queues: dict[str, list] = {}
        #: 后端已确认的队列（保存失败时立即回滚到它，再做轻量 GET 校准）
        self._preset_queue_confirmed: dict[str, list] = {}
        #: 实时保存的串行/合并状态：每配置最新待发队列、在途标记
        self._preset_queue_latest: dict[str, list] = {}
        self._preset_queue_inflight: set[str] = set()
        # v0.19：启动链/生命周期轮询/运行时/帧序号等每配置瞬态状态统一放
        # ConfigStore.ui_states；下面同名 property 返回字段视图，旧调用不变。
        #: 正在写盘的设置键（失败回滚用）
        self._pending_setting_key: str = ""
        #: 等待"显示明文"结果的敏感设置 {(section, key): True}
        self._settings_reveal_pending: dict[tuple[str, str], bool] = {}
        #: DefaultConfig 的任务 schema（参数面板用）：GET /api/configs/default-tasks
        self._task_schema: dict = {}
        #: 当前客户端版本（/api/utils/version），更新弹窗展示用
        self._current_version: str = ""
        #: 「自动更新」设置：连接/设置载入后只自动检查一次
        self._auto_update_enabled = False
        self._auto_update_checked = False
        self._auto_update_pending = False
        self._startup_shown = False
        #: 托盘：普通启动也创建托盘图标（最小化默认收起到托盘）；
        #: --tray 唤醒启动时初始隐藏，且关闭窗口收起到托盘
        self._tray_enabled = False
        self._tray_icon = None
        self._tray_menu = None
        self._allow_close = False
        #: 最小化时收起到托盘（默认开启；托盘不可用/普通关闭不走这条）
        self._minimize_to_tray = True
        #: 最小化收起标记（避免重复排队隐藏，恢复时清除）
        self._minimized_to_tray = False
        #: 关闭按钮是否收起到托盘：仅 --tray 唤醒启动为 True；
        #: 普通启动保持原行为（关闭窗口即退出）
        self._tray_close_on_close = True
        #: 运行结束自动退出程序：只处理一次（reason 缓存，防重复弹窗/重复退出）
        self._exit_requested_reason = ""
        #: 上一次展示的全局结束状态文案：相同快照重复推送时不刷屏
        self._last_run_finished_text = ""
        #: 每配置最近一条配置级状态文案：WS 快照高频重复时不再重复写配置日志
        self._last_config_status: dict[str, str] = {}
        #: M-23 / M-26 / H-06：异步动作票据（请求中状态，回执按 tag/序号去重）
        self._request_seq = 0
        self._execute_pending: dict[int, dict] = {}
        self._toggle_pending: dict[tuple[str, str], dict] = {}
        self._toggle_refresh: dict[str, str] = {}
        self._failure_dismiss_pending: dict[int, dict] = {}
        self._reset_pending: dict[int, dict] = {}
        #: 截图超限提醒队列（事件型，一次一条地弹）
        self._limit_queue: list = []
        self._limit_dialog = None
        self._limit_dialog_config = ""
        #: 全局非阻塞提醒条（按 config_id:key 去重/替换，action=clear 移除）
        self._task_notices: dict[str, dict] = {}
        #: 隐藏 UI 状态（经 DefaultSetting/setting.ini 持久化；不在全局设置页显示）
        self._ui_prefs_loaded = False
        self._card_size_mode = "large"
        self._log_collapsed = False
        self._log_expanded_height = px(270)
        self._log_anim: QVariantAnimation | None = None
        self._log_restore_attempts = 0
        self._pending_log_restore = None
        self._http: HttpClient | None = None
        self._ws: WsClient | None = None
        self._thumbs: ThumbnailPoller | None = None
        #: WS 消息类型 → handler 注册表（未知类型计数上报，不再静默忽略）
        self._ws_handlers = {
            "hello": self._on_ws_hello,
            "scheduler_snapshot": self._on_ws_snapshot,
            "status": self._on_ws_snapshot,
            "screenshot_limit": self._on_ws_screenshot_limit,
            "task_notice": self._on_ws_task_notice,
        }
        self._unknown_ws_types: dict[str, int] = {}

        root = QWidget()
        root.setObjectName("PageRoot")
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.topbar = TopBar()
        self.topbar.settings.connect(self.open_settings)
        self.topbar.update.connect(self._open_update_dialog)
        self.topbar.github.connect(self._open_github)
        self.topbar.help.connect(self._open_qa)

        # 设置页（与首页/详情页同一个 QStackedWidget）
        self.settings_page = SettingsPage()
        self.settings_page.back.connect(self._back_to_home)
        self.settings_page.save_requested.connect(self._on_settings_save)
        self.settings_page.reload_requested.connect(self._load_settings)
        self.settings_page.reveal_requested.connect(self._on_settings_reveal)

        # 场景资源子系统（M7）：页面按需创建（见 scene_graph/scene_editor property）。
        # 启动时不再实例化，也不 import 其重型 UI 依赖；用户第一次打开时再建。
        self._scene_graph = None
        self._scene_editor = None
        self.topbar.graph.connect(self.open_scene_graph)

        # 账号配置详情页与任务预设详情页分开实现（预设不往 DetailPage 里堆分支）
        self.account_detail = DetailPage()
        self.preset_detail = PresetDetailPage()
        self.detail = self.account_detail
        self._wire_detail_page(self.account_detail)
        self._wire_detail_page(self.preset_detail)

        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(px(16), px(12), px(16), px(14))
        body_layout.setSpacing(px(10))

        head = QHBoxLayout()
        self.tabs = ModeTabs()
        self.tabs.changed.connect(self._on_mode_changed)
        head.addWidget(self.tabs)
        head.addStretch(1)
        # 卡片档位选择器：首页顶部行右侧、新建按钮左边（用户确认位置）
        self.card_size_selector = CardSizeSelector()
        self.card_size_selector.changed.connect(self._on_card_size_changed)
        head.addWidget(self.card_size_selector)
        self.new_btn = QPushButton("新建账号配置")
        self.new_btn.setProperty("variant", "primary")
        self.new_btn.setIcon(icons.icon("AddOutlined", COLORS["on_primary"], px(16)))
        self.new_btn.setIconSize(QSize(px(16), px(16)))
        self.new_btn.refresh_theme = lambda: self.new_btn.setIcon(
            icons.icon("AddOutlined", COLORS["on_primary"], px(16)))
        self.new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.new_btn.clicked.connect(self._on_new_config)
        head.addWidget(self.new_btn)
        body_layout.addLayout(head)

        # 首页顶部原来有一条"状态横条"（QLabel），用户第十四轮要求去掉：
        # 它只是最后一条消息的残留，常常"程序已经启动了还停在等待…"，而且挤占卡片区。
        # 现在这些文案统一写进主程序日志（配置级消息同时写进该配置自己的日志），
        # 卡片状态只由左上角角标表达。
        self.home = CardView()
        self.home.set_action_gate(self._card_action_gate)
        self.home.set_launch_busy_checker(self._launch_busy)
        self.home.setModel(CardModel([], self.home))
        self.home.card_activated.connect(self._on_card_activated)
        self.home.card_action.connect(self._on_card_action)

        # 主程序日志（页面底部）：标题与过滤项同一行，不再单独占一行。
        # 2026-12-21 用户要求：主程序日志可向下折叠/恢复，折叠状态持久化。
        self.log_panel = QFrame()
        self.log_panel.setObjectName("Panel")
        log_panel = self.log_panel
        log_layout = QVBoxLayout(log_panel)
        log_layout.setContentsMargins(px(10), px(8), px(10), px(8))
        log_layout.setSpacing(px(4))
        self.main_logs = LogView(max_rows=500, title="主程序日志", collapsible=True)
        self.main_logs.collapsed_changed.connect(self._on_log_collapsed_changed)
        log_layout.addWidget(self.main_logs, 1)

        self.split = QSplitter(Qt.Orientation.Vertical)
        self.split.setChildrenCollapsible(False)
        self.split.addWidget(self.home)
        self.split.addWidget(log_panel)
        # 主程序日志默认给足高度（用户反馈：原来 190px 太低，看不到几行）
        log_panel.setMinimumHeight(px(150))
        self.split.setSizes([px(560), px(270)])
        self.split.setStretchFactor(0, 1)
        body_layout.addWidget(self.split, 1)

        # 控件样张只在 --sample 时挂出来，专门用于评审按钮/表格的观感。
        if sample:
            self.sample = SamplePanel()
            body_layout.addWidget(self.sample)
        else:
            self.sample = None

        # 顶栏只属于首页：二级页/设置页有自己的头部（用户反馈：二级页不该再带主功能栏）
        home_page = QWidget()
        home_layout = QVBoxLayout(home_page)
        home_layout.setContentsMargins(0, 0, 0, 0)
        home_layout.setSpacing(0)
        home_layout.addWidget(self.topbar)
        home_layout.addWidget(body, 1)

        # 首页 ↔ 二级页 ↔ 设置页（同一个 QStackedWidget，返回按钮都回首页）
        self.stack = QStackedWidget()
        self.stack.addWidget(home_page)
        self.stack.addWidget(self.account_detail)
        self.stack.addWidget(self.preset_detail)
        self.stack.addWidget(self.settings_page)
        self._home = home_page
        self.task_notice_banner = TaskNoticeBanner()
        self.task_notice_banner.dismiss_requested.connect(self._dismiss_task_notice)
        outer.addWidget(self.task_notice_banner)
        outer.addWidget(self.stack)
        self.setCentralWidget(root)
        self.toast_mgr = ToastManager(self)
        # UI 是长驻进程：限制 Qt 图像缓存，避免缩略图/预览缩放结果无界累积
        QPixmapCache.setCacheLimit(8 * 1024)
        self._refresh_cards()

        if not demo:
            self._snapshots: dict[str, dict] = {}
            self._http = HttpClient(port, self)
            self._thumbs = ThumbnailPoller(self._http, self)
            self._thumbs.thumb_ready.connect(self._on_thumb)
            self._ws = WsClient(port, self)
            self._ws.connected.connect(self._on_connected)
            self._ws.notice.connect(self._status)
            self._ws.parsed.connect(self._on_parsed)
            self._ws.video_frame.connect(self._on_video_frame)
            self._ws.start()
            self._status(f"正在连接 {DEFAULT_HOST}:{port} …")
            QTimer.singleShot(0, self._load_configs)
        else:
            self._snapshots = {}
            self._thumbs = None

    # ---- 卡片区 ----
    def _refresh_cards(self) -> None:
        kind = self.tabs.current
        cards = [c for c in self._all_cards if c.kind == "account"] \
            if kind == "account" else [c for c in self._all_cards if c.kind == "preset"]
        self.home.set_cards(cards)
        self.new_btn.setText("新建账号配置" if kind == "account" else "新建任务预设")
        if self.demo:
            counts = {k: sum(1 for c in self._all_cards if c.kind == k)
                      for k in ("account", "preset")}
            self._status(f"主题样张：账号配置 {counts['account']} 个，任务预设 "
                         f"{counts['preset']} 个（M2 假数据）")

    def _on_mode_changed(self, kind: str) -> None:
        self._refresh_cards()

    # ---- 隐藏 UI 状态（卡片档位 / 日志折叠）----
    # 持久化到 DefaultSetting/setting.ini 的隐藏键（不在全局设置页显示）；
    # 复用设置 API，不另建状态文件。
    def _save_ui_setting(self, key: str, value) -> None:
        if self._http is None:
            return
        self._http.put("/api/settings/", {
            "section": "助手设置", "key": str(key), "value": str(value),
        })

    def _apply_hidden_ui_settings(self, data) -> None:
        """首次收到 /api/settings/ 时恢复卡片档位与日志折叠状态（不播动画）。"""
        if self._ui_prefs_loaded:
            return
        self._ui_prefs_loaded = True
        section = data.get("助手设置") if isinstance(data, dict) else {}
        if not isinstance(section, dict):
            section = {}
        mode = normalize_card_mode(section.get("卡片大小") or "large")
        self.set_card_size_mode(mode, persist=False)
        collapsed = str(section.get("日志折叠") or "False").strip().lower() in (
            "true", "1", "yes", "on")
        saved_h = None
        raw_h = str(section.get("日志高度") or "").strip()
        if raw_h:
            try:
                saved_h = max(100, min(2000, int(float(raw_h))))
            except (TypeError, ValueError):
                saved_h = None
        self._apply_log_state(collapsed, saved_height=saved_h,
                              animate=False, persist=False)

    def set_card_size_mode(self, mode: str, *, persist: bool = True) -> None:
        normalized = normalize_card_mode(mode)
        self._card_size_mode = normalized
        if persist:
            self._ui_prefs_loaded = True
        selector = getattr(self, "card_size_selector", None)
        if selector is not None:
            selector.set_mode(normalized)
        if getattr(self, "home", None) is not None:
            self.home.set_size_mode(normalized)
        self._refresh_thumbs()
        self._sync_video_subs()
        if persist:
            self._save_ui_setting("卡片大小", normalized)

    def _on_card_size_changed(self, mode: str) -> None:
        self.set_card_size_mode(mode, persist=True)

    # ---- 主程序日志折叠/恢复（高度动画 + 持久化）----
    def _on_log_collapsed_changed(self, collapsed: bool) -> None:
        self._apply_log_state(bool(collapsed), animate=True, persist=True)

    def _collapsed_log_height(self) -> int:
        layout = self.log_panel.layout()
        margins = layout.contentsMargins() if layout is not None else None
        m_v = (margins.top() + margins.bottom()) if margins is not None else 0
        header = self.main_logs.header_height() if self.main_logs is not None else px(24)
        return max(px(36), int(m_v + header + px(4)))

    def _stop_log_animation(self) -> None:
        anim = self._log_anim
        self._log_anim = None
        if anim is not None:
            try:
                anim.stop()
                anim.deleteLater()
            except Exception as e:
                logging.getLogger("Xuan.UI").debug("停止日志折叠动画失败（忽略）: %s", e)

    def _finish_log_state(self, collapsed: bool, target_sizes: list[int],
                          target_collapsed: int) -> None:
        self._log_anim = None
        if len(target_sizes) >= 2:
            self.split.setSizes([max(1, int(target_sizes[0])),
                                 max(0, int(target_sizes[1]))])
        handle = self.split.handle(1)
        if collapsed:
            self.log_panel.setMinimumHeight(int(target_collapsed))
            self.log_panel.setMaximumHeight(int(target_collapsed))
            if handle is not None:
                handle.setEnabled(False)
        else:
            self.log_panel.setMinimumHeight(px(150))
            self.log_panel.setMaximumHeight(16777215)
            if handle is not None:
                handle.setEnabled(True)
            if self.main_logs is not None and self.main_logs.follow_btn.isChecked():
                QTimer.singleShot(0, self.main_logs._scroll_to_bottom)

    def _apply_log_state(self, collapsed: bool, *, saved_height: int | None = None,
                         animate: bool = False, persist: bool = False) -> None:
        """折叠/展开主日志面板（保留细条头部；动画只作用于用户点击）。

        ``persist=True`` 时经隐藏设置保存 ``日志折叠`` / ``日志高度``；
        启动恢复/外部同步传 ``persist=False``，避免回写。
        """
        collapsed = bool(collapsed)
        self._log_collapsed = collapsed
        if persist:
            self._ui_prefs_loaded = True
        if self.main_logs is not None and self.main_logs.is_collapsed() != collapsed:
            self.main_logs.set_collapsed(collapsed, notify=False)
        if saved_height is not None:
            self._log_expanded_height = max(px(100), min(px(2000), int(saved_height)))

        sizes = list(self.split.sizes())
        total = sum(sizes) if len(sizes) >= 2 and sum(sizes) > 0 else 0
        if total <= 0:
            total = self.split.height()
        if total <= 0:
            # 窗口尚未完成布局（例如设置响应早于 show）：记下待恢复状态并有限次重试，
            # 真正 show 后在 showEvent 里再补一次（托盘隐藏启动也能恢复）。
            self._pending_log_restore = (collapsed, saved_height, persist)
            if self._log_restore_attempts < 5:
                self._log_restore_attempts += 1
                QTimer.singleShot(
                    30, lambda: self._apply_log_state(
                        collapsed, saved_height=saved_height,
                        animate=False, persist=persist))
            return
        self._log_restore_attempts = 0
        self._pending_log_restore = None

        target_collapsed = self._collapsed_log_height()
        if len(sizes) < 2 or sum(sizes) <= 0:
            sizes = [max(1, total - (target_collapsed if collapsed else self._log_expanded_height)),
                     target_collapsed if collapsed else self._log_expanded_height]
        current_h = int(sizes[1])
        if collapsed:
            if saved_height is None and current_h > target_collapsed:
                self._log_expanded_height = max(px(100), current_h)
            target_h = min(target_collapsed, max(1, total - 1))
        else:
            desired = int(self._log_expanded_height)
            desired = max(px(100), min(px(2000), desired))
            min_cards = min(px(160), max(1, total // 3))
            target_h = max(target_collapsed,
                           min(desired, max(target_collapsed, total - min_cards)))
            target_h = min(target_h, max(1, total - 1))
        start_sizes = [max(1, total - current_h), current_h]
        target_sizes = [max(1, total - target_h), target_h]

        self._stop_log_animation()
        # 动画期间/折叠态允许面板收缩到目标高度；完成后再锁 min/max
        self.log_panel.setMinimumHeight(0)
        self.log_panel.setMaximumHeight(16777215)
        handle = self.split.handle(1)
        if handle is not None:
            handle.setEnabled(not collapsed)

        if animate and self.isVisible() and start_sizes != target_sizes:
            anim = QVariantAnimation(self)
            anim.setDuration(180)
            anim.setStartValue(0.0)
            anim.setEndValue(1.0)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)

            def _step(value) -> None:
                f = float(value or 0.0)
                s0 = int(round(start_sizes[0] + (target_sizes[0] - start_sizes[0]) * f))
                s1 = int(round(start_sizes[1] + (target_sizes[1] - start_sizes[1]) * f))
                self.split.setSizes([max(1, s0), max(0, s1)])

            def _done(_value=None) -> None:
                if self._log_anim is not anim:
                    return
                self._finish_log_state(collapsed, target_sizes, target_collapsed)

            anim.valueChanged.connect(_step)
            anim.finished.connect(_done)
            self._log_anim = anim
            anim.start()
        else:
            self.split.setSizes(target_sizes)
            self._finish_log_state(collapsed, target_sizes, target_collapsed)

        if persist:
            self._save_ui_setting("日志折叠", "True" if collapsed else "False")
            if collapsed:
                self._save_ui_setting("日志高度", str(int(self._log_expanded_height)))

    def _on_card_activated(self, card_id: str) -> None:
        """双击卡片才进详情（单击只是选中，用户 2026-12-08 要求）。"""
        self.open_detail(card_id)

    def _wire_detail_page(self, page) -> None:
        """账号详情页 / 预设详情页共用同一组动作接线。"""
        page.back.connect(self._back_to_home)
        page.start_requested.connect(self._on_start_requested)
        page.pause_requested.connect(self._stop_scheduler)
        page.screenshot_requested.connect(self._save_screenshot)
        page.config_requested.connect(self._open_config_page)
        page.field_changed.connect(self._on_detail_field_changed)
        page.config_changed.connect(self._on_config_changed)
        page.keymap_failed.connect(
            lambda reason: self.toast(f"键位配置：{reason}", "error", 6000))
        page.task_params_saved.connect(self._on_task_params_saved)
        page.feedback_requested.connect(self._open_feedback_dialog)
        page.task_config_requested.connect(self._on_task_config_requested)
        page.alert_dismissed.connect(self._on_alert_dismissed)
        if hasattr(page, "reset_config_requested"):
            page.reset_config_requested.connect(self._confirm_reset_corrupt_config)
        if hasattr(page, "execute_task"):
            page.execute_task.connect(self._on_execute_task)
        if hasattr(page, "toggle_task"):
            page.toggle_task.connect(self._on_toggle_task)
        if hasattr(page, "preset_queue_changed"):
            page.preset_queue_changed.connect(self._on_preset_queue_changed)

    def _on_start_requested(self, config_id: str) -> None:
        """详情页头部启动按钮：与首页右键共用同一门禁/启动入口。"""
        self._perform_card_action(config_id, "start")

    def _on_card_action(self, card_ids, action: str) -> None:
        """卡片右键菜单：单卡走原逻辑，多卡对全部选中卡依次执行同一动作。"""
        ids = [str(cid) for cid in (card_ids or []) if str(cid)]
        if not ids:
            return
        if action == "reset_corrupt":
            for cid in ids:
                self._confirm_reset_corrupt_config(cid)
            return
        if len(ids) > 1 and action in ("rename", "schedule_start", "open_log"):
            return                     # 菜单已置灰，兜底不执行
        if len(ids) == 1:
            self._perform_card_action(ids[0], action)
            return
        # 批量：整组门禁（菜单已聚合置灰，这里兜底防止绕过）
        cards = [c for c in self._all_cards if c.id in set(ids)]
        for card in cards:
            enabled, _reason = self._card_action_gate(card, action)
            if not enabled:
                return
        if action == "delete":
            self._delete_configs(ids)
            return
        for cid in ids:
            self._perform_card_action(cid, action, batch=True)
        label = ACTION_LABEL.get(action, action)
        self._status(f"已对 {len(ids)} 个配置执行{label}")
        self.toast(f"已对 {len(ids)} 个配置执行{label}", "info")
        # 复制回执会返回新卡摘要，由 _on_config_summary 增量插入

    def _perform_card_action(self, card_id: str, action: str,
                             batch: bool = False) -> None:
        """单张卡片的一个右键动作（批量时由 `_on_card_action` 逐卡调用）。"""
        if action == "reset_corrupt":
            if not batch:
                self._confirm_reset_corrupt_config(card_id)
            return
        if action == "detail":      # 菜单已移除该项（v0.18 第十二轮）；保留兜底
            self.open_detail(card_id)
            return
        card_obj = next((c for c in self._all_cards if c.id == card_id), None)
        if (card_obj is not None and getattr(card_obj, "is_invalid", False)
                and action not in ("delete", "open_log", "detail")):
            self._status(f"{card_id}：配置损坏（只读），请先「重置损坏配置」")
            return
        if self._http is None:
            self._status(f"{card_id}：{action}（演示模式，不连后端）")
            return
        if action == "stop_launch_chain":
            self._stop_launch_chain(card_id)
            return
        paths = {
            "start": f"/api/scheduler/start/{card_id}",
            "pause": f"/api/scheduler/stop/{card_id}",
            "run_once": f"/api/scheduler/start/{card_id}",
            "emu_start": f"/api/device/{card_id}/emulator/start",
            "emu_stop": f"/api/device/{card_id}/emulator/stop",
            "game_start": f"/api/device/{card_id}/game/start",
            "launch_chain": f"/api/device/{card_id}/launch-chain",
            "copy": f"/api/configs/{card_id}/duplicate",
        }
        if action == "rename":
            self._rename_config(card_id)
            return
        if action == "delete":
            if not batch:
                self._delete_config(card_id)
            return
        if action == "open_log":
            self._open_log_package_dialog(card_id)
            return
        if action == "schedule_start":
            self._open_schedule_dialog(card_id)
            return
        # 预设队列为空时：执行一次 / 一键启动（含执行预设）直接提示，不先拉起模拟器
        if (card_obj is not None and card_obj.kind == "preset"
                and action in ("start", "run_once", "launch_chain")
                and self._preset_queue_is_empty(card_id)):
            self.toast("任务预设队列为空：请进入详情页，从左侧任务树拖入任务组成队列",
                       "info", 6000)
            self._status(f"{card_id}：预设队列为空，请先拖入任务")
            return
        # 一键启动已经包含了「开模拟器 → 开火影 → 启动调度器」，
        # 进行中就不允许再执行其中任何一步（用户第 2 条）。
        if action in LAUNCH_ACTIONS and self._launch_busy(card_id):
            self.toast("一键启动正在进行中，请等它跑完", "info")
            return
        if action in ("start", "run_once"):
            # 启动调度器前先确认模拟器与火影都在运行，否则直接给出该点哪个
            self._gate_then_run(card_id, action)
            return
        if action == "pause":
            self._stop_scheduler(card_id)
            return
        path = paths.get(action)
        if path is None:
            self._status(f"{card_id}：未知操作 {action}")
            return
        if action == "emu_stop":
            self._status(f"{card_id}：正在停止调度器并关闭模拟器…")
        else:
            self._status(f"{card_id}：{ACTION_LABEL.get(action, action)}…")
        if action == "launch_chain":
            self._prepare_launch_attempt(card_id)
        if action in ("emu_start", "emu_stop", "game_start", "launch_chain"):
            self._http.post(path, timeout=60.0)
        else:
            self._http.post(path)
        # 复制回执会返回新卡摘要，由 _on_config_summary 增量插入
        if action in ("start", "pause", "run_once"):
            QTimer.singleShot(600, lambda cid=card_id: self._request_state(cid))
        if action == "launch_chain":
            self._launch_poll(card_id, 0)

    def _delete_configs(self, card_ids: list[str]) -> None:
        """批量删除配置：只确认一次，然后逐卡 DELETE。"""
        if self._http is None:
            return
        names = [self._card_name(cid) for cid in card_ids[:5]]
        more = " 等" if len(card_ids) > 5 else ""
        if not confirm_dialog.confirm(
                self, "批量删除配置",
                f"确定删除 {len(card_ids)} 个配置（{', '.join(names)}{more}）？该操作不可撤销。",
                confirm_text="删除", cancel_text="取消", destructive=True):
            return
        for cid in card_ids:
            self._http.delete(f"/api/configs/{cid}")
        self._status(f"已提交删除 {len(card_ids)} 个配置")
        self.toast(f"已提交删除 {len(card_ids)} 个配置", "info")

    # ---- 启动门禁（模拟器 / 火影 / 一键启动排他）----
    #: 一键启动的终态。后端 phase 是 "error" 而不是 "failed"；若只把
    #: failed 当终态，一次启动失败会让 launch_phase 永远停在 error，
    #: 右键菜单所有启动项被判定为"一键启动进行中"而全部置灰。
    _LAUNCH_TERMINAL_PHASES = {"done", "error", "failed", "timeout", "cancelled"}

    def _launch_busy(self, config_id: str) -> bool:
        """一键启动是否还在跑（进行中就禁止再点其它启动）。"""
        if bool(self._ui_get(config_id, "launch_chain_active", False)):
            return True
        phase = str(self._ui_get(config_id, "launch_phase", "") or "")
        return bool(phase) and phase not in self._LAUNCH_TERMINAL_PHASES

    def _card_action_gate(self, card, action: str) -> tuple[bool, str]:
        """右键菜单门禁：返回 (是否可点, 置灰原因)。

        启动类动作只拦进行中的一键启动；模拟器/火影就绪性在点击后统一由
        ``_gate_then_run`` 请求最新 ``/runtime-state`` 判定，不再依据缓存的
        runtime_state 置灰入口（避免一次旧结果把首页锁死，且详情页/首页一致）。
        """
        if action in LAUNCH_ACTIONS and self._launch_busy(card.id):
            return False, "一键启动进行中，请等它跑完"
        if (getattr(card, "is_invalid", False)
                and action not in ("delete", "open_log", "reset_corrupt", "detail")):
            return False, "配置损坏（只读），请先「重置损坏配置」"
        return True, ""

    def _preset_queue_is_empty(self, config_id: str) -> bool:
        """预设队列是否为空（优先用实时缓存；未加载时看卡片摘要任务数）。"""
        if config_id in self._preset_queues:
            return len(self._preset_queues.get(config_id) or []) == 0
        card = next((c for c in self._all_cards if c.id == config_id), None)
        if card is not None and card.kind == "preset":
            return int(card.task_count or 0) == 0
        return False

    def _gate_then_run(self, config_id: str, action: str) -> None:
        """查一次运行状态，条件满足才真正启动调度器。"""
        if self._http is None:
            return
        card = next((c for c in self._all_cards if c.id == config_id), None)
        if (card is not None and card.kind == "preset"
                and action in ("start", "run_once")
                and self._preset_queue_is_empty(config_id)):
            self.toast("任务预设队列为空：请进入详情页，从左侧任务树拖入任务组成队列",
                       "info", 6000)
            self._status(f"{config_id}：预设队列为空，已取消执行")
            return
        self._store.ui_state(config_id).pending_run_action = action
        self._http.get(f"/api/device/{config_id}/runtime-state", timeout=20.0)

    def _apply_runtime_state(self, config_id: str, data: dict) -> None:
        """记录状态 → 决定"放行启动"还是"告诉用户该先点什么"。"""
        self._store.ui_state(config_id).runtime_state = dict(data or {})
        action = self._ui_pop(config_id, "pending_run_action", "")
        if not action:
            return                               # 仅记录最近一次查询结果
        state = self._store.ui_state(config_id).runtime_state
        message = runtime_state_message(state)
        if state.get("conflict"):
            self.toast(message, "error", 8000)
            self._status(f"{config_id}：{message}")
            return
        card = next((c for c in self._all_cards if c.id == config_id), None)
        missing = []
        if not state.get("emulator"):
            missing.append("模拟器")
        if not state.get("game"):
            missing.append("火影")
        if missing:
            if card is not None and card.kind == "preset" and action in ("start", "run_once"):
                self._confirm_preset_launch(config_id, missing,
                                            detail=message, state=state)
                return
            text = message or (
                "模拟器未启动：请先「启动模拟器」或直接「一键启动」"
                if not state.get("emulator")
                else "火影忍者未启动：请先「启动火影」或直接「一键启动」")
            self.toast(text, "error", 6000)
            self._status(f"{config_id}：{text}，已取消启动调度器")
            return
        self._start_scheduler(config_id)

    def _confirm_preset_launch(self, config_id: str, missing: list[str],
                               detail: str = "",
                               state: dict | None = None) -> None:
        """预设「执行一次」时设备未就绪：确认一键启动（模拟器+火影）后执行。"""
        reason = (detail or (runtime_state_message(state) if state else "")
                  or "、".join(missing))
        if not confirm_dialog.confirm(
                self, "一键启动并执行预设",
                f"任务预设需要先启动模拟器与火影（当前未就绪：{reason}）。\n"
                "是否一键启动（模拟器+火影）后，按任务预设队列顺序执行一次？",
                confirm_text="一键启动并执行", cancel_text="取消",
                destructive=False, default_cancel=False, default_confirm=True):
            self._status(f"{config_id}：已取消执行预设（{reason}未就绪）")
            return
        if self._http is None:
            return
        self._prepare_launch_attempt(config_id)
        self._status(f"{config_id}：正在一键启动并在就绪后执行预设…")
        self._http.post(f"/api/device/{config_id}/launch-chain", timeout=60.0)
        self._launch_poll(config_id, 0)

    def open_detail(self, card_id: str) -> None:
        """进入二级页：演示模式灌假数据，真实模式用最近的 snapshot。"""
        data = next((c for c in self._all_cards if c.id == card_id), None)
        if data is None:
            return
        is_preset = data.kind == "preset"
        page = self.preset_detail if is_preset else self.account_detail
        if self.detail is not page:
            self.detail.release_preview()
        self._detail_cid = card_id
        self.detail = page
        page.set_card(data)
        # 仅“进入二级页”恢复默认自动滚动；之后快照/日志刷新 set_card 不得重置开关
        page.logs.reset_follow()
        page.show_work_page()      # 进卡片时总是先看任务队列（别停在配置页）
        if self.demo:
            if is_preset:
                page.load_tasks([])
                page.set_preset_queue([])
                page.set_alerts([])
                page.load_logs([])
            else:
                page.load_tasks(demo_tasks_for(card_id))
                page.load_logs(demo_logs())
        else:
            snap = self._snapshots.get(card_id) or {}
            alerts = self._alerts.get(card_id, [])
            if is_preset:
                saved = self._preset_queues.get(card_id) or []
                if card_id not in self._preset_queue_confirmed:
                    self._preset_queue_confirmed[card_id] = list(saved)
                rows = self._preset_rows(card_id, alerts)
                if rows:
                    page.load_tasks(rows)
                page.set_preset_queue(saved)
                page.set_alerts(alerts)
                if snap.get("running") or snap.get("preset_queue") is not None:
                    page.set_preset_runtime(
                        snap.get("preset_queue") or [],
                        snap.get("preset_progress") or {},
                        bool(snap.get("running")))
                else:
                    page.set_preset_runtime(None, None, False)
            else:
                if snap.get("tasks"):
                    page.load_tasks(self._tasks_from_snapshot(snap, card_id))
                else:
                    page.load_tasks(self._tasks_from_config(
                        {"tasks": self._config_tasks.get(card_id) or {}},
                        alerts=alerts))
                page.set_alerts(alerts)
            page.load_logs([])
            if self._http is not None:
                self._http.get(f"/api/configs/{card_id}")
                if is_preset:
                    self._http.get(f"/api/configs/{card_id}/preset-queue")
                self._request_state(card_id)
                self._http.get(f"/api/scheduler/task-failures/{card_id}")
                # 历史日志：重开窗口/重连后也能看到之前的日志（最多 200 条）
                self._http.get(f"/api/utils/log-history?config_id={card_id}&limit=200")
        self.stack.setCurrentWidget(page)
        self._sync_video_subs()

    def open_detail_demo(self, index: int = 0) -> None:
        """给 ``--page detail`` 用：直接打开第 N 张卡片的详情（只用于截图/评审）。"""
        kinds = [c for c in self._all_cards if c.kind == "account"]
        if 0 <= index < len(kinds):
            self.open_detail(kinds[index].id)

    @property
    def http(self) -> HttpClient | None:
        """给启动期脚本（截图/弹窗样张）用：拿窗口自己的 HTTP 客户端。"""
        return self._http

    def _back_to_home(self) -> None:
        self._release_detail_preview()
        self._detail_cid = ""
        self.stack.setCurrentWidget(self._home)
        self._sync_video_subs()

    # ---- 场景资源页（懒创建：启动时不再常驻） ----
    @property
    def scene_graph(self):
        if self._scene_graph is None:
            from ui.views.scene_graph import SceneGraphPage
            page = SceneGraphPage(http=getattr(self, "_http", None))
            page.back.connect(self._back_to_home)
            page.open_editor.connect(self.open_scene_editor)
            self.stack.addWidget(page)
            self._scene_graph = page
        return self._scene_graph

    @property
    def scene_editor(self):
        if self._scene_editor is None:
            from ui.views.scene_editor import SceneEditorPage
            page = SceneEditorPage(http=getattr(self, "_http", None))
            page.back.connect(self._back_to_graph)
            self.stack.addWidget(page)
            self._scene_editor = page
        return self._scene_editor

    def _release_detail_preview(self) -> None:
        detail = getattr(self, "detail", None)
        release = getattr(detail, "release_preview", None)
        if callable(release):
            release()

    # ---- 设置页 ----
    def open_scene_graph(self) -> None:
        """顶栏「场景资源」：打开场景资源图（M7 S2.2b/S2.3，原前端入口）。"""
        self._release_detail_preview()
        self.stack.setCurrentWidget(self.scene_graph)
        self.scene_graph.refresh()

    def _back_to_graph(self) -> None:
        """场景编辑器返回场景资源图。"""
        self.stack.setCurrentWidget(self.scene_graph)
        self.scene_graph.canvas.update()

    def open_scene_editor(self, scene_id: str = "", name: str = "") -> None:
        """打开场景编辑器（M7 S2.2a；S2.3 起由场景资源图双击节点调用）。"""
        self._release_detail_preview()
        self.stack.setCurrentWidget(self.scene_editor)
        self.scene_editor.open_scene(scene_id, name)

    def open_settings(self) -> None:
        self._release_detail_preview()
        self.stack.setCurrentWidget(self.settings_page)
        self._load_settings()

    def _load_settings(self) -> None:
        if self._http is None:
            self.settings_page.set_values({})
            return
        self.settings_page.status.setText("正在载入设置…")
        self._http.get("/api/settings/")

    def _on_settings_reveal(self, section: str, key: str) -> None:
        """「显示」敏感设置明文：单独走 `?reveal=true` 接口，绝不随整表返回。"""
        if self._http is None:
            return
        self._settings_reveal_pending[(section, key)] = True
        self._http.get(f"/api/settings/{section}/{key}?reveal=true")
        self.settings_page.status.setText(f"正在读取「{key}」…")

    def _on_settings_save(self, changes: list) -> None:
        if self._http is None:
            self._status("演示模式：不写后端")
            return
        for item in changes:
            self._http.put("/api/settings/", {
                "section": item.get("section", "助手设置"),
                "key": item.get("key", ""),
                "value": str(item.get("value", "")),
            })
            self._status(f"已保存：{item.get('key')}")
        # 保存后回读一次，确保界面与磁盘一致（也顺带刷新"原值"）
        QTimer.singleShot(700, self._load_settings)

    def _on_log_history(self, data, to_main: bool = False) -> None:
        """历史日志补齐（``/api/utils/log-history`` 返回 {ok, config_id, entries}）。

        ``to_main=True`` 时补到首页底部的「主程序日志」，否则补到二级页日志。
        """
        entries = data.get("entries") if isinstance(data, dict) else data
        if not isinstance(entries, list):
            return
        rows: list[LogRow] = []
        for item in entries[-800:]:
            if not isinstance(item, dict):
                continue
            ts = item.get("ts") or 0
            try:
                ts = float(ts)
            except (TypeError, ValueError):
                ts = 0.0
            if ts > 1e11:          # 毫秒 → 秒（LogRow.clock 用秒）
                ts /= 1000.0
            rows.append(LogRow(str(item.get("level") or "INFO"),
                               str(item.get("message") or ""), ts,
                               str(item.get("config_id") or "")))
        if to_main:
            self.main_logs.clear()
            self.main_logs.append_many(rows)
        elif self.stack.currentWidget() is self.detail and rows:
            self.detail.load_logs(rows)
        self._status(f"已补 {len(rows)} 条历史日志")

    # ---- 顶栏 ----
    def _open_external_url(self, url: str, opened_status: str,
                           fallback_label: str) -> None:
        """用系统浏览器打开外部地址；失败时复制地址并 toast 提示。"""
        if QDesktopServices.openUrl(QUrl(url)):
            self._status(opened_status)
            return
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(url)
        self.toast(f"无法打开浏览器，{fallback_label}已复制到剪贴板", "error", 5000)

    def _open_github(self) -> None:
        """顶栏 GitHub 按钮：用系统浏览器打开项目主页（失败时复制地址兜底）。"""
        self._open_external_url(GITHUB_URL, "已在浏览器打开 GitHub 项目页",
                                "GitHub 地址")

    def _open_qa(self) -> None:
        """顶栏 Q&A 按钮：打开 README 常见问题（失败时复制地址兜底）。"""
        self._open_external_url(QA_URL, "已在浏览器打开 Q&A 常见问题",
                                "Q&A 地址")

    def _save_screenshot(self, config_id: str, announce_global: bool = False) -> None:
        if self._http is None:
            self._status("演示模式：不截图")
            return
        self._ui_set(config_id, "pending_shot", bool(announce_global))
        self._http.post(f"/api/device/{config_id}/save-screenshot", timeout=30.0)
        self._status(f"{config_id}：正在截图…")
    # ---- 调度器 ----
    def _start_scheduler(self, config_id: str) -> None:
        if self._http is None:
            return
        # 后端已改成"受理即返回"（202），超时给 10s 足够；真正的进度走 status/snapshot
        self._http.post(f"/api/scheduler/start/{config_id}", timeout=10.0)
        self._begin_lifecycle(config_id, "start", "正在启动调度器…（约 10~30 秒）")

    def _stop_scheduler(self, config_id: str) -> None:
        if self._http is None:
            return
        self._http.post(f"/api/scheduler/stop/{config_id}", timeout=10.0)
        self._begin_lifecycle(config_id, "stop", "正在停止调度器…")

    def _begin_lifecycle(self, config_id: str, kind: str, message: str) -> None:
        """本地立即进入 starting/stopping，并启动兜底轮询（WS 断了也能收敛）。"""
        card = next((c for c in self._all_cards if c.id == config_id), None)
        if card is not None:
            card.state = "starting" if kind == "start" else "stopping"
            self.home.update_card(card)
            if self._detail_cid == config_id:
                self.detail.set_card(card)
        self._status(f"{config_id}：{message}")
        self._store.ui_state(config_id).lifecycle_polls = 0
        QTimer.singleShot(1200, lambda: self._poll_lifecycle(config_id))

    def _poll_lifecycle(self, config_id: str) -> None:
        """兜底轮询 `/scheduler/status`，直到 starting/stopping 都为 False。"""
        if self._http is None or self._ui_get(config_id, "lifecycle_polls") is None:
            return
        attempts = self._store.ui_state(config_id).lifecycle_polls
        if attempts >= 60:          # ≈120s
            self._ui_set(config_id, "lifecycle_polls", None)
            # 本地也强制收敛：不能让界面永远停在"启动中/停止中"
            card = next((c for c in self._all_cards if c.id == config_id), None)
            if card is not None and card.state in ("starting", "stopping"):
                card.state = "idle"
                self.home.update_card(card)
                if self._detail_cid == config_id:
                    self.detail.set_card(card)
            if self._launch_busy(config_id):
                self._finish_launch_active(config_id)
            self._status(f"{config_id}：启动/停止等待超时，已停止等待（请查看日志）")
            return
        self._store.ui_state(config_id).lifecycle_polls = attempts + 1
        self._http.get(f"/api/scheduler/status/{config_id}")
        QTimer.singleShot(2000, lambda: self._poll_lifecycle(config_id))

    # ---- 后端数据（配置列表 / 调度器快照 / 缩略图）----
    def _load_configs(self) -> None:
        if self._http is not None:
            self._http.get("/api/configs/")

    def _on_connected(self, ok: bool) -> None:
        self.topbar.set_connected(ok)
        self.detail.set_connection(ok)
        if ok:
            self._load_configs()
            # 启动引导要看「启动提示」，任务参数面板要看 DefaultConfig 的 schema
            self._http.get("/api/settings/")
            self._http.get("/api/configs/default-tasks")
            self._http.get("/api/utils/version")
            self._auto_update_checked = False
            self._auto_update_pending = False
            # 主程序日志的历史（config_id 用 __global__）
            self._http.get("/api/utils/log-history?config_id=__global__&limit=200")
            # 重连后服务端订阅已清空：按当前页面重新订阅实时画面
            self._sync_video_subs()

    def _on_http_failed(self, path: str, err: str) -> None:
        route = path.split("?")[0]
        if route.endswith("/activation") and route.startswith("/api/scheduler/tasks/"):
            self._untagged_task_toggle(path, error=err)
            return
        if route == "/api/update/check":
            self._auto_update_pending = False
        if self._on_setting_failed(route, err):
            return
        if route.startswith("/api/device/") and route.endswith("/launch-chain/stop"):
            cid = self._config_id_from(route)
            if any(c.id == cid for c in self._all_cards):
                self._ui_set(cid, "launch_stopping", False)
                # 保留“停止一键启动”入口，用户可重试；若后端已落 error，
                # 轮询会走终态收敛并恢复原按钮。
                self._status(f"{cid}：停止一键启动失败 —— {err}")
                self.toast(f"停止一键启动失败：{err}", "error", 6000)
            return
        if route.startswith("/api/device/") and route.endswith("/launch-chain"):
            cid = self._config_id_from(route)
            if any(c.id == cid for c in self._all_cards):
                self._ui_set(cid, "launch_await_new", False)
                self._ui_set(cid, "launch_phase", "error")
                self._status(f"{cid}：一键启动失败 —— {err}")
                self.toast(f"一键启动失败：{err}", "error", 6000)
            return
        if route.endswith("/execute") and "/scheduler/tasks/" in route:
            parts = route.split("/")
            if len(parts) >= 7:
                self._finish_execute_task(
                    error=err,
                    fallback_key=(unquote(parts[4]), unquote(parts[5])))
            return
        if route.endswith("/dismiss") and "/task-failures/" in route:
            parts = route.split("/")
            if len(parts) >= 7:
                self._finish_failure_dismiss(
                    error=err,
                    fallback_key=(unquote(parts[4]), unquote(parts[5])))
            return
        if route.endswith("/reset-corrupt") and "/configs/" in route:
            parts = route.split("/")
            self._finish_reset_corrupt(
                error=err,
                fallback_cid=unquote(parts[4]) if len(parts) > 4 else "")
            return
        if ("/scheduler/start" in route or "/scheduler/stop" in route) and "409" in err:
            # 串口互斥冲突：不是普通“已在运行”，明确指出占用方。
            if "串口" in err or "占用" in err:
                config_id = route.rstrip("/").rsplit("/", 1)[-1]
                self._status(f"{config_id}：串口被其他调度器占用，不能同时启动")
                self.toast(f"{config_id}：串口被其他调度器占用，不能同时启动",
                           "error", 6000)
                return
            # 后端语义：已在启动/运行中（或正在停止中）——不是错误，别吓用户
            self._status(f"{route.rsplit('/', 2)[-2]}：已在启动/运行中，请稍候")
            return
        if route.endswith("/save-screenshot"):
            self._notify_config(self._config_id_from(route), f"截图失败：{err}", "error", 5000)
            return
        if route.endswith("/runtime-state"):
            cid = self._config_id_from(route)
            pending = self._ui_pop(cid, "pending_run_action", "")
            if pending:
                self.toast(f"{cid}：读取运行状态失败，已取消本次启动（{err}）", "error", 6000)
                self._status(f"{cid}：读取运行状态失败：{err}")
            return
        if route.endswith("/preset-queue"):
            cid = self._config_id_from(route)
            self._preset_queue_inflight.discard(cid)
            self._preset_queue_latest.pop(cid, None)
            # 先回滚到后端已确认队列（即使后续 GET 也失败，界面不保留未保存顺序）
            confirmed = list(self._preset_queue_confirmed.get(cid) or [])
            self._preset_queues[cid] = confirmed
            page = self.preset_detail
            if page.card is not None and page.card.id == cid:
                page.set_preset_queue(confirmed)
                page.set_preset_runtime(None, None, False)
            card = next((c for c in self._all_cards if c.id == cid), None)
            if card is not None and card.kind == "preset":
                card.task_count = len(confirmed)
                if card.state not in ("running", "starting"):
                    card.progress = f"共 {len(confirmed)} 个任务" if confirmed \
                        else "共 0 个任务"
                    card.current_task = ""
                self.home.update_card(card)
            self.toast(f"{cid}：保存预设队列失败：{err}", "error", 6000)
            self._status(f"{cid}：预设队列保存失败，已回滚并重新读取队列")
            self._refresh_preset_queue(cid)
            return
        if "/scheduler/start" in route:
            cid = route.rstrip("/").rsplit("/", 1)[-1]
            if (self._ui_get(cid, "launch_chain_active", False)
                    and self._ui_get(cid, "launch_waiting_scheduler", False)):
                self._finish_launch_active(cid, phase="error")
            self.toast(f"{cid}：启动失败 —— {err}", "error", 6000)
            self._status(f"{cid}：启动失败 —— {err}")
            return
        self._status(f"{path} 失败：{err}")

    def _on_json_tagged(self, path: str, tag, data) -> None:
        """M-23/M-26/H-06：MainWindow 动作票据回执（其余请求走旧路由）。"""
        kind = tag[0] if isinstance(tag, tuple) and tag else ""
        if kind == "task.toggle":
            self._finish_task_toggle(tag, data=data)
            return
        if kind == "task.execute":
            self._finish_execute_task(tag=tag, data=data)
            return
        if kind == "failure.dismiss":
            self._finish_failure_dismiss(tag=tag, data=data)
            return
        if kind == "config.reset_corrupt":
            self._finish_reset_corrupt(tag=tag, data=data)
            return

    def _on_http_failed_tagged(self, path: str, tag, err: str) -> None:
        kind = tag[0] if isinstance(tag, tuple) and tag else ""
        if kind == "task.toggle":
            self._finish_task_toggle(tag, error=err)
            return
        if kind == "task.execute":
            self._finish_execute_task(tag=tag, error=str(err))
            return
        if kind == "failure.dismiss":
            self._finish_failure_dismiss(tag=tag, error=str(err))
            return
        if kind == "config.reset_corrupt":
            self._finish_reset_corrupt(tag=tag, error=str(err))
            return

    def _on_json(self, path: str, data) -> None:
        # 失败后的回读可能迟于下一次成功写入。按配置丢弃旧回读，避免拨杆跳回。
        path, refresh, token = path.partition("?toggle_refresh=")
        if refresh and self._toggle_refresh.get(path.rsplit("/", 1)[-1]) != token:
            return
        if path.startswith("/api/configs/default-tasks"):
            # 必须放在 /api/configs/ 分支之前（它是 dict，且不是某个配置的详情）
            if isinstance(data, dict):
                self._task_schema = data
            return
        route_early = path.split("?")[0]
        if route_early.endswith("/activation") and route_early.startswith("/api/scheduler/tasks/"):
            self._untagged_task_toggle(path, data=data)
            return
        if route_early.endswith("/reset-corrupt") and "/api/configs/" in route_early:
            parts = route_early.split("/")
            cid = unquote(parts[4]) if len(parts) > 4 else ""
            self._finish_reset_corrupt(data=data, fallback_cid=cid)
            return
        if route_early.endswith("/execute") and "/api/scheduler/tasks/" in route_early:
            parts = route_early.split("/")
            if len(parts) >= 7:
                self._finish_execute_task(
                    data=data,
                    fallback_key=(unquote(parts[4]), unquote(parts[5])))
            return
        if (route_early.startswith("/api/device/")
                and route_early.endswith("/launch-chain")
                and isinstance(data, dict)):
            self._on_launch_submit(self._config_id_from(route_early), data)
            return
        if path.startswith("/api/settings/"):
            if isinstance(data, dict) and data and all(isinstance(v, dict)
                                                       for v in data.values()):
                self.settings_page.set_values(data)
                self._apply_hidden_ui_settings(data)
                self._maybe_show_startup_notice(data)
                self._maybe_auto_check_update(data)
                return
            # 单键读取（含 `?reveal=true` 的敏感设置明文）
            if isinstance(data, dict) and "value" in data and self._settings_reveal_pending:
                section, key = next(iter(self._settings_reveal_pending))
                self._settings_reveal_pending.pop((section, key), None)
                self.settings_page.set_revealed_value(section, key,
                                                      str(data.get("value") or ""))
                self.settings_page.status.setText(f"已显示「{key}」当前值")
            return
        if path.split("?")[0] == "/api/utils/version":
            if isinstance(data, dict):
                self._current_version = str(data.get("version") or "")
            return
        if path.split("?")[0] == "/api/update/check" and self._auto_update_pending:
            self._auto_update_pending = False
            self._on_auto_update_check(data if isinstance(data, dict) else {})
            return
        if path.startswith("/api/utils/log-history"):
            self._on_log_history(data, to_main="__global__" in path)
            return
        if path.split("?")[0].endswith("/runtime-state"):
            cid = self._config_id_from(path)
            if not any(c.id == cid for c in self._all_cards):
                return
            self._apply_runtime_state(cid, data if isinstance(data, dict) else {})
            return
        if path.split("?")[0].endswith("/save-screenshot"):
            cid = self._config_id_from(path)
            if not any(c.id == cid for c in self._all_cards):
                return
            ok = bool((data or {}).get("ok"))
            file_path = str((data or {}).get("path") or "")
            # 请求来源决定提示范围：顶栏/快捷键发起的（全局动作）一定弹 toast；
            # 二级页 📷 只在对应配置的页面开着时弹，别飘到主界面。
            announce_global = self._ui_pop(cid, "pending_shot", False)
            if ok:
                name = file_path.replace("\\", "/").rsplit("/", 1)[-1] if file_path else "已保存"
                text = f"截图已保存：{name}"
                if announce_global:
                    self.toast(text, "success")
                    self._status(text)
                else:
                    self._notify_config(cid, text, "success")
            else:
                text = "截图失败：后端未返回 ok"
                if announce_global:
                    self.toast(text, "error", 5000)
                else:
                    self._notify_config(cid, text, "error", 5000)
            return
        if path.startswith("/api/utils/open-log-dir"):
            self._status("已打开日志目录")
            return
        if path == "/api/configs/":
            if isinstance(data, list):
                self._apply_configs(data)
            elif isinstance(data, dict):
                self._on_config_summary(data)
            return
        if path.startswith("/api/configs/") and isinstance(data, dict):
            route = path.split("?")[0]
            if route.endswith("/rename") or route.endswith("/duplicate"):
                self._on_config_summary(data)
                return
            if data.get("deleted"):
                self._remove_config_card(str(data.get("id") or
                                             route.rstrip("/").rsplit("/", 1)[-1]))
                return
            if route.endswith("/preset-queue"):
                cid = route.rstrip("/").rsplit("/", 1)[0].rsplit("/", 1)[-1]
                self._on_preset_queue_response(cid, data)
                return
            # 仅 /api/configs/{id} 视为配置详情；/validate、/setting 等
            # 带额外路径段的回执不能误当详情。
            if route.count("/") == 3:
                self._on_config_detail(route.rsplit("/", 1)[-1], data)
            return
        if path.startswith("/api/scheduler/task-failures/"):
            rest = path.split("?")[0].rstrip("/").split("/")
            # /api/scheduler/task-failures/{cid} 或 .../{cid}/{key}/dismiss
            if len(rest) >= 5:
                cid = rest[4]
                if not any(c.id == cid for c in self._all_cards):
                    return
                if len(rest) >= 6 and rest[-1] == "dismiss":
                    key = unquote(rest[5]) if len(rest) > 5 else ""
                    self._finish_failure_dismiss(
                        data=data, fallback_key=(unquote(cid), key))
                    return
                if isinstance(data, dict) and "alerts" in data:
                    self._apply_alerts(cid, data.get("alerts") or [])
            return
        if path.startswith("/api/scheduler/status/"):
            cid = path.rsplit("/", 1)[-1]
            if not any(c.id == cid for c in self._all_cards):
                return
            snap = self._snapshots.setdefault(cid, {})
            if isinstance(data, dict):
                snap.update(data)
                snap["config_id"] = cid
                # 停止/空闲状态回执不带预设运行计划：清掉旧缓存，避免旧计划被当运行中
                if not data.get("running") and "preset_queue" not in data:
                    snap.pop("preset_queue", None)
                    snap.pop("preset_progress", None)
            self._apply_snapshot(snap)
            return
        if path.startswith("/api/scheduler/tasks/"):
            cid = path.rsplit("/", 1)[-1]
            if not any(c.id == cid for c in self._all_cards):
                return
            snap = self._snapshots.setdefault(cid, {})
            if isinstance(data, list):
                snap["tasks"] = data
                snap["config_id"] = cid
                snap.setdefault("running", bool(data))
                self._apply_snapshot(snap)
            return
        if path.endswith("/launch-chain/stop"):
            cid = self._config_id_from(path)
            self._on_launch_stopped(cid, data if isinstance(data, dict) else {})
            return
        if path.endswith("/launch-chain/status"):
            cid = path.strip("/").split("/")[2]
            self._on_launch_status(cid, data if isinstance(data, dict) else {})
            return

    def _maybe_auto_check_update(self, data: dict) -> None:
        """设置载入后按「自动更新」开关检查一次 stable manifest。"""
        if getattr(self, "_tray_enabled", False):
            # 任务计划唤醒启动（托盘模式）不弹更新窗口，避免挡住预约启动
            self._auto_update_checked = True
            return
        try:
            settings = (data or {}).get("助手设置") or {}
            enabled = str(settings.get("自动更新", "")).strip().lower() in (
                "1", "true", "yes", "on")
        except Exception:
            enabled = False
        self._auto_update_enabled = enabled
        if not enabled or self._auto_update_checked or self._http is None:
            return
        self._auto_update_checked = True
        self._auto_update_pending = True
        self._http.get("/api/update/check?channel=stable")

    def _on_auto_update_check(self, data: dict) -> None:
        """自动检查回执：有新版本时打开 V18 更新弹窗；无更新则静默。"""
        if not data.get("ok"):
            raw = str(data.get("message") or "未知错误")
            from ui.dialogs.update_v18 import friendly_update_error

            # 网络/GitHub 不可达时给用户可操作的检查网络提示（状态栏单行展示）
            self._status(
                friendly_update_error("自动检查更新", raw).replace("\n", " "))
            return
        plan = data.get("plan") or {}
        if plan.get("noop"):
            return
        latest = data.get("latest") or {}
        version = str(latest.get("version") or "新版本")
        self._status(f"发现新版本 {version}，正在打开更新窗口…")
        self.toast(f"发现新版本 {version}", "info", 5000)
        QTimer.singleShot(0, lambda: self._open_update_dialog(initial_check=data))

    def _apply_configs(self, configs: list) -> None:
        cards = cards_from_configs(configs)
        previous = {c.id: c for c in self._all_cards}
        for card in cards:
            old = previous.get(card.id)
            if old is not None and not getattr(card, "is_invalid", False):
                card.state = old.state
                card.cover = old.cover
                card.current_task = old.current_task
                card.failed_count = old.failed_count
                card.failed_label = old.failed_label
                if card.kind == "preset":
                    # 预设队列总数来自后端摘要（最新）；空闲时进度显示任务数
                    if card.state not in ("running", "starting"):
                        card.progress = f"共 {card.task_count} 个任务" \
                            if card.task_count else "共 0 个任务"
                    card.next_run = ""
                else:
                    card.progress = old.progress
                    card.next_run = old.next_run
            elif getattr(card, "is_invalid", False):
                card.state = "error"
                card.failed_label = "配置损坏（只读）"
        self._all_cards = cards
        self._prune_config_state(valid_ids={c.id for c in cards})
        # 配置损坏（批次 6）：显式提示；后端 start 会拒绝 INVALID 配置。
        for cfg in configs or []:
            if not isinstance(cfg, dict):
                continue
            if str(cfg.get("load_state") or "").lower() != "invalid":
                continue
            cid = str(cfg.get("id") or "")
            error = str(cfg.get("load_error") or "配置文件损坏")
            key = f"config-invalid:{error}"
            if cid and self._ui_get(cid, "notified_error", "") != key:
                self._store.ui_state(cid).notified_error = key
                self.toast(f"{cid} 配置损坏：{error}", "error", 8000)
                self._status(f"{cid}：配置损坏，禁止启动（{error}）")
        self._refresh_cards()
        for card in cards:
            self._request_state(card.id)
            if self._http is not None:
                # 配置详情：调度器没在跑时用它渲染任务队列（离线也能看清单）
                self._http.get(f"/api/configs/{card.id}")
                # 持久化任务错误条幅：重启后调度器未运行也能恢复条幅/卡片失败标记
                self._http.get(f"/api/scheduler/task-failures/{card.id}")
        self._status(f"已加载 {len(cards)} 个配置")

    def _prune_config_state(self, *, valid_ids: set[str] | None = None,
                            removed: set[str] | None = None,
                            close_detail: bool = True) -> set[str]:
        """L-12：统一清理已不存在/已删除配置的所有 UI 缓存与临时态。

        ``valid_ids`` 给定时按当前配置全集剔除外部移除项；``removed`` 用于本地
        删除/重置单个配置（同 ID 随后新建不会继承旧状态/失败/预设队列）。
        不触碰全局运行标志（日/夜偏好、自动更新只检查一次等）。
        """
        known: set[str] = set(removed or set())
        pruned_store: set[str] = set()
        if valid_ids is not None:
            pruned_store = self._store.prune(valid_ids)
            known |= pruned_store
        if valid_ids is not None:
            known |= (set(self._store.ui_states) | set(self._store.snapshots)
                      | set(self._store.config_tasks) | set(self._store.config_detail)
                      | set(self._alerts) | set(self._preset_queues)
                      | set(self._preset_queue_confirmed)
                      | set(self._preset_queue_latest)
                      | set(self._preset_queue_inflight)
                      | {cid for cid, _ in self._toggle_pending}
                      | set(self._toggle_refresh)
                      | set(self._last_config_status)
                      | {c.id for c in self._all_cards}) - set(valid_ids)
        if valid_ids is not None and removed is None:
            # 仅保留当前列表的 id；任何已知 id 不在 valid_ids 中均清除
            pending_remove = ({cid for cid in known if cid not in valid_ids}
                              | pruned_store)
        else:
            pending_remove = set(known)
            if removed:
                pending_remove |= set(removed)
        if not pending_remove:
            return set()
        for mapping in (self._store.ui_states, self._store.snapshots,
                        self._store.config_tasks, self._store.config_detail,
                        self._alerts, self._preset_queues,
                        self._preset_queue_confirmed, self._preset_queue_latest,
                        self._last_config_status, self._toggle_refresh):
            for cid in pending_remove:
                mapping.pop(cid, None)
        for cid in pending_remove:
            self._preset_queue_inflight.discard(cid)
        for key in list(self._toggle_pending):
            if key[0] in pending_remove:
                self._toggle_pending.pop(key)
                if getattr(self.account_detail.card, "id", None) == key[0]:
                    self.account_detail.apply_task_toggle(key[1], None)
        for pending in (self._execute_pending, self._failure_dismiss_pending,
                        self._reset_pending):
            for seq in [s for s, rec in pending.items()
                        if str((rec or {}).get("config_id") or "") in pending_remove]:
                pending.pop(seq, None)
        self._limit_queue = [
            item for item in self._limit_queue
            if isinstance(item, dict)
            and str(item.get("config_id") or "") not in pending_remove]
        dialog_cid = getattr(self, "_limit_dialog_config", "")
        if dialog_cid in pending_remove and self._limit_dialog is not None:
            try:
                self._limit_dialog.close()
            except Exception:
                pass
        if close_detail and self._detail_cid in pending_remove:
            self._detail_cid = ""
            self._back_to_home()
        return pending_remove

    def _request_state(self, config_id: str) -> None:
        if self._http is None:
            return
        self._http.get(f"/api/scheduler/status/{config_id}")
        self._http.get(f"/api/scheduler/tasks/{config_id}")

    # ---- 预设队列实时保存 / 失败条幅 / 任务树行 ----
    def _preset_rows(self, config_id: str, alerts: list | None = None):
        """预设任务树：全部任务（不受是否启用过滤）+ 失败标签。"""
        tasks = self._config_tasks.get(config_id) or {}
        if not tasks:
            return []
        return self._tasks_from_config(
            {"tasks": tasks},
            alerts=self._alerts.get(config_id, []) if alerts is None else alerts)

    def _apply_alerts(self, config_id: str, alerts: list | None,
                      *, update_card: bool = True) -> None:
        """保存并展示失败条幅/失败标签；失败标记在停止/旧快照回退时保留。"""
        normalized = [dict(a) for a in (alerts or []) if isinstance(a, dict)]
        self._alerts[config_id] = normalized
        for page in (self.account_detail, self.preset_detail):
            card = getattr(page, "card", None)
            if card is not None and card.id == config_id:
                page.set_alerts(normalized)
        if not update_card:
            return
        card = next((c for c in self._all_cards if c.id == config_id), None)
        if card is None:
            return
        task_alert_list = [a for a in normalized
                           if str(a.get("scope") or "") == "task"
                           and is_active_failure(a)]
        card.failed_count = len(task_alert_list)
        card.failed_label = str(task_alert_list[0].get("label") or "") \
            if task_alert_list else ""
        if task_alert_list and card.state not in ("running", "starting", "stopping"):
            card.state = "error"
        self.home.update_card(card)
        if self._detail_cid == config_id:
            self.detail.set_card(card)

    def _on_alert_dismissed(self, config_id: str, key: str) -> None:
        if self._http is None:
            return
        # M-26：只发带票据请求；成功回执前不提前删除界面条幅，失败可完整恢复。
        self._request_seq += 1
        seq = self._request_seq
        tag = ("failure.dismiss", str(config_id), str(key), seq)
        self._failure_dismiss_pending[seq] = {
            "config_id": str(config_id), "key": str(key), "tag": tag}
        self._status(f"{config_id}：正在关闭失败提示…")
        path = f"/api/scheduler/task-failures/{config_id}/{key}/dismiss"
        if self._http_can_tag():
            self._http.post(path, tag=tag)
        else:
            self._http.post(path)

    def _http_can_tag(self) -> bool:
        return (self._http is not None
                and hasattr(self._http, "json_tagged"))

    def _finish_failure_dismiss(self, tag=None, data=None, error: str = "",
                                fallback_key: tuple[str, str] | None = None) -> None:
        rec = None
        if isinstance(tag, tuple) and len(tag) >= 4 and tag[0] == "failure.dismiss":
            cid_tag, key_tag, seq_tag = str(tag[1]), str(tag[2]), int(tag[3])
            if any(int(seq) > seq_tag
                   and item.get("config_id") == cid_tag
                   and item.get("key") == key_tag
                   for seq, item in self._failure_dismiss_pending.items()):
                self._failure_dismiss_pending.pop(seq_tag, None)
                return
            rec = self._failure_dismiss_pending.pop(seq_tag, None)
            if rec is None:
                return                       # 旧/重复回执
        elif fallback_key is not None:
            cid, key = fallback_key
            matches = [(seq, item) for seq, item in self._failure_dismiss_pending.items()
                       if item.get("config_id") == str(cid)
                       and item.get("key") == str(key)]
            if matches:
                seq, rec = matches[-1]
                self._failure_dismiss_pending.pop(seq, None)
            else:
                rec = {"config_id": str(cid), "key": str(key)}
        if rec is None:
            return
        cid = str(rec.get("config_id") or "")
        key = str(rec.get("key") or "")
        if not any(c.id == cid for c in self._all_cards):
            return
        result = data if isinstance(data, dict) else {}
        reason = str(error or result.get("message") or result.get("reason")
                     or result.get("detail") or "后端未确认关闭")
        if error or not result.get("ok"):
            # 失败：界面完全不改（原有条幅/卡片角标保持），明确报错。
            if isinstance(result.get("alerts"), list):
                # 若后端返回权威快照则按它恢复/重载（绝不提前/静默删除）
                self._apply_alerts(cid, result.get("alerts") or [], update_card=True)
            elif self._http is not None:
                # 重新拉取持久化条幅，确保失败后界面与后端权威状态一致
                try:
                    self._http.get(f"/api/scheduler/task-failures/{cid}")
                except Exception as e:
                    logging.getLogger("ui.app").debug(
                        "失败条幅重载请求发送失败（忽略）: %s", e)
            self.toast(f"{cid}：关闭失败提示失败：{reason}", "error", 6000)
            self._status(f"{cid}：关闭失败提示失败：{reason}")
            return
        if isinstance(result.get("alerts"), list):
            remaining = [dict(a) for a in result.get("alerts") or []
                         if isinstance(a, dict)]
        else:
            remaining = [a for a in self._alerts.get(cid, [])
                         if not ((str(a.get("scope") or "") == "system"
                                  and key == "system")
                                 or (str(a.get("scope") or "") != "system"
                                     and str(a.get("task_name") or "") == key))]
        self._apply_alerts(cid, remaining, update_card=True)
        self._status(f"{cid}：已关闭失败提示")
        self._request_state(cid)

    def _apply_preset_runtime(self, config_id: str, entries, progress,
                              running: bool) -> None:
        """把运行时预设计划/进度同步到预设详情页与卡片。"""
        page = self.preset_detail
        card = next((c for c in self._all_cards if c.id == config_id), None)
        saved = list(self._preset_queues.get(config_id) or [])
        current_card = page.card is not None and page.card.id == config_id
        if current_card:
            page.set_preset_runtime(entries, progress, running)
        if card is None or card.kind != "preset":
            return
        entry_list = [e for e in (entries or []) if isinstance(e, dict)]
        if running and entry_list:
            total = len(entry_list)
            processed = sum(1 for e in entry_list
                            if str(e.get("status") or "") in
                            ("done", "failed", "skipped"))
            card.task_count = total
            card.progress = f"{processed}/{total}" if total else "共 0 个任务"
            running_entry = next((e for e in entry_list
                                  if str(e.get("status") or "") == "running"), None)
            card.current_task = str(running_entry.get("name") or "") \
                if running_entry else ""
        else:
            total = len(saved)
            card.task_count = total
            card.progress = f"共 {total} 个任务" if total else "共 0 个任务"
            card.current_task = ""
        self.home.update_card(card)
        if self._detail_cid == config_id and current_card:
            page.set_card(card)

    def _on_preset_queue_changed(self, config_id: str, names: list) -> None:
        """预设详情页本地队列编辑（拖拽/拖入/移除）：缓存 + 单写配置（串行）。"""
        queue = [str(n) for n in (names or []) if isinstance(n, str)]
        self._preset_queues[config_id] = list(queue)
        card = next((c for c in self._all_cards if c.id == config_id), None)
        if card is not None and card.kind == "preset":
            card.task_count = len(queue)
            running = card.state in ("running", "starting")
            if not running:
                card.progress = f"共 {len(queue)} 个任务"
                card.current_task = ""
            self.home.update_card(card)
        if self._http is None:
            return
        if config_id in self._preset_queue_inflight:
            self._preset_queue_latest[config_id] = list(queue)
            return
        self._preset_queue_inflight.add(config_id)
        self._http.put(f"/api/configs/{config_id}/preset-queue",
                       {"queue": queue}, timeout=10.0)

    def _refresh_preset_queue(self, config_id: str) -> None:
        if self._http is not None:
            self._http.get(f"/api/configs/{config_id}/preset-queue")

    def _on_preset_queue_response(self, config_id: str, data: dict) -> None:
        """预设队列 GET/PUT 回执：更新缓存/详情页；丢弃旧响应并继续发送最新编辑。"""
        if not isinstance(data, dict):
            return
        if not any(c.id == config_id for c in self._all_cards):
            return
        was_inflight = config_id in self._preset_queue_inflight
        self._preset_queue_inflight.discard(config_id)
        queue = [str(n) for n in (data.get("queue") or []) if isinstance(n, str)]
        latest = self._preset_queue_latest.get(config_id)
        if was_inflight:
            # 即使后面要继续发送最新编辑，这个回执也代表后端上一份已确认状态
            self._preset_queue_confirmed[config_id] = list(queue)
        if latest is not None and list(latest) != queue and was_inflight:
            # 还有更新的本地编辑：先不把旧回执覆盖到页面，继续发送最新队列
            self._preset_queue_inflight.add(config_id)
            self._http.put(f"/api/configs/{config_id}/preset-queue",
                           {"queue": list(latest)}, timeout=10.0)
            return
        self._preset_queue_latest.pop(config_id, None)
        self._preset_queues[config_id] = list(queue)
        self._preset_queue_confirmed[config_id] = list(queue)
        page = self.preset_detail
        if page.card is not None and page.card.id == config_id:
            page.set_preset_queue(queue)
        card = next((c for c in self._all_cards if c.id == config_id), None)
        if card is not None and card.kind == "preset":
            card.task_count = len(queue)
            runtime = data.get("runtime")
            running = bool(isinstance(runtime, dict) and runtime)
            if runtime:
                self._apply_preset_runtime(
                    config_id, runtime.get("entries") or [],
                    runtime.get("progress") or {}, running)
            else:
                if card.state not in ("running", "starting"):
                    card.progress = f"共 {len(queue)} 个任务"
                    card.current_task = ""
                if self._detail_cid == config_id and page.card is not None:
                    page.set_preset_runtime(None, None, False)
                self.home.update_card(card)

    def _card_from_summary(self, summary: dict):
        """把后端 ConfigSummary 转成卡片数据。"""
        cards = cards_from_configs([summary] if isinstance(summary, dict) else [])
        return cards[0] if cards else None

    def _on_config_summary(self, summary: dict) -> None:
        """新建/复制/重命名单卡回执：只更新一张卡，不触发全量 reload。"""
        card = self._card_from_summary(summary)
        if card is None:
            return
        old = next((c for c in self._all_cards if c.id == card.id), None)
        if old is None:
            self._all_cards.append(card)
            if card.kind == self.tabs.current:
                self.home.add_card(card)
            # 新配置只需要补自己的详情/状态，不请求其它配置
            self._request_state(card.id)
            if self._http is not None:
                self._http.get(f"/api/configs/{card.id}")
            self._status(f"已创建配置：{card.name}（{card.id}）")
            return

        # 重命名/同 id 更新：保留运行态、进度、封面、失败状态和任务数
        card.state, card.progress = old.state, old.progress
        card.next_run, card.cover = old.next_run, old.cover
        card.current_task, card.subtitle = old.current_task, old.subtitle
        card.tags = list(old.tags)
        card.failed_count, card.failed_label = old.failed_count, old.failed_label
        if old.task_count:
            card.task_count = old.task_count
        for index, existing in enumerate(self._all_cards):
            if existing.id == card.id:
                self._all_cards[index] = card
                break
        if card.kind == self.tabs.current:
            self.home.update_card(card)
        if self._detail_cid == card.id:
            self.detail.set_card(card)
        detail = self._config_detail.get(card.id)
        if isinstance(detail, dict):
            detail["username"] = card.name
        self._status(f"配置已更新：{card.name}（{card.id}）")

    def _remove_config_card(self, config_id: str) -> None:
        """删除配置回执：移除单卡并清理本地状态，不触发全量 reload。"""
        cid = str(config_id or "")
        if not cid:
            return
        existed = any(c.id == cid for c in self._all_cards)
        self._all_cards = [c for c in self._all_cards if c.id != cid]
        self.home.remove_card(cid)
        self._prune_config_state(removed={cid})
        if self._detail_cid == cid:
            self._back_to_home()
        self._sync_video_subs()
        if existed:
            self._status(f"已删除配置：{cid}")
            self.toast(f"已删除配置：{cid}", "success")

    #: 任务类型（后端 TaskType 枚举）→ 详情页任务树分组名
    TASK_GROUP = {0: "每日", 1: "每周", 2: "每月", 3: "周期", 4: "活动"}

    def _tasks_from_config(self, data: dict, alerts: list | None = None) -> list:
        """用配置详情里的全部任务构造任务树行（任务树始终包含禁用任务）。

        失败标签来自 alerts（任务级）；账号队列仍只取启用任务。
        """
        import time as _time

        from ui.widgets.task_list import TaskRow

        failed_map = {}
        for alert in (alerts or []):
            if (isinstance(alert, dict)
                    and str(alert.get("scope") or "") == "task"
                    and is_active_failure(alert)):
                failed_map[str(alert.get("task_name") or "")] = alert
        rows: list[TaskRow] = []
        for name, task in (data.get("tasks") or {}).items():
            enabled = bool(task.get("是否启用"))
            ts = task.get("下次执行时间") or 0
            next_run = _time.strftime("%Y-%m-%d %H:%M", _time.localtime(ts)) if ts else "—"
            alert = failed_map.get(str(name))
            failed = bool(alert)
            rows.append(TaskRow(
                name=str(name),
                group=self.TASK_GROUP.get(task.get("类型"), "任务"),
                priority=int(task.get("基础优先级") or 0),
                status="failed" if failed else ("waiting" if enabled else "disabled"),
                next_run=next_run,
                enabled=enabled,
                next_execute_at=(datetime.fromtimestamp(ts) if ts else None),
                failed=failed,
                failure_label=str((alert or {}).get("label") or ""),
                failure_reason=str((alert or {}).get("reason") or ""),
            ))
        return rows

    def _on_config_detail(self, config_id: str, data: dict) -> None:
        if not any(c.id == config_id for c in self._all_cards):
            return
        self._config_detail[config_id] = data
        self._config_tasks[config_id] = data.get("tasks") or {}
        self._sync_open_config_pages(config_id, data)
        snap = self._snapshots.get(config_id) or {}
        card = next((c for c in self._all_cards if c.id == config_id), None)
        is_preset = bool(card is not None and card.kind == "preset")
        alerts = self._alerts.get(config_id, [])
        if self._detail_cid == config_id:
            # 日志面板右上角的「调试模式 / 保存截图」开关跟着配置走
            fields = data.get("setting_dics") or {}

            def _on(key: str) -> bool:
                value = fields.get(key)
                return str(value).strip().lower() in ("1", "true")

            self.detail.set_toggles(_on("调试模式"), _on("保存截图"))
        if is_preset:
            queue = data.get("preset_queue")
            if (isinstance(queue, list)
                    and config_id not in self._preset_queue_inflight
                    and config_id not in self._preset_queue_latest):
                loaded = [str(n) for n in queue if isinstance(n, str)]
                self._preset_queues[config_id] = loaded
                self._preset_queue_confirmed[config_id] = list(loaded)
            elif (config_id not in self._preset_queue_confirmed
                  and config_id not in self._preset_queue_inflight
                  and config_id not in self._preset_queue_latest):
                loaded = list(self._preset_queues.get(config_id) or [])
                self._preset_queue_confirmed[config_id] = list(loaded)
            saved = self._preset_queues.get(config_id, [])
            rows = self._tasks_from_config(data, alerts=alerts)
            page = self.preset_detail
            if self._detail_cid == config_id:
                page.load_tasks(rows)
                page.set_preset_queue(saved)
                page.set_alerts(alerts)
            if card is not None:
                card.task_count = len(saved)
                runtime_info = snap.get("preset_progress") if isinstance(
                    snap.get("preset_progress"), dict) else None
                if self._detail_cid == config_id and snap.get("running"):
                    running_entries = snap.get("preset_queue")
                    page.set_preset_runtime(
                        running_entries if isinstance(running_entries, list) else [],
                        runtime_info, True)
                elif card.state not in ("running", "starting", "stopping"):
                    card.progress = f"共 {len(saved)} 个任务" if saved else "共 0 个任务"
                self.home.update_card(card)
            return
        if not snap.get("tasks"):
            rows = self._tasks_from_config(data, alerts=alerts)
            if self._detail_cid == config_id:
                self.detail.load_tasks(rows)
                self.detail.set_alerts(alerts)
            if card is not None:
                total = len(rows)
                enabled = sum(1 for r in rows if r.enabled)
                card.progress = f"{enabled}/{total}" if total else ""
                self.home.update_card(card)
        elif self._detail_cid == config_id:
            # 已经有快照：配置到位后要用"快照 + 配置分组"重建一次，
            # 否则任务树会停在"任务(39)"那个塌掉的分组上
            self.detail.load_tasks(self._tasks_from_snapshot(snap, config_id))
            self.detail.set_alerts(alerts)

    def _sync_open_config_pages(self, config_id: str, data: dict) -> None:
        """M-28：后台配置详情到达时同步已打开的该配置设置页（不覆盖未保存编辑）。"""
        card = next((c for c in self._all_cards if c.id == config_id), None)
        if card is not None and "load_state" in data:
            state = str(data.get("load_state") or "ok")
            card.load_state = state
            card.load_error = str(data.get("load_error") or "")
            if state.lower() == "invalid":
                card.state = "error"
                card.failed_label = "配置损坏（只读）"
                self.home.update_card(card)
        reason = str((card.load_error if card is not None else "")
                     or data.get("load_error") or "")
        invalid = (str(data.get("load_state") or "").lower() == "invalid"
                   or bool(card is not None and getattr(card, "is_invalid", False)))
        for page in (self.account_detail, self.preset_detail):
            if getattr(page, "card", None) is None or page.card.id != config_id:
                continue
            if "load_state" in data or card is not None:
                page.set_config_invalid(invalid, reason)
            cfg_page = getattr(page, "_config_page", None)
            if cfg_page is None or cfg_page.config_id != config_id:
                continue
            if cfg_page.changes():
                cfg_page.hint.setText("后台配置已更新，当前有未保存修改；请点击「重新载入」查看最新配置")
            else:
                cfg_page.apply_loaded(data)

    @staticmethod
    def _next_run(tasks: list) -> str:
        """卡片用：只显示 ``HH:MM``（卡片空间小）。"""
        values = sorted(str(t.get("next_execute") or "") for t in tasks
                        if t.get("next_execute"))
        if not values:
            return ""
        raw = values[0]
        return raw.split(" ")[-1][:5] if " " in raw else raw[:5]

    @staticmethod
    def _next_execute(tasks: list) -> str:
        """任务队列用：``MM-DD HH:MM``。

        队列列宽只有 292px，``YYYY-MM-DD HH:MM:SS`` 必然被省略成 "…"（截图里就是这样），
        年份对"下次什么时候跑"没有信息量，所以去掉年份与秒。
        """
        values = sorted(str(t.get("next_execute") or "") for t in tasks
                        if t.get("next_execute"))
        if not values:
            return ""
        raw = values[0]                       # "2026-12-06 05:01:00"
        return raw[5:16] if len(raw) >= 16 else raw

    @staticmethod
    def _parse_task_time(raw) -> datetime | None:
        """解析快照里的 ``YYYY-MM-DD HH:MM:SS``；空/非法返回 None（排序最后）。"""
        if not raw:
            return None
        try:
            return datetime.strptime(str(raw), "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            return None

    def _tasks_from_snapshot(self, snap: dict, config_id: str = "") -> list:
        """快照 → 任务队列行。

        **分组必须从配置里取**：``TaskStateStore.sync_task_state()`` 只写
        status/priority/base_priority/activated/next_execute，**没有 group**。
        旧实现用 ``task.get("group") or "任务"``，于是快照一到所有任务都掉进"任务"，
        任务树塌成单个节点「任务(39)」（用户反馈第 4 条）。
        """
        from ui.widgets.task_list import TaskRow

        tasks = snap.get("tasks") or []
        alerts = [a for a in (snap.get("alerts") or []) if isinstance(a, dict)] \
            if isinstance(snap.get("alerts"), list) else self._alerts.get(config_id, [])
        failed_map = {str(a.get("task_name") or ""): a for a in alerts
                      if str(a.get("scope") or "") == "task"
                      and is_active_failure(a)}
        status_map = {0: "running", 1: "ready", 2: "waiting", 3: "failed",
                      4: "disabled"}
        cfg_tasks = self._config_tasks.get(config_id) or {}
        rows: list[TaskRow] = []
        for task in tasks:
            name = str(task.get("name") or "")
            raw_status = str(task.get("status_name") or "").strip().lower()
            status = raw_status or status_map.get(task.get("status"), "waiting")
            if status not in ("running", "ready", "waiting", "failed", "disabled"):
                status = status_map.get(task.get("status"), "waiting")
            # M-24：快照任务状态优先于历史失败条幅；仅活跃条幅/真实失败升级 failed。
            snapshot_failed = (status == "failed"
                               or (not raw_status and bool(task.get("failed"))))
            alert = failed_map.get(name)
            active_failed = bool(snapshot_failed or alert is not None)
            enabled = bool(task.get("activated", True))
            if not enabled:
                status = "disabled"
            elif active_failed:
                status = "failed"
            # 分组优先级：配置里的「类型」→ 快照自带的 group → 兜底"任务"
            cfg_type = (cfg_tasks.get(name) or {}).get("类型")
            group = (self.TASK_GROUP.get(cfg_type)
                     or str(task.get("group") or "")
                     or "任务")
            failure_label = str((alert or {}).get("label") or "")
            if not failure_label and snapshot_failed:
                failure_label = str(task.get("failure_label") or "失败")
            failure_reason = str((alert or {}).get("reason") or "")
            if not failure_reason and snapshot_failed:
                failure_reason = str(task.get("failure_reason") or "")
            rows.append(TaskRow(
                name=name,
                group=group,
                priority=int(task.get("base_priority") if task.get("base_priority") is not None
                             else task.get("priority") or 0),
                status=status,
                next_run=self._next_execute([task]) or "—",
                enabled=enabled,
                next_execute_at=self._parse_task_time(task.get("next_execute")),
                create_time_at=self._parse_task_time(task.get("create_time")),
                failed=bool(active_failed),
                failure_label=failure_label,
                failure_reason=failure_reason,
            ))
        return rows

    @staticmethod
    def _format_run_finished_waiting(waiting: dict) -> str:
        """把全局结束等待原因翻成用户能看懂的短句。

        ``*`` 是协调器内部占位（状态变化中），不能原样展示给用户。
        """
        if not waiting:
            return ""
        status_labels = {
            "running": "运行中", "starting": "启动中", "stopping": "停止中",
            "stopped": "已停止", "error": "错误", "created": "未启动",
        }
        parts = []
        for key, value in waiting.items():
            if key == "*":
                parts.append(str(value or "状态变化中，等待下一次检查"))
            else:
                label = status_labels.get(str(value), str(value or ""))
                parts.append(f"{key}（{label}）" if label else str(key))
        return "，等待：" + "、".join(parts)

    def _apply_snapshot(self, snap: dict) -> None:
        cid = str(snap.get("config_id") or "")
        if not cid:
            return
        self._snapshots[cid] = snap
        # 运行结束自动关闭程序：全局协调器写 global_exit_requested，前端负责真正退出。
        # 先处理全局字段，再判断卡片是否存在（删除配置后的尾帧也不能吞掉退出请求）。
        global_exit = str(snap.get("global_exit_requested") or "")
        if global_exit:
            self._maybe_exit_requested("全局", global_exit)
        run_finished = snap.get("run_finished") or {}
        rf_state = str(run_finished.get("state") or "")
        if rf_state and rf_state != "idle":
            waiting = run_finished.get("waiting") or {}
            detail = self._format_run_finished_waiting(waiting)
            labels = {
                "waiting": "等待全部配置结束",
                "ready": "全部配置已结束，准备执行全局动作",
                "executing": "正在执行全局结束动作",
                "done": "全局结束动作已完成",
                "failed": "全局结束动作失败",
            }
            text = (f"{cid}：{labels.get(rf_state, '全局结束：' + rf_state)}"
                    f"{detail}")
            # 快照是高频推送：同一状态只写一条日志，避免用户看到重复刷屏。
            if text != self._last_run_finished_text:
                self._last_run_finished_text = text
                self._status(text)
        else:
            self._last_run_finished_text = ""
        card = next((c for c in self._all_cards if c.id == cid), None)
        if card is None:
            return
        tasks = snap.get("tasks") or []
        alerts = [a for a in (snap.get("alerts") or []) if isinstance(a, dict)] \
            if isinstance(snap.get("alerts"), list) else self._alerts.get(cid, [])
        # 先保存并展示失败条幅/标签（停止后快照无 tasks 时也保留）
        self._apply_alerts(cid, alerts, update_card=False)
        all_failed_map = {str(a.get("task_name") or ""): a for a in alerts
                          if str(a.get("scope") or "") == "task"}
        # 历史持久化条幅（active=False）只展示，不把该任务算作本轮已关闭；
        # 缺 active 字段按 true 兼容旧快照/旧测试。
        failed_map = {name: alert for name, alert in all_failed_map.items()
                      if is_active_failure(alert)}
        failed = set(failed_map.keys())
        failed |= {str(t.get("name") or "") for t in tasks
                   if t.get("failed") or str(t.get("status_name") or "") == "failed"}
        enabled = [t for t in tasks
                   if t.get("activated", True) and t.get("name") not in failed
                   and str(t.get("status_name") or "") != "disabled"]
        is_preset = card.kind == "preset"
        running = bool(snap.get("running"))
        starting = bool(snap.get("starting"))
        stopping = bool(snap.get("stopping"))
        status_name = str(snap.get("status") or "")
        start_error = str(snap.get("start_error") or "")
        stop_error = str(snap.get("stop_error") or "")
        generic_error = str(snap.get("error") or "")

        # ---- 恢复状态（状态机）→ 状态栏/提示 ----
        recovery = snap.get("recovery") or {}
        rec_state = str(recovery.get("state") or "")
        rec_detail = str(recovery.get("detail") or "")
        rec_labels = {
            "probing": "恢复中：检查设备",
            "escaping": "恢复中：尝试脱困",
            "game_restarting": "恢复中：重启游戏",
            "wait_game_foreground": "恢复中：等待游戏前台",
            "wait_game_scene": "恢复中：等待可操作画面",
            "click_login": "恢复中：点击开始游戏",
            "waiting_control": "恢复中：等待输入通道自愈",
            "control_ready": "恢复中：输入通道已恢复",
            "emulator_stopping": "恢复中：关闭模拟器",
            "wait_emulator_exit": "恢复中：等待模拟器退出",
            "emulator_starting": "恢复中：启动模拟器",
            "wait_emulator_process": "恢复中：等待模拟器进程",
            "wait_emulator_boot": "恢复中：等待模拟器启动完成",
            "emulator_rebooting": "恢复中：重启模拟器",
            "reconnecting_device": "恢复中：重连截图/控制",
            "wait_device_ready": "恢复中：等待设备就绪",
            "starting_game": "恢复中：拉起游戏",
            "ready": "恢复完成",
            "failed": "恢复失败",
            "cancelled": "恢复已取消",
        }
        if rec_state not in ("", "idle"):
            label = rec_labels.get(rec_state, f"恢复中：{rec_state}")
            self._status(f"{cid}：{label}" + (f" —— {rec_detail}" if rec_detail else ""))
            if rec_state == "failed" and rec_detail:
                key = f"recovery:{rec_detail}"
                if self._ui_get(cid, "notified_error", "") != key:
                    self._store.ui_state(cid).notified_error = key
                    self.toast(f"{cid} 恢复失败：{rec_detail}", "error", 8000)

        # ---- 生命周期 → 卡片状态（优先用后端 SchedulerStatus 枚举）----
        if starting or status_name == "starting":
            card.state = "starting"
        elif stopping or status_name == "stopping":
            card.state = "stopping"
            # 停止阶段的消息用于告知用户正在收尾；由 _status 内部去重，
            # 不会随快照频率重复。启动阶段不再由 UI 写日志（后端 set_phase 已记录），
            # 避免出现 "Config_1：等待可操作画面" + 后端同名日志的双份。
            self._status(f"{cid}：{snap.get('stop_message') or '正在停止调度器…'}")
        elif status_name == "error" or start_error or stop_error or generic_error:
            # 失败优先于 running：后端若因历史 bug 残留 running=True，也不能把
            # 启动/运行失败显示成“空闲/执行中”（2026-12-10 现场）。
            card.state = "error"
        elif running:
            card.state = "running"
        elif failed_map:
            card.state = "error"
        elif self._ui_get(cid, "was_running", False):
            # 用户口径：暂停 = 未运行 = "未启动"，不再单独一个"已暂停"灰态
            card.state = "idle"
        else:
            card.state = "idle"

        if running:
            self._ui_set(cid, "was_running", True)
        if not running and not stopping:
            # 停止后回到默认封面（不留最后一帧）
            card.cover = None
        self._notify_lifecycle(cid, start_error or generic_error, stop_error)
        if not starting and not stopping:
            # 生命周期收敛：停掉兜底轮询，并给一次成功提示（只提示一次）
            if self._ui_get(cid, "lifecycle_polls") is not None:
                self._ui_set(cid, "lifecycle_polls", None)
                if not start_error and not stop_error:
                    self.toast(f"{cid}：{'已启动' if running else '已停止'}",
                               "success" if running else "info")

        # 一键启动最后一环（前端发起调度器启动）：仅在调度器真正运行/失败或
        # 生命周期轮询收敛后恢复“一键启动”按钮，启动中保持“停止一键启动”。
        if (self._ui_get(cid, "launch_chain_active", False)
                and self._ui_get(cid, "launch_phase", "") == "done"
                and self._ui_get(cid, "launch_waiting_scheduler", False)
                and not self._ui_get(cid, "launch_stopping", False)
                and not starting and not stopping):
            if card.state == "running":
                self._finish_launch_active(cid)
                self._status(f"{cid}：一键启动完成")
            elif card.state == "error":
                self._finish_launch_active(cid)
            elif (card.state == "idle"
                  and self._ui_get(cid, "lifecycle_polls", None) is None):
                self._finish_launch_active(cid)

        # M-24：历史持久化条幅只进横幅；卡片失败统计/状态仅按本轮活跃失败。
        card.failed_count = len(failed_map)
        card.failed_label = str(next(iter(failed_map.values()), {}).get("label") or "") \
            if failed_map else ""
        entries = snap.get("preset_queue") if isinstance(snap.get("preset_queue"), list) else None
        preset_progress = snap.get("preset_progress") if isinstance(
            snap.get("preset_progress"), dict) else {}
        saved_queue = list(self._preset_queues.get(cid) or [])
        if is_preset:
            # 预设卡片进度/任务数：任务数放在进度里；不显示下次执行时间
            if running and entries:
                total = int(preset_progress.get("total") or len(entries))
                processed = int(preset_progress.get("processed") or sum(
                    1 for e in entries if str(e.get("status") or "") in
                    ("done", "failed", "skipped")))
                card.task_count = total
                card.progress = f"{processed}/{total}" if total else "共 0 个任务"
                running_entry = next((e for e in entries
                                      if str(e.get("status") or "") == "running"), None)
                card.current_task = str(running_entry.get("name") or "") \
                    if running_entry else ""
            else:
                total = len(saved_queue)
                card.task_count = total
                card.progress = f"共 {total} 个任务" if total else "共 0 个任务"
                if not running:
                    card.current_task = ""
                elif card.current_task:
                    card.current_task = ""
            card.next_run = ""
        else:
            if tasks:
                # 只有真的拿到任务快照才覆盖进度/下次执行；否则保留"配置详情"算出的值
                # （调度器没启动时 status 快照里没有 tasks，不能把列表清空）
                card.progress = f"{len(enabled)}/{len(tasks)}"
                card.next_run = self._next_run(enabled)
                # 运行中显示"正在执行 xxx"（用户反馈：运行时的"下次执行"没有参考价值）
                running_task = next((str(t.get("name") or "") for t in tasks
                                     if t.get("status") == 0), "")
                card.current_task = running_task if running else ""
            elif not running:
                card.current_task = ""
        self.home.update_card(card)
        if self._detail_cid == cid:
            page = self.detail
            page.set_card(card)
            if is_preset:
                rows = self._preset_rows(cid, alerts)
                if not rows and tasks:
                    rows = self._tasks_from_snapshot(snap, cid)
                if rows:
                    page.update_tasks(rows)
                page.set_alerts(alerts)
                page.set_preset_queue(saved_queue)
                if running or entries is not None:
                    page.set_preset_runtime(entries or [], preset_progress, bool(running))
                else:
                    page.set_preset_runtime(None, None, False)
            else:
                if tasks:
                    page.update_tasks(self._tasks_from_snapshot(snap, cid))
                    page.set_alerts(alerts)
                elif not running:
                    # 调度器停止/启动失败时快照没有 tasks；详情页仍应显示配置里的
                    # 任务清单（用户反馈：启动失败后进详情队列变成空的），并保留失败标记。
                    cfg_rows = self._tasks_from_config(
                        {"tasks": self._config_tasks.get(cid) or {}}, alerts=alerts)
                    if cfg_rows:
                        page.update_tasks(cfg_rows)
                        page.set_alerts(alerts)
        # 预设停止/重连后轻量校准队列与失败条幅（不拉整份配置）
        if is_preset:
            was_running = bool(self._ui_get(cid, "preset_was_running", False))
            if running:
                self._ui_set(cid, "preset_was_running", True)
            elif was_running:
                self._ui_set(cid, "preset_was_running", False)
                if self._http is not None:
                    self._http.get(f"/api/configs/{cid}/preset-queue")
                    self._http.get(f"/api/scheduler/task-failures/{cid}")
        self._refresh_thumbs()
        self._sync_video_subs()      # 运行/停止会改变该订阅哪些配置的画面

    def _notify_lifecycle(self, cid: str, start_error: str, stop_error: str) -> None:
        """启动/停止失败只提示一次（同一个错误不重复弹）。"""
        for error, label in ((start_error, "启动失败"), (stop_error, "停止异常")):
            if not error:
                continue
            key = f"{label}:{error}"
            if self._ui_get(cid, "notified_error", "") == key:
                continue
            self._store.ui_state(cid).notified_error = key
            self.toast(f"{cid} {label}：{error}", "error", 6000)
            self._status(f"{cid}：{label} —— {error}")

    def _refresh_thumbs(self) -> None:
        if self._thumbs is None:
            return
        # 小档不显示预览：停止卡片墙缩略图请求，节省带宽/CPU；详情页不受影响
        if getattr(self, "home", None) is not None and not self.home.preview_enabled:
            self._thumbs.set_ids([])
            return
        # 已经在走 WS 实时画面的卡片不再走 HTTP 轮询（避免同一帧抓两遍）
        streaming = set(self._ws.video_subs) if self._ws is not None else set()
        # 只轮询 running：starting 期间调度器还没交出 device，缩略图接口只能 503；
        # 继续轮询只会刷错误日志，等真正 running 后再开始取图。
        self._thumbs.set_ids([c.id for c in self._all_cards
                              if c.state == "running"
                              and c.id not in streaming])

    # ---- 实时画面（WS 推帧，10~15fps）----
    def _video_wanted(self) -> dict:
        """当前应该订阅的配置与 fps。

        二级页：只看一个配置 → 15fps（更清晰、更大）；
        卡片墙：所有运行中的卡片 → 10fps（够顺滑，又不会把截图接口打满）。
        窗口不可见/最小化时不订阅（用户看不见的画面没必要抓）。
        """
        if not self.isVisible() or self.isMinimized():
            return {}
        if self._detail_cid:
            card = next((c for c in self._all_cards if c.id == self._detail_cid), None)
            # starting 不订阅：后端 _capture 要求 running；提前订阅会连续失败退避。
            if card is not None and card.state == "running":
                return {self._detail_cid: 15}
            return {}
        # 卡片墙小档无预览：不订阅卡片墙的实时画面（详情页上面仍正常 15fps）
        if getattr(self, "home", None) is not None and not self.home.preview_enabled:
            return {}
        wanted = {}
        for card in self._all_cards:
            if card.state == "running":
                wanted[card.id] = 10
        return wanted

    def _sync_video_subs(self) -> None:
        """把订阅集合对齐到当前页面（切页/状态变化/窗口显示时调用）。"""
        if self._ws is None:
            return
        self._ws.sync_video(self._video_wanted())
        # 订阅一变就重算轮询集合：已在推帧的卡片立刻停掉 HTTP 轮询，
        # 否则在飞的旧响应会把新帧覆盖回去（表现为"画面闪回一帧"）
        self._refresh_thumbs()

    def _on_video_frame(self, config_id: str, data: bytes, seq: int = 0) -> None:
        """收到实时画面帧：直接换卡片封面（delegate 自绘，重绘代价很小）。

        ``seq`` 单调：比已应用过的更旧的帧直接丢弃——WS 推帧与 HTTP 缩略图
        交错到达时，旧帧会把新帧盖掉，用户看到的就是"闪回一帧又继续"。
        """
        if not data:
            return
        if seq:
            last = self._ui_get(config_id, "frame_seq", 0)
            if seq <= last:
                return
            self._store.ui_state(config_id).frame_seq = seq
        pixmap = QPixmap()
        if not pixmap.loadFromData(data, "JPEG"):
            return
        card = next((c for c in self._all_cards if c.id == config_id), None)
        if card is not None:
            card.cover = pixmap
            self.home.update_card(card)
        if self._detail_cid == config_id:
            self.detail.set_preview(pixmap)

    def _on_thumb(self, config_id: str, data: bytes) -> None:
        if self._ws is not None and config_id in self._ws.video_subs:
            # 该配置已在推实时画面：迟到的 HTTP 旧帧必须丢掉（闪回的另一个来源）
            return
        card = next((c for c in self._all_cards if c.id == config_id), None)
        if card is None:
            return
        pix = QPixmap()
        if not pix.loadFromData(data):
            return
        card.cover = pix
        self.home.update_card(card)

    # ---- 一键启动链（后台跑，前端轮询）----
    def _launch_poll(self, config_id: str, attempt: int) -> None:
        """轮询一键启动状态；**到了终态就停**（否则会一直打接口）。

        历史 bug：``done`` 之后仍每 800ms 轮询一次，而每次 ``done`` 都会再发一次
        ``/scheduler/start`` → 后端返回 409（"正在启动或已在运行"），日志里刷出
        几十条 409。
        """
        if self._http is None:
            return
        if self._ui_get(config_id, "launch_phase", "") in self._LAUNCH_TERMINAL_PHASES:
            return
        if attempt > 90:
            self._status(f"{config_id}：一键启动超时")
            self._finish_launch_active(config_id, phase="timeout")
            return
        self._http.get(f"/api/device/{config_id}/launch-chain/status")
        QTimer.singleShot(800, lambda: self._launch_poll(config_id, attempt + 1))

    @staticmethod
    def _launch_run_id(state: dict) -> float | None:
        """后端 launch-chain 的 started_at 作为本轮请求代次（旧回执防串）。"""
        if not isinstance(state, dict) or "started_at" not in state:
            return None
        try:
            value = float(state.get("started_at") or 0.0)
        except (TypeError, ValueError):
            return None
        return value if value > 0.0 else None

    def _prepare_launch_attempt(self, config_id: str) -> None:
        """开始新一轮 launch-chain：保留上一轮代次，先忽略旧终态直到新代次出现。"""
        cid = str(config_id or "")
        self._ui_set(cid, "launch_phase", "")
        self._ui_set(cid, "launch_await_new", True)
        self._ui_set(cid, "launch_chain_active", True)
        self._ui_set(cid, "launch_stopping", False)
        self._ui_set(cid, "launch_waiting_scheduler", False)

    def _finish_launch_active(self, config_id: str, *, phase: str | None = None) -> None:
        """结束整轮一键启动占用：菜单按钮恢复“一键启动”，停止中状态清除。"""
        cid = str(config_id or "")
        if phase is not None:
            self._ui_set(cid, "launch_phase", phase)
        self._ui_set(cid, "launch_chain_active", False)
        self._ui_set(cid, "launch_stopping", False)
        self._ui_set(cid, "launch_waiting_scheduler", False)
        self._ui_set(cid, "launch_await_new", False)

    def _stop_launch_chain(self, config_id: str) -> None:
        """点击“停止一键启动”：按当前阶段让后端取消并反向关调度器、模拟器。"""
        if self._http is None:
            self._status(f"{config_id}：演示模式，不连后端")
            return
        if not self._launch_busy(config_id):
            self._finish_launch_active(config_id)
            self._status(f"{config_id}：当前没有进行中的一键启动")
            return
        if bool(self._ui_get(config_id, "launch_stopping", False)):
            self._status(f"{config_id}：正在停止一键启动…")
            return
        self._ui_set(config_id, "launch_stopping", True)
        self._status(f"{config_id}：正在停止一键启动（先停调度器，再关模拟器）…")
        self._http.post(f"/api/device/{config_id}/launch-chain/stop", timeout=60.0)

    def _on_launch_stopped(self, config_id: str, data: dict) -> None:
        cid = str(config_id or "")
        if not any(c.id == cid for c in self._all_cards):
            return
        if data.get("stopping"):
            self._ui_set(cid, "launch_stopping", True)
            return
        if not data.get("ok", False):
            self._ui_set(cid, "launch_stopping", False)
            message = str(data.get("message") or "停止一键启动失败")
            self._status(f"{cid}：{message}")
            self.toast(message, "error", 6000)
            return
        state = data.get("state") if isinstance(data.get("state"), dict) else {}
        phase = str((state or {}).get("phase") or "cancelled")
        self._finish_launch_active(cid, phase=phase)
        message = str(data.get("message") or "已停止一键启动")
        self._status(f"{cid}：{message}")
        self.toast(f"{cid}：{message}", "info", 4000)
        self._request_state(cid)

    def _on_launch_submit(self, config_id: str, data: dict) -> None:
        """处理 POST /api/device/{cid}/launch-chain 的受理/拒绝响应。"""
        cid = str(config_id or "")
        if not any(c.id == cid for c in self._all_cards):
            return
        if data.get("rejected") or data.get("ok") is False:
            self._ui_set(cid, "launch_await_new", False)
            message = str(data.get("message") or "后端未受理一键启动")
            self._finish_launch_active(cid, phase="error")
            self._status(f"{cid}：一键启动失败 —— {message}")
            self.toast(f"一键启动失败：{message}", "error", 6000)
            return
        state = data.get("state")
        if data.get("already_running") and isinstance(state, dict) and state:
            # 后端明确该配置已有活动启动链（例如 UI 状态丢失后重试）：直接接续其状态
            self._ui_set(cid, "launch_await_new", False)
            self._ui_set(cid, "launch_chain_active", True)
            self._on_launch_status(cid, state)
            return
        if data.get("accepted") and isinstance(state, dict) and state:
            self._on_launch_status(cid, state)

    def _on_launch_status(self, config_id: str, state: dict) -> None:
        cid = str(config_id or "")
        if not any(c.id == cid for c in self._all_cards):
            return
        run_id = self._launch_run_id(state)
        await_new = bool(self._ui_get(cid, "launch_await_new", False))
        baseline = float(self._ui_get(cid, "launch_started_at", 0.0) or 0.0)
        if (run_id is not None and baseline > 0.0
                and (run_id < baseline
                     or (await_new and run_id <= baseline))):
            # POST 尚未被后端处理时 GET 可能先读到上一轮 done/error；
            # 已受理新代次后，在途的旧代次响应也按 started_at 丢弃。
            return
        if await_new:
            self._ui_set(cid, "launch_await_new", False)
        if run_id is not None:
            self._ui_set(cid, "launch_started_at", run_id)
        phase = str(state.get("phase") or "idle")
        message = str(state.get("message") or "")
        if (self._ui_get(cid, "launch_stopping", False)
                and phase in ("done", "error", "cancelled", "timeout")):
            # 停止请求在飞：由 /launch-chain/stop 成功回执统一恢复按钮，
            # 防止 worker 提前写终态让“停止一键启动”过早变回“一键启动”。
            return
        previous = self._ui_get(config_id, "launch_phase", "")
        if phase != previous:
            self._status(f"{config_id}：{message}" if message else f"{config_id}：{phase}")
        self._store.ui_state(config_id).launch_phase = phase
        if phase in ("starting", "emulator", "adb", "game"):
            self._ui_set(cid, "launch_chain_active", True)
            self._ui_set(cid, "launch_waiting_scheduler", False)
        # 终态只处理**一次**：轮询是 800ms 一次，之前在飞的响应会各触发一遍，
        # 于是 done 之后反复 POST /scheduler/start（日志里那串"设置 控制模式"就是它）。
        if phase in ("done", "error", "cancelled", "timeout") and previous == phase:
            return
        if phase == "done":
            self.detail.set_connection(True)
            snap = self._snapshots.get(config_id) or {}
            if snap.get("running"):
                self._finish_launch_active(config_id)
                self._status(f"{config_id}：一键启动完成")
                return          # 已经在跑，不要再发 start（这正是 409 的来源）
            if self._http is not None:
                # 一键启动的最后一步：起调度器（前端编排，后端保持单一职责）
                self._ui_set(cid, "launch_waiting_scheduler", True)
                self._http.post(f"/api/scheduler/start/{config_id}")
                self._status(f"{config_id}：一键启动完成，已请求启动调度器")
                self._begin_lifecycle(config_id, "start", "正在启动调度器…")
            else:
                self._finish_launch_active(config_id)
        elif phase == "error":
            self._finish_launch_active(config_id)
            self._status(f"{config_id}：一键启动失败 —— {message}")
            self.toast(f"一键启动失败：{message}", "error", 6000)
        elif phase == "cancelled":
            self._finish_launch_active(config_id)
            self._status(f"{config_id}：{message or '已停止一键启动'}")
        elif phase == "timeout":
            self._finish_launch_active(config_id)

    # ---- 配置增删改 ----
    def _card_name(self, config_id: str) -> str:
        card = next((c for c in self._all_cards if c.id == config_id), None)
        return card.name if card is not None else config_id

    def _on_new_config(self) -> None:
        """新建账号配置 / 任务预设（按当前 tab 决定 config_type）。"""
        if self._http is None:
            self._status("演示模式：不新建配置")
            return
        config_type = "持久" if self.tabs.current == "account" else "临时"
        name, ok = confirm_dialog.ask_text(
            self, f"新建{config_type}配置", "配置名称（用户名）：")
        if not (ok and name.strip()):
            return
        self._http.post("/api/configs/",
                        {"username": name.strip(), "config_type": config_type})
        self._status(f"已提交新建：{name.strip()}（{config_type}）")

    def _rename_config(self, config_id: str) -> None:
        if self._http is None:
            return
        name, ok = confirm_dialog.ask_text(
            self, "重命名", "新的配置名：", text=self._card_name(config_id))
        if ok and name.strip():
            # 接口是 UpdateConfigRequest{key, value}，不是 {username}
            self._http.put(f"/api/configs/{config_id}/rename",
                           {"key": "用户名", "value": name.strip()})

    def _delete_config(self, config_id: str) -> None:
        if self._http is None:
            return
        if confirm_dialog.confirm(
                self, "删除配置",
                f"确定删除「{self._card_name(config_id)}」（{config_id}）？该操作不可撤销。",
                confirm_text="删除", cancel_text="取消", destructive=True):
            self._http.delete(f"/api/configs/{config_id}")

    # ---- 详情页动作 ----
    def _set_config_invalid_pages(self, config_id: str, invalid: bool,
                                  reason: str = "") -> None:
        for page in (self.account_detail, self.preset_detail):
            if getattr(page, "card", None) is not None and page.card.id == config_id:
                page.set_config_invalid(invalid, reason)
                cfg_page = getattr(page, "_config_page", None)
                if cfg_page is not None and cfg_page.config_id == config_id:
                    cfg_page.set_load_state("invalid" if invalid else "ok", reason)

    def _confirm_reset_corrupt_config(self, config_id: str) -> None:
        """H-06：仅 INVALID 时可用；统一确认（默认取消）后调用重置 API。"""
        cid = str(config_id or "")
        card = next((c for c in self._all_cards if c.id == cid), None)
        if card is None or not getattr(card, "is_invalid", False):
            self._status(f"{cid}：配置并非损坏（INVALID）状态，无需重置")
            return
        if self._http is None:
            self._status("演示模式：不连接后端")
            return
        reason = str(getattr(card, "load_error", "") or "配置文件损坏")
        if not confirm_dialog.confirm(
                self, "重置损坏配置",
                f"配置「{card.name}」（{cid}）当前为 INVALID 只读状态。\n"
                f"损坏原因：{reason}\n"
                "重置会先把原损坏文件备份，再生成默认配置；该操作不可撤销，是否继续？",
                confirm_text="重置损坏配置", cancel_text="取消", destructive=True):
            self._status(f"{cid}：已取消重置损坏配置")
            return
        self._request_seq += 1
        seq = self._request_seq
        tag = ("config.reset_corrupt", cid, seq)
        self._reset_pending[seq] = {"config_id": cid, "tag": tag}
        self._status(f"{cid}：正在重置损坏配置…")
        path = f"/api/configs/{cid}/reset-corrupt"
        if self._http_can_tag():
            self._http.post(path, {"confirm": True}, tag=tag)
        else:
            self._http.post(path, {"confirm": True})

    def _finish_reset_corrupt(self, tag=None, data=None, error: str = "",
                              fallback_cid: str = "") -> None:
        rec = None
        if isinstance(tag, tuple) and len(tag) >= 3 and tag[0] == "config.reset_corrupt":
            rec = self._reset_pending.pop(tag[2], None)
            if rec is None:
                return
        elif fallback_cid:
            matches = [(seq, item) for seq, item in self._reset_pending.items()
                       if item.get("config_id") == str(fallback_cid)]
            if matches:
                seq, rec = matches[-1]
                self._reset_pending.pop(seq, None)
            else:
                rec = {"config_id": str(fallback_cid)}
        if rec is None:
            return
        cid = str(rec.get("config_id") or "")
        result = data if isinstance(data, dict) else {}
        reason = str(error or result.get("detail") or result.get("message")
                     or result.get("reason") or "后端未确认重置成功")
        if error or not result.get("ok"):
            self.toast(f"{cid}：重置损坏配置失败：{reason}", "error", 8000)
            self._status(f"{cid}：重置损坏配置失败（配置保持 INVALID/只读）：{reason}")
            self._set_config_invalid_pages(cid, True, reason)
            return
        # 成功：清掉该 id 全部旧临时态（同 ID 新建不再继承），更新卡片/详情并刷新。
        self._prune_config_state(removed={cid}, close_detail=False)
        old = next((c for c in self._all_cards if c.id == cid), None)
        summary = result.get("config") if isinstance(result.get("config"), dict) else None
        card = None
        if summary:
            card = self._card_from_summary(summary)
            if card is not None:
                card.load_state = "ok"
                card.load_error = ""
                card.state = "idle"
                card.failed_count = 0
                card.failed_label = ""
                if old is not None:
                    card.cover = old.cover
                    for index, existing in enumerate(self._all_cards):
                        if existing.id == cid:
                            self._all_cards[index] = card
                            break
                else:
                    self._all_cards.append(card)
        if card is None:
            card = old
            if card is not None:
                card.load_state = "ok"
                card.load_error = ""
                card.state = "idle"
                card.failed_count = 0
                card.failed_label = ""
        if card is not None:
            self.home.update_card(card)
            if self._detail_cid == cid and self.detail.card is not None:
                self.detail.set_card(card)
        self._set_config_invalid_pages(cid, False, "")
        if self._http is not None:
            self._http.get(f"/api/configs/{cid}")
            self._request_state(cid)
        self.toast(f"{cid}：损坏配置已重置并重新载入", "success")
        self._status(f"{cid}：损坏配置已重置，已刷新配置详情/队列/卡片")

    def _on_execute_task(self, config_id: str, task_name: str) -> None:
        if self._http is None:
            self._status(f"演示模式：立即执行 {task_name}")
            return
        self._request_seq += 1
        seq = self._request_seq
        tag = ("task.execute", str(config_id), str(task_name), seq)
        self._execute_pending[seq] = {
            "config_id": str(config_id), "task": str(task_name), "tag": tag}
        self._status(f"{config_id}：正在请求立即执行 {task_name}…")
        self.toast(f"{config_id}：请求立即执行 {task_name}…", "info")
        path = (f"/api/scheduler/tasks/{config_id}/{task_name}/execute?force=true")
        if self._http_can_tag():
            self._http.post(path, tag=tag)
        else:
            self._http.post(path)

    def _finish_execute_task(self, tag=None, data=None, error: str = "",
                             fallback_key: tuple[str, str] | None = None) -> None:
        rec = None
        if isinstance(tag, tuple) and len(tag) >= 4 and tag[0] == "task.execute":
            cid_tag, task_tag, seq_tag = str(tag[1]), str(tag[2]), int(tag[3])
            if any(int(seq) > seq_tag
                   and item.get("config_id") == cid_tag
                   and item.get("task") == task_tag
                   for seq, item in self._execute_pending.items()):
                self._execute_pending.pop(seq_tag, None)
                return
            rec = self._execute_pending.pop(seq_tag, None)
            if rec is None:
                return                       # 旧/重复回执
        elif fallback_key is not None:
            cid, task = fallback_key
            matches = [(seq, item) for seq, item in self._execute_pending.items()
                       if item.get("config_id") == str(cid)
                       and item.get("task") == str(task)]
            if matches:
                seq, rec = matches[-1]
                self._execute_pending.pop(seq, None)
            else:
                rec = {"config_id": str(cid), "task": str(task)}
        if rec is None:
            return
        cid = str(rec.get("config_id") or "")
        task = str(rec.get("task") or "")
        result = data if isinstance(data, dict) else {}
        if error:
            self.toast(f"{cid}：立即执行 {task} 失败：{error}", "error", 6000)
            self._status(f"{cid}：立即执行 {task} 失败：{error}")
            return
        if result.get("ok") is True:
            self.toast(f"{cid}：已开始立即执行 {task}", "success")
            self._status(f"{cid}：已开始立即执行 {task}")
            self._request_state(cid)
            return
        reason = str(result.get("reason") or result.get("message")
                     or result.get("detail") or "请求被拒绝")
        self.toast(f"{cid}：立即执行 {task} 失败：{reason}", "error", 6000)
        self._status(f"{cid}：立即执行 {task} 失败：{reason}")

    def _on_toggle_task(self, config_id: str, task_name: str, enabled: bool) -> None:
        if self._http is None:
            if self.demo:
                self.account_detail.apply_task_toggle(task_name, enabled, clear_failure=enabled)
            else:
                self.account_detail.apply_task_toggle(task_name, None)
                self._notify_config(config_id, f"{task_name} 启用状态保存失败：未连接后端",
                                    "error", 6000)
            return
        # 同一任务只允许一个在途写入，连续拨动时只保留最后的意图。
        key = (config_id, task_name)
        if key in self._toggle_pending:
            self._toggle_pending[key]["latest"] = enabled
            return
        self._request_seq += 1
        tag = ("task.toggle", config_id, task_name, self._request_seq)
        flag = "true" if enabled else "false"
        path = f"/api/scheduler/tasks/{config_id}/{task_name}/activation?state={flag}"
        self._toggle_pending[key] = {
            "tag": tag, "path": path, "sent": enabled, "latest": enabled}
        self._status(f"{config_id}：正在保存 {task_name} 的启用状态…")
        if self._http_can_tag():
            self._http.put(path, tag=tag)
        else:
            self._http.put(path)

    def _untagged_task_toggle(self, path: str, data=None, error: str = "") -> None:
        # HttpClient 先发普通信号再发带票据信号，真实客户端只处理后者。
        if self._http_can_tag():
            return
        for rec in self._toggle_pending.values():
            if rec["path"] == path:
                self._finish_task_toggle(rec["tag"], data, error)
                return

    def _finish_task_toggle(self, tag: tuple, data=None, error: str = "") -> None:
        _, cid, task, seq = tag
        key = (cid, task)
        rec = self._toggle_pending.get(key)
        if rec is None or rec["tag"] != tag:
            return  # 重复回执或配置已删除/重置
        self._toggle_pending.pop(key)
        self._toggle_refresh.pop(cid, None)
        result = data if isinstance(data, dict) else {}
        current = getattr(self.account_detail.card, "id", None) == cid
        if error or result.get("ok") is not True:
            if current:
                self.account_detail.apply_task_toggle(task, None)
            reason = (error or result.get("detail") or result.get("message")
                      or result.get("reason") or "后端未确认保存")
            self._notify_config(cid, f"{task} 启用状态保存失败：{reason}", "error", 6000)
            if self._http is not None:
                self._toggle_refresh[cid] = str(seq)
                self._http.get(f"/api/configs/{cid}?toggle_refresh={seq}")
                self._http.get(f"/api/scheduler/tasks/{cid}?toggle_refresh={seq}")
                self._http.get(f"/api/scheduler/task-failures/{cid}?toggle_refresh={seq}")
            return

        enabled = rec["sent"]
        saved = self._config_tasks.get(cid, {}).get(task)
        if saved is not None:
            saved["是否启用"] = enabled
        snap = self._snapshots.get(cid) or {}
        for item in snap.get("tasks") or []:
            if item.get("name") == task:
                item["activated"] = enabled
        # 有调度器时可能要等运行线程退出才能清错，以后端快照为准。
        clear = enabled and result.get("synced") is False
        if clear:
            remaining = [a for a in self._alerts.get(cid, [])
                         if not (a.get("scope") == "task" and a.get("task_name") == task)]
            snap["alerts"] = remaining
            self._apply_alerts(cid, remaining)
        pending = rec["latest"] != enabled
        if current:
            self.account_detail.apply_task_toggle(task, enabled, clear_failure=clear,
                                                  pending=pending)
        if pending:
            self._on_toggle_task(cid, task, rec["latest"])
            return
        self._status(f"{cid}：已{'启用' if enabled else '禁用'} {task}")

    # ---- 弹窗：更新 / 任务参数 / 启动引导 / 截图超限 ----
    def _open_update_dialog(self, initial_check: dict | None = None) -> None:
        if self._http is None:
            self._status("演示模式：不连后端")
            return
        from ui.dialogs.update_v18 import UpdateDialogV18

        kwargs = {"parent": self}
        if initial_check is not None:
            kwargs["initial_check"] = initial_check
        UpdateDialogV18(self._http, self._current_version, **kwargs).exec()

    def _open_task_params(self, config_id: str, task_name: str = "") -> None:
        """任务配置：执行参数 + 任务介绍（入口在左侧任务树，点任务即可）。"""
        if self._http is None:
            return
        task_name = task_name or self.detail.current_task_name() or ""
        if not task_name:
            self._status("请先在任务树里点一个任务")
            return
        # GET /api/configs/default-tasks 返回的就是 {任务名: 任务字典}（外面没有 "任务" 包一层）
        schema_map = self._task_schema
        if isinstance(schema_map.get("任务"), dict):
            schema_map = schema_map["任务"]
        task_schema = (schema_map or {}).get(task_name) or {}
        schema = task_schema.get("执行参数") or {}
        intro = str(task_schema.get("描述") or "")
        current = ((self._config_tasks.get(config_id) or {}).get(task_name) or {}).get("执行参数") or {}
        # 任务参数页与"配置设置页"同一套版式，叠加在队列+日志区域（不再是弹窗）
        self.detail.show_task_page(task_name, schema, current, intro)

    def _on_task_config_requested(self, task_name: str) -> None:
        """任务树里点任务 → 打开该任务的配置（介绍 + 执行参数）。"""
        self._open_task_params(self._detail_cid, task_name)

    def _open_config_page(self, config_id: str) -> None:
        """二级页 ⚙：把配置设置页叠加到"队列+日志"区域上（左侧任务树保持可见）。"""
        if self._http is None:
            return
        data = self._config_detail.get(config_id) or {}
        if not data:
            self._status("配置还没加载完，稍等一下再点")
            return
        card = next((c for c in self._all_cards if c.id == config_id), None)
        enriched = dict(data)
        if card is not None:
            enriched.setdefault("load_state", getattr(card, "load_state", "ok"))
            enriched.setdefault("load_error", getattr(card, "load_error", ""))
            if getattr(card, "is_invalid", False):
                enriched["load_state"] = "invalid"
                enriched["load_error"] = str(getattr(card, "load_error", "") or "")
        self.detail.show_config_page(enriched, self._http)

    def _on_detail_field_changed(self, key: str, value) -> None:
        """日志面板上的开关（调试模式 / 保存截图）——切换即写盘。

        值随信号一起到达（`field_changed(str, object)`），不再事后从 detail 里捞，
        否则连拨两个开关时会串线（写完 A 的键、写 A 的值给 B）。

        **不再回读整份配置**：`GET /configs/{id}` 是 1~2MB 的 JSON，跟着每次拨开关
        跑一遍会让"点了半天才有反应"（用户反馈）。这里本地改缓存，失败时再回滚。

        开「调试模式」前要过一次**风险确认**（默认取消，见 `docs/v18-日志优化计划.md` §3.2）。
        """
        if self._http is None or not self._detail_cid:
            return
        cid = self._detail_cid
        payload = 1 if value else 0
        fields = (self._config_detail.get(cid) or {}).get("setting_dics")
        if key == "调试模式" and payload:
            from ui.dialogs import confirm as confirm_dialog

            if not confirm_dialog.confirm_debug_mode(self):
                # 用户取消：把开关拨回去，别写盘
                if isinstance(fields, dict):
                    fields[key] = 0
                self.detail.set_toggles(
                    False,
                    str((fields or {}).get("保存截图")).strip().lower() in ("1", "true"),
                )
                self._status(f"{cid}：已取消开启调试模式")
                return
        if isinstance(fields, dict):
            fields[key] = payload
        self._pending_setting_key = key
        self._http.put(f"/api/configs/{cid}/setting", {"key": key, "value": payload})
        self._status(f"{cid}：{key} 已{'开启' if payload else '关闭'}")
        self.toast(f"{key} 已{'开启' if payload else '关闭'}", "success")

    def _on_setting_failed(self, path: str, err: str) -> bool:
        """设置写盘失败 → 回滚界面上的开关（返回 True 表示已处理）。"""
        if not path.split("?")[0].endswith("/setting"):
            return False
        key = self._pending_setting_key
        if key and self._detail_cid:
            fields = (self._config_detail.get(self._detail_cid) or {}).get("setting_dics")
            if isinstance(fields, dict):
                # 回滚成"反向值"（界面刚被用户拨过一次）
                fields[key] = 1 - int(fields.get(key) or 0)
                self.detail.set_toggles(
                    str(fields.get("调试模式")).strip().lower() in ("1", "true"),
                    str(fields.get("保存截图")).strip().lower() in ("1", "true"))
        self.toast(f"{key or '设置'} 保存失败：{err}", "error", 6000)
        return True

    def _on_config_changed(self, config_id: str) -> None:
        """配置页保存成功 → 回读配置，让任务树/卡片同步。"""
        if self._http is None:
            return
        self._http.get(f"/api/configs/{config_id}")
        self._status(f"{config_id}：配置已更新")

    def _on_task_params_saved(self, config_id: str, task_name: str, items: list) -> None:
        """任务参数页保存 → 逐个 PUT 参数（接口要求 {key, value}）。"""
        self._save_task_params(config_id, task_name, items)

    def _save_task_params(self, config_id: str, task_name: str, items: list) -> None:
        if self._http is None:
            return
        for param, value in items:
            self._http.put(f"/api/configs/{config_id}/task/{task_name}/param/{param}",
                           {"key": param, "value": value})
        self._status(f"{config_id}：已保存 {task_name} 的 {len(items)} 项参数")
        # 回读配置，让详情页/卡片上的参数与新值一致
        QTimer.singleShot(600, lambda: self._http.get(f"/api/configs/{config_id}"))

    def _maybe_show_startup_notice(self, settings: dict) -> None:
        """启动引导：只在 `启动提示 = True` 时弹一次。"""
        if self._startup_shown:
            return
        if getattr(self, "_tray_enabled", False):
            # 任务计划唤醒的托盘启动不弹启动引导
            self._startup_shown = True
            return
        value = str((settings.get("助手设置") or {}).get("启动提示") or "").strip().lower()
        if value not in ("true", "1", "yes", "on"):
            return
        self._startup_shown = True
        from ui.dialogs.startup_notice import StartupNoticeDialog

        dialog = StartupNoticeDialog(self)
        dialog.dont_remind_changed.connect(self._on_startup_dont_remind)
        dialog.open_log_requested.connect(self._open_log_dir)
        dialog.exec()

    def _on_startup_dont_remind(self, checked: bool) -> None:
        if not checked or self._http is None:
            return
        self._http.put("/api/settings/",
                       {"section": "助手设置", "key": "启动提示", "value": "False"})
        self._status("已关闭启动提示（设置 → 启动提示）")

    def _open_schedule_dialog(self, config_id: str) -> None:
        """预约启动（Todo B1）：到点由后端跑一键启动链。"""
        if self._http is None:
            self._status("演示模式：预约启动需要后端")
            return
        card = next((c for c in self._all_cards if c.id == config_id), None)
        name = card.name if card is not None else ""
        from ui.dialogs.schedule import ScheduleStartDialog

        dialog = ScheduleStartDialog(self._http, config_id, name, self)
        dialog.exec()

    def _open_feedback_dialog(self, config_id: str = "") -> None:
        """生成反馈包（统一待办 U1）：没后端/没配置时退回"打开日志目录"。"""
        config_id = config_id or self._detail_cid
        if self._http is None or not config_id:
            self._open_log_dir(config_id)
            return
        from ui.dialogs.feedback import FeedbackDialog

        data = next((c for c in self._all_cards if c.id == config_id), None)
        username = data.name if data is not None else ""
        dialog = FeedbackDialog(self._http, config_id, username, self)
        dialog.exec()

    def _open_log_package_dialog(self, config_id: str) -> None:
        """卡片右键「日志打包…」：单配置日志打包窗口（用户 2026-12-09 反馈 4）。"""
        if self._http is None:
            self._open_log_dir(config_id)
            return
        from ui.dialogs.feedback import FeedbackDialog

        data = next((c for c in self._all_cards if c.id == config_id), None)
        username = data.name if data is not None else ""
        dialog = FeedbackDialog(self._http, config_id, username, self, mode="log")
        dialog.exec()

    def _open_log_dir(self, config_id: str = "") -> None:
        if self._http is None:
            return
        suffix = f"?config_id={config_id}" if config_id else ""
        self._http.get(f"/api/utils/open-log-dir{suffix}")
        self._status("正在打开日志目录…")

    def _on_screenshot_limit(self, payload: dict) -> None:
        """WS ``screenshot_limit``：每个配置每次运行只弹一次，多余的排队。"""
        config_id = str(payload.get("config_id") or "")
        if config_id and not any(c.id == config_id for c in self._all_cards):
            return
        if config_id and self._ui_get(config_id, "limit_shown", False):
            return
        if config_id:
            self._ui_set(config_id, "limit_shown", True)
        self._limit_queue.append(payload)
        self._show_next_limit()

    def _show_next_limit(self) -> None:
        if self._limit_dialog is not None or not self._limit_queue:
            return
        from ui.dialogs.limit_notice import ScreenshotLimitDialog

        payload = self._limit_queue.pop(0)
        config_id = str(payload.get("config_id") or "")
        label = self._card_name(config_id) if config_id else ""
        dialog = ScreenshotLimitDialog(payload, label, len(self._limit_queue), self)
        dialog.disable_requested.connect(self._disable_screenshot_switch)
        dialog.finished.connect(self._on_limit_closed)
        self._limit_dialog = dialog
        self._limit_dialog_config = config_id
        dialog.exec()

    def _on_limit_closed(self, _code: int = 0) -> None:
        self._limit_dialog = None
        self._limit_dialog_config = ""
        QTimer.singleShot(0, self._show_next_limit)

    def _disable_screenshot_switch(self, config_id: str) -> None:
        if self._http is None:
            return
        self._http.put(f"/api/configs/{config_id}/setting",
                       {"key": "保存截图", "value": 0})
        self._status(f"{config_id}：已关闭「保存截图」，后续不再自动截图")

    # ---- 通信 ----
    def _on_parsed(self, frame: dict) -> None:
        kind = frame.get("kind")
        if kind == "logs":
            on_detail = self.stack.currentWidget() is self.detail
            for entry in frame.get("entries") or []:
                cid = str(entry.get("config_id") or "")
                level = str(entry.get("level") or "INFO")
                message = str(entry.get("message") or "")
                if not cid:
                    # 无归属 = 主程序日志（首页底部面板），与配置独立日志分开
                    self.main_logs.append(level, message)
                if on_detail and cid and cid == self._detail_cid:
                    self.detail.append_log(level, message)
                if self.sample is not None:
                    self.sample.log_model.append_row(
                        ["—", level, message], max_rows=800)
        elif kind == "message":
            msg = frame.get("message") or {}
            mtype = str(msg.get("type") or "")
            handler = self._ws_handlers.get(mtype)
            if handler is not None:
                handler(msg)
                return
            self._unknown_ws_types[mtype] = self._unknown_ws_types.get(mtype, 0) + 1
            logging.getLogger("UI").debug(
                "忽略未注册的 WS 消息类型 %r（累计 %d 次）",
                mtype, self._unknown_ws_types[mtype])
        else:
            print(f"[ws] 忽略未知帧：{frame.get('type')}")

    def _on_ws_hello(self, msg: dict) -> None:
        self._status(f"已连接后端，协议 v{msg.get('protocol')}")

    def _on_ws_snapshot(self, msg: dict) -> None:
        payload = msg.get("data") or {}
        if isinstance(payload, dict):
            payload.setdefault("config_id", msg.get("config_id") or "")
            self._apply_snapshot(payload)

    def _on_ws_screenshot_limit(self, msg: dict) -> None:
        payload = msg.get("data") or {}
        if not isinstance(payload, dict):
            payload = {}
        payload.setdefault("config_id", msg.get("config_id") or "")
        self._on_screenshot_limit(payload)

    def _on_ws_task_notice(self, msg: dict) -> None:
        payload = msg.get("data") or {}
        if not isinstance(payload, dict):
            payload = {}
        payload.setdefault("config_id", msg.get("config_id") or "")
        self._on_task_notice(payload)

    def _on_task_notice(self, payload: dict) -> None:
        """WS task_notice：warning/stopped 展示横幅，clear 移除旧横幅。"""
        if not isinstance(payload, dict):
            return
        config_id = str(payload.get("config_id") or "")
        key = str(payload.get("key") or "task_notice")
        ident = f"{config_id}:{key}"
        action = str(payload.get("action") or "warning").lower()
        if action == "clear":
            self._task_notices.pop(ident, None)
        else:
            notice = dict(payload)
            notice["id"] = ident
            notice["config_id"] = config_id
            self._task_notices[ident] = notice
        self.task_notice_banner.set_notices(list(self._task_notices.values()))

    def _dismiss_task_notice(self, ident: str) -> None:
        self._task_notices.pop(str(ident), None)
        self.task_notice_banner.set_notices(list(self._task_notices.values()))

    #: 文案里出现这些词就按 WARNING 记日志（否则 INFO）
    _WARN_WORDS = ("失败", "异常", "错误", "断开", "超时", "无法", "未就绪", "取消")

    def _status(self, text: str) -> None:
        """把"操作状态文案"写进日志，不再占用首页顶部的横条（用户第十四轮）。

        为什么改：那条 QLabel 只会显示**最后一条**消息，生命周期结束后没人清空，
        于是出现"程序已经启动了，它还在等待…"这种过期状态。日志是追加的流水，
        天然没有"残留过期状态"的问题；配置状态由上角标表达。

        路由规则（2026-12-08 用户要求）：
        * 非配置级消息写进主程序日志（底部面板）；
        * 形如 ``Config_1：…`` 的配置级消息**只**写进该配置自己的日志（二级页打开时）；
          但"用户对某配置发起的一键启动/启动模拟器/启动火影"等动作仍算主程序级；
        * 含"失败/异常/超时"等词的按 WARNING 记，便于用日志面板的 W 过滤。
        """
        text = str(text or "").strip()
        if not text:
            return
        level = "WARNING" if any(w in text for w in self._WARN_WORDS) else "INFO"
        ts = time.time()
        config_id = self._status_config_id(text)
        config_level = bool(config_id) and not self._is_main_config_action(text)
        logs = getattr(self, "main_logs", None)
        if not config_level:
            if logs is not None:
                logs.append(level, text, ts)
            else:                               # 构造早期（日志面板还没建好）
                logging.getLogger("Xuan.UI").log(
                    logging.WARNING if level == "WARNING" else logging.INFO, text)
        # 配置级日志：只进该配置的日志面板（二级页打开时），不再写主程序日志。
        # 用户 2026-12-08：主程序日志只记录配置无关操作；调度器启动后的详情、
        # 配置/任务参数修改等属于配置级。少数"用户对某个配置发起的启动动作"
        # （一键启动/启动模拟器/启动火影等）仍作为主程序级操作保留。
        if config_id and getattr(self, "_detail_cid", "") == config_id:
            # WS 快照约每秒推送一次；恢复/启动阶段同一句文案不能每个快照都写一遍。
            if self._last_config_status.get(config_id) == text:
                return
            self._last_config_status[config_id] = text
            detail_logs = getattr(getattr(self, "detail", None), "logs", None)
            if detail_logs is not None:
                detail_logs.append(level, text, ts, config_id=config_id)

    #: 配置级消息里仍算"主程序级操作"的动作（用户发起、跨配置可见的启动动作）
    _MAIN_CONFIG_ACTIONS = ("一键启动", "启动模拟器", "启动火影", "关闭模拟器",
                            "执行一次", "预约启动")

    def _is_main_config_action(self, text: str) -> bool:
        """``Config_1：一键启动…`` 这类用户发起动作仍进主程序日志。"""
        _prefix, sep, rest = str(text or "").partition("：")
        if not sep:
            return False
        rest = rest.strip()
        return any(rest.startswith(label) for label in self._MAIN_CONFIG_ACTIONS)

    def _status_config_id(self, text: str) -> str:
        """``Config_1：xxx`` → ``Config_1``（只认真实存在的配置 id，避免误判）。"""
        prefix, sep, _rest = text.partition("：")
        if not sep:
            return ""
        prefix = prefix.strip()
        if not prefix:
            return ""
        known = {c.id for c in getattr(self, "_all_cards", []) or []}
        if prefix in known:
            return prefix
        return prefix if prefix.startswith("Config_") else ""

    def toast(self, text: str, level: str = "info", timeout: int = 3000) -> None:
        """右下角轻提示（不弹窗、不打断操作）。"""
        manager = getattr(self, "toast_mgr", None)
        if manager is not None:
            manager.show_message(text, level, timeout)

    @staticmethod
    def _config_id_from(path: str) -> str:
        """从 `/api/device/Config_1/save-screenshot` 里取配置 id（没有则空串）。"""
        parts = path.split("?")[0].strip("/").split("/")
        # 按已知路由解析（兼容非 Config_ 前缀的配置 id，例如演示/测试 id）
        for marker in ("configs", "device"):
            if marker in parts:
                idx = parts.index(marker) + 1
                if idx < len(parts) and parts[idx] not in ("", "default-tasks"):
                    return parts[idx]
        for part in parts:
            if part.startswith("Config_"):
                return part
        return ""

    def _notify_config(self, config_id: str, text: str, level: str = "info",
                       timeout: int = 3000) -> None:
        """配置级提示：只在**该配置的二级界面**正开着时才弹 toast。

        用户反馈："截图已保存跑到主界面通知栏了，截图是配置级别的，应该在二级界面里"。
        所以主界面（卡片墙）不做浮层提示，只更新状态栏。
        """
        self._status(f"{config_id}：{text}" if config_id else text)
        if config_id and self._detail_cid == config_id:
            self.toast(text, level, timeout)

    # ---- 焦点/可见性：卡片缩略图的刷新节流（D2 决策）----
    def focusInEvent(self, event) -> None:  # noqa: N802
        if getattr(self, "_thumbs", None) is not None:
            self._thumbs.set_interval(1000)
        super().focusInEvent(event)

    def focusOutEvent(self, event) -> None:  # noqa: N802
        if getattr(self, "_thumbs", None) is not None:
            self._thumbs.set_interval(2000)
        super().focusOutEvent(event)

    def changeEvent(self, event) -> None:  # noqa: N802
        if event.type() == QEvent.Type.WindowStateChange:
            minimized = self.isMinimized()
            if minimized and self._should_minimize_to_tray():
                # 不在状态切换事件里同步 hide（避免嵌套状态变化），下一拍收起；
                # hide 后窗口不可见，缩略图/视频订阅仍由下面按 minimized 停掉
                if not self._minimized_to_tray:
                    self._minimized_to_tray = True
                    QTimer.singleShot(0, self._hide_to_tray)
            elif not minimized:
                self._minimized_to_tray = False
            if getattr(self, "_thumbs", None) is not None:
                self._thumbs.set_enabled(not minimized)
            # 最小化时没人看画面 → 退订，省掉抓帧/编码
            self._sync_video_subs()
        super().changeEvent(event)

    # ---- 系统托盘（默认最小化到托盘；--tray 唤醒启动时隐藏）----
    def _should_minimize_to_tray(self) -> bool:
        """当前是否应把最小化转为隐藏到托盘（托盘已启用且图标存在）。"""
        return bool(getattr(self, "_minimize_to_tray", True)
                    and self._tray_enabled
                    and self._tray_icon is not None)

    def _hide_to_tray(self) -> None:
        """最小化事件后的下一拍真正隐藏主窗口；已恢复则放弃。"""
        if (self._minimized_to_tray and self.isMinimized()
                and self._should_minimize_to_tray()):
            self.hide()

    def setup_tray(self, start_hidden: bool = True, *,
                   close_to_tray: bool = True) -> bool:
        """启用系统托盘；返回是否成功。托盘不可用时由调用方回退显示主窗口。

        ``close_to_tray`` 控制点击窗口关闭按钮是否只收起到托盘：
        任务计划唤醒（--tray）保持 True；普通启动传 False（关闭仍退出）。
        最小化收起由 ``_minimize_to_tray`` 控制，默认开启。
        """
        from PySide6.QtWidgets import QMenu, QSystemTrayIcon

        if not QSystemTrayIcon.isSystemTrayAvailable():
            self._tray_enabled = False
            return False
        if self._tray_icon is not None:
            self._tray_enabled = True
            self._tray_close_on_close = bool(close_to_tray)
            if start_hidden:
                self.hide()
            return True
        icon_path = RESOURCES / "logo.ico"
        tray = QSystemTrayIcon(
            QIcon(str(icon_path)) if icon_path.is_file() else self.windowIcon(),
            self)
        tray.setToolTip("Xuan 火影忍者日常助手")
        menu = QMenu(self)
        show_action = menu.addAction("显示主窗口")
        show_action.triggered.connect(self.show_from_tray)
        exit_action = menu.addAction("退出")
        exit_action.triggered.connect(self._exit_from_tray)
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray_icon = tray
        self._tray_menu = menu
        self._tray_enabled = True
        self._allow_close = False
        self._tray_close_on_close = bool(close_to_tray)
        if start_hidden:
            self.hide()
        return True

    def show_from_tray(self) -> None:
        """从托盘/单实例通知恢复主窗口（含被最小化的情况）。"""
        self._minimized_to_tray = False
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        if getattr(self, "_thumbs", None) is not None:
            self._thumbs.set_enabled(True)
        self._sync_video_subs()
        self.raise_()
        self.activateWindow()

    def _on_tray_activated(self, reason) -> None:
        from PySide6.QtWidgets import QSystemTrayIcon

        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_from_tray()

    def _exit_from_tray(self) -> None:
        """托盘菜单「退出」：真正关闭 UI 并让事件循环结束，launcher 收尾。"""
        from PySide6.QtWidgets import QApplication

        self._allow_close = True
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _maybe_exit_requested(self, config_id: str, reason: str) -> None:
        """全局运行结束：协调器请求退出 → 提示后关窗。

        只处理**第一次**：``exit_requested`` 会随每份快照重复下发，
        不缓存就会连弹好几次提示、反复调 quit。
        """
        if not reason or self._exit_requested_reason == reason:
            return
        self._exit_requested_reason = reason
        self._status(f"{config_id}：运行结束，程序即将退出（{reason}）")
        self.toast(f"运行结束，程序将在 3 秒后退出（{reason}）", "info", 6000)
        # 给用户 3 秒看提示/截图留证，也让日志与设备释放走完
        QTimer.singleShot(3000, self._quit_after_run_finished)

    def _quit_after_run_finished(self) -> None:
        """真正退出：关闭主窗 → launcher 收尾（终止后端、清理 adb）。"""
        from PySide6.QtWidgets import QApplication

        self._allow_close = True
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if getattr(self, "_pending_log_restore", None):
            QTimer.singleShot(0, self._retry_pending_log_restore)

    def _retry_pending_log_restore(self) -> None:
        pending = self._pending_log_restore
        if not pending:
            return
        self._log_restore_attempts = 0
        collapsed, saved_h, persist = pending
        self._apply_log_state(collapsed, saved_height=saved_h,
                              animate=False, persist=persist)

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._tray_enabled and self._tray_close_on_close and not self._allow_close:
            # 托盘模式：点窗口关闭按钮只收起到托盘，软件继续运行处理预约/调度
            event.ignore()
            self.hide()
            return
        if self._ws is not None:
            self._ws.stop()
        if self._tray_icon is not None:
            try:
                self._tray_icon.hide()
            except Exception:
                pass
        super().closeEvent(event)


    # ---- 状态仓访问器（B1：MainWindow 不再自己持有四份缓存）----

    @property
    def _http(self):
        return getattr(self, "_http_obj", None)

    @_http.setter
    def _http(self, value) -> None:
        """给 MainWindow 注入真实/测试 HTTP 时自动接线（兼容测试后置替换）。"""
        self._http_obj = value
        if value is None:
            return
        for name, slot in (
                ("json_ready", self._on_json),
                ("failed", self._on_http_failed),
                ("json_tagged", self._on_json_tagged),
                ("failed_tagged", self._on_http_failed_tagged)):
            sig = getattr(value, name, None)
            connect = getattr(sig, "connect", None)
            if callable(connect):
                try:
                    connect(slot)
                except (TypeError, RuntimeError) as e:
                    logging.getLogger("ui.app").debug(
                        "HTTP 信号接线跳过 %s: %s", name, e)

    def _ui_get(self, config_id, field_name: str, default=None):
        state = self._store.ui_state(str(config_id or ""), create=False)
        if state is None:
            return default
        value = getattr(state, field_name)
        return default if value is None else value

    def _ui_set(self, config_id, field_name: str, value) -> None:
        setattr(self._store.ui_state(str(config_id or "")), field_name, value)

    def _ui_pop(self, config_id, field_name: str, default=None):
        value = self._ui_get(config_id, field_name, default)
        self._ui_set(config_id, field_name, None if default is None else default)
        return value

    @property
    def _all_cards(self):
        return self._store.cards

    @_all_cards.setter
    def _all_cards(self, value):
        self._store.set_cards(value)

    @property
    def _snapshots(self):
        return self._store.snapshots

    @_snapshots.setter
    def _snapshots(self, value):
        self._store.snapshots = value or {}

    @property
    def _config_tasks(self):
        return self._store.config_tasks

    @_config_tasks.setter
    def _config_tasks(self, value):
        self._store.config_tasks = value or {}

    @property
    def _config_detail(self):
        return self._store.config_detail

    @_config_detail.setter
    def _config_detail(self, value):
        self._store.config_detail = value or {}


def build_app(argv: list[str] | None = None):
    """创建 QApplication 并套上主题（供 ``ui/main.py`` 与测试共用）。

    主题由 :mod:`ui.resources.theme_manager` 初始化：默认跟随 Windows，
    手动偏好持久化在用户配置目录；测试/截图可用 ``XUAN_THEME_MODE`` 强制。
    """
    from PySide6.QtWidgets import QApplication

    from ui.resources import theme_manager
    from ui.resources.theme import app_font

    app = QApplication.instance() or QApplication(argv or sys.argv[:1])
    app.setFont(app_font())
    # 任务栏/窗口图标：安装版 launcher 是 GUI 进程，Qt 子进程还需显式设置，
    # 否则 Windows 任务栏显示默认空白图标。
    logo = RESOURCES / "logo.ico"
    if logo.is_file():
        app.setWindowIcon(QIcon(str(logo)))
    theme_manager.init(app)
    return app


__all__ = ["MainWindow", "build_app", "GradientLabel", "TopBar", "ModeTabs",
           "SamplePanel", "QTimer", "QSizePolicy"]
