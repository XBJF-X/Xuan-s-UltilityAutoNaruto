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
CARD_H = COVER_H + px(34)  # 封面 + 用户名一行（2026-12-08 用户：去掉多余留白与进度数字）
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
    ("open_log", "日志打包…", "FolderOpenOutlined"),
]

#: 右键菜单（任务预设模式）：按队列执行一次 + 暂停 + 模拟器/火影/一键启动 + 预约
PRESET_ACTIONS = [
    ("start", "执行一次", "PlayArrowOutlined"),
    ("pause", "暂停执行", "PauseOutlined"),
    (None, None, None),
    ("emu_start", "启动模拟器", "RestartAltOutlined"),
    ("emu_stop", "关闭模拟器", "CloseOutlined"),
    ("game_start", "启动火影", "OpenInNewOutlined"),
    ("launch_chain", "一键启动（模拟器+火影+执行预设）", "SystemUpdateOutlined"),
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
    #: 任务数（预设队列总数；放在进度区显示）与失败标签（卡片失败状态/标签）
    task_count: int = 0
    failed_count: int = 0
    failed_label: str = ""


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
        return grad, QColor(COLORS["on_primary"])
    if state == "error":
        grad.setColorAt(0.0, QColor(COLORS["danger"]))
        grad.setColorAt(1.0, QColor(COLORS["danger"]))
        return grad, QColor(COLORS["on_primary"])
    # 未启动 / 停止后：浅色渐变 + 深灰字（用户要的"回默认封面"）
    grad.setColorAt(0.0, QColor(COLORS["cover_idle_start"]))
    grad.setColorAt(1.0, QColor(COLORS["cover_idle_end"]))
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
    painter.setPen(QPen(QColor(COLORS["on_primary"])))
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
        painter.setPen(QPen(QColor(COLORS["on_primary"])))
        painter.drawText(strip, int(Qt.AlignmentFlag.AlignCenter), text)
        painter.restore()

    # ---- 失败标签（封面右上角，运行中失败也能看到；不占模式标识）----
    if data.failed_count > 0 or data.failed_label:
        fail_text = "失败"
        if data.failed_count > 1:
            fail_text = f"失败 {data.failed_count}"
        elif data.failed_label:
            label = data.failed_label
            fail_text = "失败" if len(label) > 6 else f"失败·{label}"
        fail_font = QFont(painter.font())
        fail_font.setPixelSize(px(11))
        fail_font.setBold(True)
        fm = QFontMetrics(fail_font)
        fail_text = fm.elidedText(fail_text, Qt.TextElideMode.ElideRight, px(110))
        fw = fm.horizontalAdvance(fail_text) + px(16)
        fh = px(20)
        fail_rect = QRectF(cover_rect.right() - fw - px(8), cover_rect.top() + px(8), fw, fh)
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(COLORS["danger"]))
        painter.drawRoundedRect(fail_rect, fh / 2, fh / 2)
        painter.setFont(fail_font)
        painter.setPen(QPen(QColor(COLORS["on_primary"])))
        painter.drawText(fail_rect, int(Qt.AlignmentFlag.AlignCenter), fail_text)
        painter.restore()

    # ---- 底部信息行：用户名 +（仅任务预设卡片显示进度/任务数）----
    row_y = rect.top() + COVER_H + px(8)
    row_h = px(18)
    name_font = QFont(painter.font())
    name_font.setPixelSize(px(15))
    name_font.setBold(True)
    progress = card_progress_text(data)
    progress_w = 0
    progress_font = QFont(painter.font())
    progress_font.setPixelSize(px(12))
    progress_font.setBold(False)
    progress_metrics = QFontMetrics(progress_font)
    if progress:
        shown_progress = progress_metrics.elidedText(
            progress, Qt.TextElideMode.ElideRight, int(width * 0.58))
        progress_w = progress_metrics.horizontalAdvance(shown_progress)
        painter.setFont(progress_font)
        painter.setPen(QPen(QColor(COLORS["danger"]
                                   if data.failed_count > 0 else COLORS["text_tertiary"])))
        painter.drawText(
            QRect(left + width - progress_w, row_y, progress_w, row_h),
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            shown_progress)
    else:
        shown_progress = ""

    painter.setFont(name_font)
    painter.setPen(QPen(QColor(COLORS["text"])))
    name_w = max(px(30), width - (progress_w + px(8) if progress_w else 0))
    name_rect = QRect(left, row_y, name_w, row_h)
    painter.drawText(name_rect,
                     int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                     QFontMetrics(name_font).elidedText(
                         data.name, Qt.TextElideMode.ElideRight, name_rect.width()))

    # 执行进度细条（仅进度形如 a/b 时绘制；预设空闲时只有"共 N 个任务"）
    frac = None
    if "/" in shown_progress:
        head, _, tail = shown_progress.partition("/")
        try:
            a, b = int(head.strip()), int(tail.split()[0])
            if b > 0:
                frac = max(0.0, min(1.0, a / b))
        except (TypeError, ValueError):
            frac = None
    if frac is not None:
        bar_y = rect.bottom() - px(6)
        bar_rect = QRect(left, bar_y, width, px(3))
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(COLORS["surface_alt"]))
        painter.drawRoundedRect(QRectF(bar_rect), 1.5, 1.5)
        if frac > 0:
            painter.setBrush(QColor(COLORS["danger"] if data.failed_count > 0
                                    else COLORS["primary"]))
            painter.drawRoundedRect(
                QRectF(bar_rect.left(), bar_rect.top(),
                       max(2.0, bar_rect.width() * frac), bar_rect.height()),
                1.5, 1.5)
        painter.restore()
    painter.restore()


def card_progress_text(data: CardData) -> str:
    """首页卡片右下角进度文本：**仅任务预设卡片**显示。

    账号配置卡片保持原样：不绘制进度条，也不显示「启用任务数/所有任务数」；
    即便 ``CardData.progress`` 仍由状态同步保留，也只在预设卡片上渲染。
    """
    if data.kind != "preset":
        return ""
    progress = str(data.progress or "").strip()
    if not progress and data.task_count > 0:
        progress = f"共 {data.task_count} 个任务"
    return progress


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
        CardData("Preset_1", "每日一条龙", "preset", "idle",
                 "共 12 个任务", "", subtitle="12 个任务", task_count=12),
    ]
