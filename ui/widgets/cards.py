# -*- coding: utf-8 -*-
"""卡片数据与绘制（首页多实例卡片墙）。

**为什么是"画出来的卡片"而不是"一行一个 QWidget"**：实测（docs/ui-qt-full-rewrite-plan.md §10.7）
6 张 QWidget 卡片在窗口显示时会多占 ~100MB 工作集，而同样的视觉用
``QListView`` + delegate 绘制只要 74MB / 私有 36MB（−115MB），并且**配置数量再多也不涨**
（视图只画可视的那几个）。

所以本模块只做两件事：
* ``CardData``：一张卡片要显示的纯数据（状态 / 进度 / 下次执行 / 封面 pixmap）；
* ``draw_card()``：把一张卡片画到任意 QPainter 上（delegate 与截图工具共用同一段代码）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import (
    QBrush, QColor, QFont, QFontMetrics, QLinearGradient, QPainter, QPainterPath,
    QPen, QPixmap,
)

from ui.resources.theme import COLORS, px

CARD_W = px(240)
COVER_H = px(135)      # 16:9
CARD_H = px(186)       # 封面 + 信息区（少了 "Config_N·账号配置" 一行）
PAD = px(10)

#: 卡片状态 → (角标文字, tag 颜色)
#
# ⚠️ **不要**在角标文字里放 ● ○ ◐ ⏸ 这类符号：Microsoft YaHei UI 没有这些字形，
# Qt 会触发字体回退，实测一次就多占 ~100MB 工作集（docs/ui-qt-full-rewrite-plan.md §10.8）。
# 状态圆点由 draw_card 用 QPainter 画，不需要字形。
STATE_BADGE = {
    "running": ("运行中", "success"),
    "stopping": ("停止中", "warning"),
    "starting": ("启动中", "info"),
    "paused": ("已暂停", "warning"),
    "error": ("错误", "error"),
    "idle": ("未启动", "idle"),
}

_TAG_COLORS = {
    "success": (COLORS["success"], COLORS["success_bg"]),
    "info": (COLORS["primary"], COLORS["primary_bg"]),
    "warning": (COLORS["warning"], COLORS["warning_bg"]),
    "error": (COLORS["danger"], COLORS["danger_bg"]),
    "idle": (COLORS["text_tertiary"], COLORS["surface_alt"]),
}

#: 右键菜单（账号配置模式）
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

#: 右键菜单（任务预设模式）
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
    """一张卡片要显示的数据（由配置列表 + scheduler.snapshot 填充）。"""

    id: str
    name: str
    kind: str = "account"           # account | preset
    state: str = "idle"             # idle | starting | running | paused | error
    progress: str = ""              # "6/14"
    next_run: str = ""              # "05:01"
    cover: QPixmap | None = None    # 实时缩略图；None 时画默认封面
    subtitle: str = ""              # 额外一行（如"12 个任务"）
    current_task: str = ""          # 正在执行的任务名（运行中优先显示它）
    tags: list[str] = field(default_factory=list)


def _cover_path(rect: QRectF, radius: float = 0.0) -> QPainterPath:
    """封面路径：只圆上两角（卡片顶边），下沿与信息区平接。"""
    radius = radius or px(8)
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


def _default_cover_gradient(rect: QRectF, state: str) -> tuple[QLinearGradient, QColor, str]:
    grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
    if state in ("running", "starting"):
        grad.setColorAt(0.0, QColor(COLORS["primary"]))
        grad.setColorAt(1.0, QColor(COLORS["primary_active"]))
        return grad, QColor("#ffffff"), "模拟器实时画面"
    if state == "paused":
        grad.setColorAt(0.0, QColor("#bfbfbf"))
        grad.setColorAt(1.0, QColor("#8c8c8c"))
        return grad, QColor("#ffffff"), "已暂停"
    if state == "error":
        grad.setColorAt(0.0, QColor(COLORS["danger"]))
        grad.setColorAt(1.0, QColor("#b71c1c"))
        return grad, QColor("#ffffff"), "运行出错"
    grad.setColorAt(0.0, QColor("#f0f1f3"))
    grad.setColorAt(1.0, QColor(COLORS["primary_bg"]))
    return grad, QColor(COLORS["text_tertiary"]), "未启动"


def draw_cover(painter: QPainter, rect: QRect, data: CardData) -> None:
    """画封面区：有实时缩略图就用它，否则画默认渐变封面。"""
    cover_rect = QRectF(rect)
    path = _cover_path(cover_rect)
    painter.save()
    painter.setClipPath(path)
    if data.cover is not None and not data.cover.isNull():
        scaled = data.cover.scaled(rect.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                   Qt.TransformationMode.SmoothTransformation)
        painter.drawPixmap(rect.topLeft(), scaled)
        if data.state in ("paused", "error"):
            painter.fillRect(rect, QColor(0, 0, 0, 110) if data.state == "paused"
                             else QColor(229, 57, 53, 90))
    else:
        grad, fg, hint = _default_cover_gradient(cover_rect, data.state)
        painter.fillPath(path, QBrush(grad))
        if data.state == "idle":
            big = QFont(painter.font())
            big.setPixelSize(px(52))
            big.setBold(True)
            painter.setFont(big)
            painter.setPen(QPen(fg))
            painter.drawText(QRectF(cover_rect).adjusted(0, -px(18), 0, -px(24)),
                             int(Qt.AlignmentFlag.AlignCenter), (data.name or "?")[:1])
        small = QFont(painter.font())
        small.setPixelSize(px(13))
        painter.setFont(small)
        painter.setPen(QPen(fg))
        painter.drawText(QRectF(cover_rect).adjusted(0, 0, 0, -px(12)),
                         int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom),
                         hint)
    painter.restore()


def draw_card(painter: QPainter, rect: QRect, data: CardData,
              hovered: bool = False, selected: bool = False) -> None:
    """把整张卡片画到 ``rect``（尺寸应等于 ``CARD_W × CARD_H``）。"""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    # 卡片底 + 边框（悬停/选中时主色描边）
    body = QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5)
    painter.setPen(QPen(QColor(COLORS["primary"] if (hovered or selected)
                               else COLORS["border"]), px(2) if selected else 1))
    painter.setBrush(QColor(COLORS["card_bg"]))
    painter.drawRoundedRect(body, px(8), px(8))

    # 封面
    draw_cover(painter, QRect(rect.left() + 1, rect.top() + 1,
                              rect.width() - 2, COVER_H), data)

    left = rect.left() + PAD
    width = rect.width() - PAD * 2
    y = rect.top() + COVER_H + px(10)

    # 第一行：名称 + 任务数（正常字重，紧跟右侧）+ 状态角标
    name_font = QFont(painter.font())
    name_font.setPixelSize(px(15))
    name_font.setBold(True)
    painter.setFont(name_font)
    painter.setPen(QPen(QColor(COLORS["text"])))
    badge_text, badge_tag = STATE_BADGE.get(data.state, STATE_BADGE["idle"])
    badge_font = QFont(painter.font())
    badge_font.setPixelSize(px(12))
    dot = px(6)
    badge_width = QFontMetrics(badge_font).horizontalAdvance(badge_text) + px(16) + dot + px(4)

    # 任务数（如 32/39）放名字同行右侧，**正常字重、不换行**
    count_text = data.progress or ""
    count_font = QFont(painter.font())
    count_font.setPixelSize(px(13))
    count_font.setBold(False)
    count_w = (QFontMetrics(count_font).horizontalAdvance(count_text) + px(10)
               if count_text else 0)

    name_rect = QRect(left, y, width - badge_width - px(6) - count_w, px(20))
    metrics = QFontMetrics(name_font)
    painter.drawText(name_rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                     metrics.elidedText(data.name, Qt.TextElideMode.ElideRight,
                                        name_rect.width()))

    if count_text:
        painter.setFont(count_font)
        painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
        painter.drawText(QRect(left + width - badge_width - px(6) - count_w, y,
                               count_w, px(20)),
                         int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                         count_text)

    fg, bg = _TAG_COLORS.get(badge_tag, _TAG_COLORS["idle"])
    badge_rect = QRect(left + width - int(badge_width), y - 1, int(badge_width), px(20))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(bg))
    painter.drawRoundedRect(badge_rect, px(10), px(10))
    # 状态圆点（画出来的，不用字形——见 STATE_BADGE 上的说明）
    painter.setBrush(QColor(fg))
    painter.drawEllipse(QRectF(badge_rect.left() + px(8),
                               badge_rect.center().y() - dot / 2, dot, dot))
    painter.setFont(badge_font)
    painter.setPen(QPen(QColor(fg)))
    painter.drawText(badge_rect.adjusted(dot + px(4), 0, 0, 0),
                     int(Qt.AlignmentFlag.AlignCenter), badge_text)
    y += px(22)

    # 第二行：运行中显示"正在执行 xxx"（用户反馈：运行时的"下次执行"没用），
    # 其它状态显示下次执行（任务数已移到名字同行右侧，不再单独占一行）
    info_font = QFont(painter.font())
    info_font.setPixelSize(px(14))
    painter.setFont(info_font)
    parts = []
    if data.current_task:
        painter.setPen(QPen(QColor(COLORS["primary"])))
        parts.append(f"正在执行 {data.current_task}")
    else:
        painter.setPen(QPen(QColor(COLORS["text_secondary"])))
        if data.next_run:
            parts.append(f"下次 {data.next_run}")
        if not parts and data.subtitle:
            parts.append(data.subtitle)
    if parts:
        text = " · ".join(parts)
        metrics = QFontMetrics(info_font)
        text = metrics.elidedText(text, Qt.TextElideMode.ElideRight, width)
        painter.drawText(QRect(left, y, width, px(18)),
                         int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                         text)
    painter.restore()


def card_center() -> QPointF:
    return QPointF(CARD_W / 2, COVER_H / 2)


def make_demo_cards() -> list[CardData]:
    """主题样张 / 离线演示用的假数据。"""
    running = CardData("Config_1", "玄不救非", "account", "running", "6/14", "05:01")
    running.current_task = "追击晓组织"      # 运行中显示正在执行的任务（不再是"下次执行"）
    return [
        running,
        CardData("Config_2", "雷电2号", "account", "idle", "", ""),
        CardData("Config_3", "小号A", "account", "paused", "3/14", "05:01"),
        CardData("Config_4", "小号B", "account", "error", "", ""),
        CardData("Config_5", "MuMu主号", "account", "starting", "0/14", ""),
        CardData("Preset_1", "每日一条龙", "preset", "idle", "", "",
                 subtitle="12 个任务"),
    ]
