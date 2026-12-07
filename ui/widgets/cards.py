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
CARD_H = px(196)       # 封面 + 底部信息行（下沿留白加大，文字不再贴边）
PAD = px(12)

#: 卡片状态 → (角标文字, tag 颜色)
#
# 用户口径（第十轮）：只区分 **未启动 / 执行中 / 空闲**，不再有"已暂停"
# （暂停 = 未运行 = 未启动）。"空闲"= 调度器在跑但当前没有任务在执行。
# 启动/停止的瞬态与错误保留，否则 20 秒的启动过程里用户会以为没点上。
#
# ⚠️ **不要**在角标文字里放 ● ○ ◐ ⏸ 这类符号：Microsoft YaHei UI 没有这些字形，
# Qt 会触发字体回退，实测一次就多占 ~100MB 工作集（docs/ui-qt-full-rewrite-plan.md §10.8）。
# 状态圆点由 draw_card 用 QPainter 画，不需要字形。
STATE_BADGE = {
    "running": ("执行中", "warning"),
    "idle_run": ("空闲", "success"),        # 运行中但没有正在执行的任务
    "stopping": ("停止中", "warning"),
    "starting": ("启动中", "info"),
    "error": ("错误", "error"),
    "idle": ("未启动", "error"),            # 未运行一律红色
}

#: 状态 → 角标文字（"running" 在有当前任务时是"执行中"，没有时是"空闲"）
def badge_for(state: str, current_task: str = "") -> tuple[str, str, str]:
    """取 (角标文字, 前景色, 背景色)。"""
    key = state
    if state == "running" and not current_task:
        key = "idle_run"
    text, tag = STATE_BADGE.get(key, STATE_BADGE["idle"])
    fg, bg = _TAG_COLORS.get(tag, _TAG_COLORS["idle"])
    return text, fg, bg


_TAG_COLORS = {
    "success": (COLORS["success"], COLORS["success_bg"]),
    "info": (COLORS["primary"], COLORS["primary_bg"]),
    "warning": (COLORS["warning"], COLORS["warning_bg"]),
    "error": (COLORS["danger"], COLORS["danger_bg"]),
    "idle": (COLORS["text_tertiary"], COLORS["surface_alt"]),
}

#: 右键菜单（账号配置模式）
# 用户第十二轮：删掉「打开详情」——单击卡片本身就进二级页，菜单里再放一份是冗余。
ACCOUNT_ACTIONS = [
    ("start", "启动调度器", "PlayArrowOutlined"),
    ("pause", "暂停调度器", "PauseOutlined"),
    (None, None, None),
    ("emu_start", "启动模拟器", "RestartAltOutlined"),
    ("emu_stop", "关闭模拟器", "CloseOutlined"),
    ("launch_chain", "一键启动（模拟器+火影+调度）", "SystemUpdateOutlined"),
    ("schedule_start", "预约启动…", "RefreshOutlined"),
    (None, None, None),
    ("copy", "复制配置", "ContentCopyOutlined"),
    ("rename", "重命名", "EditOutlined"),
    ("delete", "删除", "DeleteOutlined"),
    (None, None, None),
    ("open_log", "打开日志目录", "FolderOpenOutlined"),
]

#: 右键菜单（任务预设模式）
PRESET_ACTIONS = [
    ("run_once", "执行一次", "PlayArrowOutlined"),
    ("schedule_start", "预约启动…", "RefreshOutlined"),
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


def _default_cover_gradient(rect: QRectF, state: str) -> tuple[QLinearGradient, QColor]:
    """没有实时画面时的底图：**一个字 + 渐变色背景**（用户口径，不再有灰色"已暂停"）。"""
    grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
    if state in ("running", "starting"):
        grad.setColorAt(0.0, QColor(COLORS["primary"]))
        grad.setColorAt(1.0, QColor(COLORS["primary_active"]))
        return grad, QColor("#ffffff")
    if state == "error":
        grad.setColorAt(0.0, QColor(COLORS["danger"]))
        grad.setColorAt(1.0, QColor("#b71c1c"))
        return grad, QColor("#ffffff")
    # 未启动 / 停止后：浅色渐变 + 深灰字（用户要的"回默认封面"）
    grad.setColorAt(0.0, QColor("#f0f1f3"))
    grad.setColorAt(1.0, QColor(COLORS["primary_bg"]))
    return grad, QColor(COLORS["text_tertiary"])


def draw_cover(painter: QPainter, rect: QRect, data: CardData) -> None:
    """画封面区：有实时画面就用它，否则画"一个字 + 渐变"的默认封面。"""
    cover_rect = QRectF(rect)
    path = _cover_path(cover_rect)
    painter.save()
    painter.setClipPath(path)
    if data.cover is not None and not data.cover.isNull():
        scaled = data.cover.scaled(rect.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                   Qt.TransformationMode.SmoothTransformation)
        painter.drawPixmap(rect.topLeft(), scaled)
        if data.state == "error":
            painter.fillRect(rect, QColor(229, 57, 53, 90))
    else:
        # 没画面：首字 + 渐变（原来只在 idle 画字，其它状态是一片灰，用户不认可）
        grad, fg = _default_cover_gradient(cover_rect, data.state)
        painter.fillPath(path, QBrush(grad))
        big = QFont(painter.font())
        big.setPixelSize(px(52))
        big.setBold(True)
        painter.setFont(big)
        painter.setPen(QPen(fg))
        painter.drawText(cover_rect, int(Qt.AlignmentFlag.AlignCenter),
                         (data.name or "?")[:1])
    painter.restore()


def _draw_badge(painter: QPainter, rect: QRect, text: str, fg: str) -> None:
    """状态角标：画在封面左上角（半透明深底 + 状态色圆点）。"""
    font = QFont(painter.font())
    font.setPixelSize(px(12))
    font.setBold(False)
    metrics = QFontMetrics(font)
    dot = px(6)
    width = int(metrics.horizontalAdvance(text) + px(18) + dot + px(6))
    height = px(20)
    badge = QRectF(rect.left() + px(8), rect.top() + px(8), width, height)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(0, 0, 0, 96))        # 半透明底：画面上也看得清
    painter.drawRoundedRect(badge, height / 2, height / 2)
    painter.setBrush(QColor(fg))
    painter.drawEllipse(QRectF(badge.left() + px(8),
                               badge.center().y() - dot / 2, dot, dot))
    painter.setFont(font)
    painter.setPen(QPen(QColor("#ffffff")))
    painter.drawText(badge.adjusted(px(8) + dot + px(4), 0, 0, 0),
                     int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), text)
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
    cover_rect = QRect(rect.left() + 1, rect.top() + 1, rect.width() - 2, COVER_H)

    # ---- 封面左上角：状态角标（未启动红 / 执行中黄 / 空闲绿）----
    badge_text, badge_fg, _badge_bg = badge_for(data.state, data.current_task)
    _draw_badge(painter, cover_rect, badge_text, badge_fg)

    # ---- 封面下沿居中：正在执行的任务名（只显示任务名，不带前缀）----
    if data.current_task:
        task_font = QFont(painter.font())
        task_font.setPixelSize(px(13))
        painter.setFont(task_font)
        metrics = QFontMetrics(task_font)
        text = metrics.elidedText(data.current_task, Qt.TextElideMode.ElideRight,
                                  cover_rect.width() - px(20))
        text_w = metrics.horizontalAdvance(text)
        strip_h = px(22)
        strip = QRectF(cover_rect.center().x() - text_w / 2 - px(8),
                       cover_rect.bottom() - strip_h - px(6),
                       text_w + px(16), strip_h)
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 120))
        painter.drawRoundedRect(strip, strip_h / 2, strip_h / 2)
        painter.setPen(QPen(QColor("#ffffff")))
        painter.drawText(strip, int(Qt.AlignmentFlag.AlignCenter), text)
        painter.restore()

    # ---- 底部信息行：左 用户名 / 右 启用数·总数（下沿留白加大，不再贴边）----
    row_y = rect.top() + COVER_H + px(12)
    row_h = px(20)
    name_font = QFont(painter.font())
    name_font.setPixelSize(px(15))
    name_font.setBold(True)
    count_font = QFont(painter.font())
    count_font.setPixelSize(px(13))
    count_font.setBold(False)

    count_text = data.progress or ""
    count_w = (QFontMetrics(count_font).horizontalAdvance(count_text) + px(6)
               if count_text else 0)

    painter.setFont(name_font)
    painter.setPen(QPen(QColor(COLORS["text"])))
    name_rect = QRect(left, row_y, max(px(20), width - count_w), row_h)
    painter.drawText(name_rect,
                     int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                     QFontMetrics(name_font).elidedText(
                         data.name, Qt.TextElideMode.ElideRight, name_rect.width()))

    if count_text:
        painter.setFont(count_font)
        painter.setPen(QPen(QColor(COLORS["text_tertiary"])))
        painter.drawText(QRect(left + width - count_w, row_y, count_w, row_h),
                         int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                         count_text)
    painter.restore()


def card_center() -> QPointF:
    return QPointF(CARD_W / 2, COVER_H / 2)


def make_demo_cards() -> list[CardData]:
    """主题样张 / 离线演示用的假数据（三种状态各来一个）。"""
    running = CardData("Config_1", "玄不救非", "account", "running", "6/14", "05:01")
    running.current_task = "追击晓组织"      # 画面下沿居中显示任务名
    idle_run = CardData("Config_2", "雷电2号", "account", "running", "32/39", "05:01")
    return [
        running,
        idle_run,                            # 运行中但没有任务 → 空闲（绿）
        CardData("Config_3", "小号A", "account", "idle", "3/14", "05:01"),
        CardData("Config_4", "小号B", "account", "error", "", ""),
        CardData("Config_5", "MuMu主号", "account", "starting", "0/14", ""),
        CardData("Preset_1", "每日一条龙", "preset", "idle", "", "",
                 subtitle="12 个任务"),
    ]
