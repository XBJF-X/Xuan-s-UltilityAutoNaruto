# -*- coding: utf-8 -*-
"""首页卡片（多实例总览）：封面 + 名称 + 状态 + 进度，右键菜单。

对应 Todo 的 ``[UI]`` 条目：未启动显示默认封面、运行中显示模拟器实时画面、
右键可控制模拟器/实例、复制/重命名/删除，单击进入详情页。
本模块只管**展示与交互**，不直接发请求（由 ``ui/app.py`` 接到 api 客户端）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QBrush, QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPixmap,
)
from PySide6.QtWidgets import (
    QFrame, QLabel, QMenu, QSizePolicy, QVBoxLayout, QHBoxLayout, QWidget,
)

from ui.resources import icons
from ui.resources.theme import COLORS

CARD_W = 300
CARD_COVER_H = 169  # 16:9

#: 卡片状态 → 角标文字与 tag 颜色
STATE_BADGE = {
    "running": ("● 运行中", "success"),
    "starting": ("◐ 启动中", "info"),
    "paused": ("⏸ 已暂停", "warning"),
    "error": ("● 错误", "error"),
    "idle": ("○ 未启动", "idle"),
}

#: 右键菜单项（账号配置模式）
ACCOUNT_ACTIONS = [
    ("detail", "打开详情", "OpenInNewOutlined"),
    (None, None, None),
    ("start", "启动调度器", "PlayArrowOutlined"),
    ("pause", "暂停调度器", "PauseOutlined"),
    (None, None, None),
    ("emu_start", "启动模拟器", "RestartAltOutlined"),
    ("emu_stop", "关闭模拟器", "CloseOutlined"),
    ("launch_chain", "一键启动（模拟器+火影+调度）", "SystemUpdateOutlined"),
    (None, None, None),
    ("copy", "复制配置", "ContentCopyOutlined"),
    ("rename", "重命名", "EditOutlined"),
    ("delete", "删除", "DeleteOutlined"),
    (None, None, None),
    ("open_log", "打开日志目录", "FolderOpenOutlined"),
]

#: 右键菜单项（任务预设模式）
PRESET_ACTIONS = [
    ("detail", "打开详情", "OpenInNewOutlined"),
    ("run_once", "执行一次", "PlayArrowOutlined"),
    (None, None, None),
    ("copy", "复制预设", "ContentCopyOutlined"),
    ("rename", "重命名", "EditOutlined"),
    ("delete", "删除", "DeleteOutlined"),
]


@dataclass
class CardData:
    """一张卡片要显示的数据（由 snapshot / 配置列表填充）。"""

    id: str
    name: str
    kind: str = "account"           # account | preset
    state: str = "idle"             # idle | running | paused | error | starting
    progress: str = ""              # "6/14"
    next_run: str = ""              # "05:01"
    cover: QPixmap | None = None    # 实时画面；None 时画默认封面
    tags: list[str] = field(default_factory=list)


def _cover_path(rect: QRectF, radius: float = 8.0) -> QPainterPath:
    """封面路径：**只圆上两角**（卡片顶边），下沿与信息区平接。"""
    w, h = rect.width(), rect.height()
    r = min(radius, w / 2, h / 2)
    path = QPainterPath()
    path.moveTo(rect.left(), rect.top() + r)
    path.quadTo(rect.left(), rect.top(), rect.left() + r, rect.top())
    path.lineTo(rect.left() + w - r, rect.top())
    path.quadTo(rect.left() + w, rect.top(), rect.left() + w, rect.top() + r)
    path.lineTo(rect.left() + w, rect.top() + h)
    path.lineTo(rect.left(), rect.top() + h)
    path.closeSubpath()
    return path


def default_cover(size: QSize, state: str, name: str) -> QPixmap:
    """画默认封面（不依赖任何图片资源）：品牌渐变 + 首字 + 状态文案。"""
    pm = QPixmap(size)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    rect = QRectF(0, 0, size.width(), size.height())
    path = _cover_path(rect)
    grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
    if state in ("running", "starting"):
        grad.setColorAt(0.0, QColor(COLORS["primary"]))
        grad.setColorAt(1.0, QColor(COLORS["primary_active"]))
        fg, hint = QColor("#ffffff"), "模拟器实时画面"
    elif state == "paused":
        grad.setColorAt(0.0, QColor("#bfbfbf"))
        grad.setColorAt(1.0, QColor("#8c8c8c"))
        fg, hint = QColor("#ffffff"), "已暂停"
    elif state == "error":
        grad.setColorAt(0.0, QColor(COLORS["danger"]))
        grad.setColorAt(1.0, QColor("#b71c1c"))
        fg, hint = QColor("#ffffff"), "运行出错"
    else:
        grad.setColorAt(0.0, QColor("#f0f1f3"))
        grad.setColorAt(1.0, QColor(COLORS["primary_bg"]))
        fg, hint = QColor(COLORS["text_tertiary"]), "未启动"
    painter.setClipPath(path)
    painter.fillPath(path, QBrush(grad))

    # 首字大字（未启动时更突出）
    if state == "idle":
        font = QFont()
        font.setPixelSize(52)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(fg)
        painter.drawText(rect.adjusted(0, -18, 0, -18), Qt.AlignmentFlag.AlignCenter,
                         (name or "?")[:1])
    # 状态提示
    hint_font = QFont()
    hint_font.setPixelSize(13)
    painter.setFont(hint_font)
    painter.setPen(fg)
    painter.drawText(rect.adjusted(0, 0, 0, -10),
                     Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom, hint)
    painter.end()
    return pm


class ConfigCard(QFrame):
    """单个配置/预设卡片。"""

    clicked = Signal(str)                # config_id
    action = Signal(str, str)            # config_id, action_key

    def __init__(self, data: CardData, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.data = data
        self.setObjectName("Card")
        self.setFixedWidth(CARD_W)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.cover = QLabel()
        self.cover.setObjectName("CardCover")
        self.cover.setFixedSize(CARD_W - 2, CARD_COVER_H)
        # 不打开 setScaledContents：封面已经按 label 尺寸精确缩放过了。
        # 打开它会让 QLabel **每次重绘都重新缩放一次**，在卡片网格/滚动区域里
        # 反复重绘时是实打实的 CPU 与临时像素缓冲开销（M2 实测）。
        root.addWidget(self.cover)

        info = QWidget()
        info_layout = QVBoxLayout(info)
        info_layout.setContentsMargins(12, 10, 12, 12)
        info_layout.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.name_label = QLabel()
        self.name_label.setObjectName("CardName")
        self.badge = QLabel()
        top.addWidget(self.name_label, 1)
        top.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignRight)
        info_layout.addLayout(top)

        self.meta_label = QLabel()
        self.meta_label.setProperty("role", "tertiary")
        info_layout.addWidget(self.meta_label)

        self.progress_label = QLabel()
        self.progress_label.setProperty("role", "secondary")
        info_layout.addWidget(self.progress_label)

        root.addWidget(info)
        self.apply(data)

    # ---- 数据 ----
    def apply(self, data: CardData) -> None:
        self.data = data
        self.name_label.setText(data.name)
        badge_text, badge_tag = STATE_BADGE.get(data.state, STATE_BADGE["idle"])
        self.badge.setText(badge_text)
        self._set_prop(self.badge, "tag", badge_tag)
        self.meta_label.setText(f"{data.id} · {'任务预设' if data.kind == 'preset' else '账号配置'}")
        parts = []
        if data.progress:
            parts.append(f"任务 {data.progress}")
        if data.next_run:
            parts.append(f"下次 {data.next_run}")
        self.progress_label.setText(" · ".join(parts) or "—")
        self.set_cover(data.cover)

    def set_cover(self, pixmap: QPixmap | None) -> None:
        size = QSize(CARD_W - 2, CARD_COVER_H)
        if pixmap is None or pixmap.isNull():
            pixmap = default_cover(size, self.data.state, self.data.name)
        else:
            pixmap = pixmap.scaled(size, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                   Qt.TransformationMode.SmoothTransformation)
            # 暂停/错误时叠一层灰度提示（实时画面本身可能还在推）
            if self.data.state in ("paused", "error"):
                pixmap = _tint(pixmap, self.data.state)
            pixmap = _round_top(pixmap)
        self.cover.setPixmap(pixmap)

    def set_selected(self, selected: bool) -> None:
        self._set_prop(self, "selected", "true" if selected else "false")

    # ---- 交互 ----
    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.data.id)
        super().mouseReleaseEvent(event)

    def _show_menu(self, pos) -> None:
        menu = QMenu(self)
        items = PRESET_ACTIONS if self.data.kind == "preset" else ACCOUNT_ACTIONS
        for key, text, icon_name in items:
            if key is None:
                menu.addSeparator()
                continue
            act = menu.addAction(icons.icon(icon_name or "", COLORS["text_secondary"], 16), text)
            act.triggered.connect(lambda _=False, k=key: self.action.emit(self.data.id, k))
        menu.exec(self.mapToGlobal(pos))

    @staticmethod
    def _set_prop(widget: QWidget, name: str, value: str) -> None:
        widget.setProperty(name, value)
        style = widget.style()
        style.unpolish(widget)
        style.polish(widget)
        widget.update()


def _round_top(pixmap: QPixmap) -> QPixmap:
    """把真实截图裁成"上两角圆角"（与默认封面视觉一致）。"""
    pm = QPixmap(pixmap.size())
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setClipPath(_cover_path(QRectF(0, 0, pm.width(), pm.height())))
    painter.drawPixmap(0, 0, pixmap)
    painter.end()
    return pm


def _tint(pixmap: QPixmap, state: str) -> QPixmap:
    """给已暂停/出错的实时画面叠一层灰/红蒙层。"""
    pm = QPixmap(pixmap.size())
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.drawPixmap(0, 0, pixmap)
    color = QColor(0, 0, 0, 110) if state == "paused" else QColor(229, 57, 53, 90)
    painter.fillRect(pm.rect(), color)
    painter.end()
    return pm


def make_demo_cards() -> list[CardData]:
    """M2 主题样张用的假数据（真实数据在 M3 接 snapshot）。"""
    return [
        CardData("Config_1", "玄不救非", "account", "running", "6/14", "05:01"),
        CardData("Config_2", "雷电2号", "account", "idle", "", ""),
        CardData("Config_3", "小号A", "account", "paused", "3/14", "05:01"),
        CardData("Config_4", "小号B", "account", "error", "", ""),
        CardData("Config_5", "MuMu主号", "account", "starting", "0/14", ""),
        CardData("Preset_1", "每日一条龙", "preset", "idle", "12 个任务", ""),
    ]


def cover_placeholder(color: str = COLORS["primary"]) -> QPointF:
    """占位：给调用方一个"封面中心点"，实时画面缩放时用得上。"""
    return QPointF(CARD_W / 2, CARD_COVER_H / 2)
