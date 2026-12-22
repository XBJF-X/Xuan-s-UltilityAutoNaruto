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

from ui.resources.theme import COLORS, DynamicThemeMap, SEMANTIC_RGBA, px

CARD_W = px(240)
COVER_H = px(135)      # 16:9
CARD_H = COVER_H + px(34)  # 封面 + 用户名一行（2026-12-08 用户：去掉多余留白与进度数字）
PAD = px(12)

#: 卡片档位（2026-12-21 用户决策）
#: 大 = 当前档（带预览）；中 = 线性 ×0.75（用户确认）；小 = 无预览的两行紧凑卡。
CARD_MODE_LARGE = "large"
CARD_MODE_MEDIUM = "medium"
CARD_MODE_SMALL = "small"
CARD_MODES = (CARD_MODE_LARGE, CARD_MODE_MEDIUM, CARD_MODE_SMALL)
CARD_MODE_LABELS = {
    CARD_MODE_LARGE: "大",
    CARD_MODE_MEDIUM: "中",
    CARD_MODE_SMALL: "小",
}
MEDIUM_SCALE = 0.75
#: 小档紧凑两行卡（基准像素；随全局 SCALE 缩放）
SMALL_W = px(200)
SMALL_H = px(60)


def normalize_card_mode(mode: str) -> str:
    text = str(mode or "").strip().lower()
    return text if text in CARD_MODES else CARD_MODE_LARGE


@dataclass(frozen=True)
class CardMetrics:
    """单张卡片的布局度量（delegate / CardView 网格共用）。"""

    mode: str
    width: int
    height: int
    cover_h: int
    pad: int
    factor: float
    show_cover: bool


def card_metrics(mode: str = CARD_MODE_LARGE) -> CardMetrics:
    """返回某档位的卡片尺寸/封面高度/内边距。"""
    normalized = normalize_card_mode(mode)
    if normalized == CARD_MODE_MEDIUM:
        return CardMetrics(
            mode=normalized,
            width=max(1, round(CARD_W * MEDIUM_SCALE)),
            height=max(1, round(CARD_H * MEDIUM_SCALE)),
            cover_h=max(1, round(COVER_H * MEDIUM_SCALE)),
            pad=max(1, round(PAD * MEDIUM_SCALE)),
            factor=MEDIUM_SCALE,
            show_cover=True,
        )
    if normalized == CARD_MODE_SMALL:
        return CardMetrics(
            mode=normalized, width=SMALL_W, height=SMALL_H,
            cover_h=0, pad=px(8), factor=0.0, show_cover=False,
        )
    return CardMetrics(
        mode=CARD_MODE_LARGE, width=CARD_W, height=CARD_H,
        cover_h=COVER_H, pad=PAD, factor=1.0, show_cover=True,
    )


def _fpx(value: float, factor: float) -> int:
    """按卡片档位缩放一个基准像素（大档 factor=1 = px()）。"""
    return max(1, int(round(px(value) * float(factor))))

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


_TAG_COLORS = DynamicThemeMap({
    "success": ("@success", "@success_bg"),
    "info": ("@primary", "@primary_bg"),
    "warning": ("@warning", "@warning_bg"),
    "error": ("@danger", "@danger_bg"),
    "idle": ("@text_tertiary", "@surface_alt"),
})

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
    #: H-06：配置损坏（只读）状态与原因（来自 configs 列表 load_state/load_error）
    load_state: str = "ok"
    load_error: str = ""

    @property
    def is_invalid(self) -> bool:
        return str(self.load_state or "").lower() == "invalid"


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


def _failure_text(data: CardData) -> str:
    """失败标签文案（大/中/小档共用同一规则）。"""
    if getattr(data, "is_invalid", False):
        return "损坏·只读"
    if not (data.failed_count > 0 or data.failed_label):
        return ""
    if data.failed_count > 1:
        return f"失败 {data.failed_count}"
    if data.failed_label:
        label = data.failed_label
        return "失败" if len(label) > 6 else f"失败·{label}"
    return "失败"


def _progress_fraction(progress: str):
    """从 ``a/b`` 形式的进度文本解析 0~1 比例；不是该形式返回 ``None``。"""
    if "/" not in (progress or ""):
        return None
    head, _, tail = progress.partition("/")
    try:
        a, b = int(head.strip()), int(tail.split()[0])
    except (TypeError, ValueError, IndexError):
        return None
    if b <= 0:
        return None
    return max(0.0, min(1.0, a / b))


def draw_cover(painter: QPainter, rect: QRect, data: CardData,
               factor: float = 1.0) -> None:
    """画封面区：有实时画面就用它，否则画"一个字 + 渐变"的默认封面。"""
    cover_rect = QRectF(rect)
    path = _cover_path(cover_rect, radius=_fpx(8, factor))
    painter.save()
    painter.setClipPath(path)
    if data.cover is not None and not data.cover.isNull():
        scaled = data.cover.scaled(rect.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                   Qt.TransformationMode.SmoothTransformation)
        painter.drawPixmap(rect.topLeft(), scaled)
        if data.state == "error":
            overlay = QColor(COLORS["danger"])
            overlay.setAlpha(90)
            painter.fillRect(rect, overlay)
    else:
        # 没画面：首字 + 渐变（原来只在 idle 画字，其它状态是一片灰，用户不认可）
        grad, fg = _default_cover_gradient(cover_rect, data.state)
        painter.fillPath(path, QBrush(grad))
        big = QFont(painter.font())
        big.setPixelSize(_fpx(52, factor))
        big.setBold(True)
        painter.setFont(big)
        painter.setPen(QPen(fg))
        painter.drawText(cover_rect, int(Qt.AlignmentFlag.AlignCenter),
                         (data.name or "?")[:1])
    painter.restore()


def _draw_badge(painter: QPainter, rect: QRect, text: str, fg: str,
                factor: float = 1.0) -> None:
    """状态角标：画在封面左上角（半透明深底 + 状态色圆点）。"""
    font = QFont(painter.font())
    font.setPixelSize(_fpx(12, factor))
    font.setBold(False)
    metrics = QFontMetrics(font)
    dot = _fpx(6, factor)
    pad_x = _fpx(8, factor)
    width = int(metrics.horizontalAdvance(text) + _fpx(18, factor) + dot + _fpx(6, factor))
    height = _fpx(20, factor)
    badge = QRectF(rect.left() + pad_x, rect.top() + pad_x, width, height)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(*SEMANTIC_RGBA["scrim_cover"]))
    painter.drawRoundedRect(badge, height / 2, height / 2)
    painter.setBrush(QColor(fg))
    painter.drawEllipse(QRectF(badge.left() + pad_x,
                               badge.center().y() - dot / 2, dot, dot))
    painter.setFont(font)
    painter.setPen(QPen(QColor(COLORS["on_primary"])))
    painter.drawText(badge.adjusted(pad_x + dot + _fpx(4, factor), 0, 0, 0),
                     int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), text)
    painter.restore()


def _draw_compact_badge(painter: QPainter, left: int, top: int, text: str,
                        fg: str, bg: str) -> int:
    """小档状态角标：浅色胶囊 + 状态色圆点 + 正文色文字（无封面也能看清）。"""
    font = QFont(painter.font())
    font.setPixelSize(px(10))
    font.setBold(False)
    metrics = QFontMetrics(font)
    dot = px(5)
    height = px(18)
    width = int(metrics.horizontalAdvance(text) + px(7) * 2 + dot + px(4))
    pill = QRectF(left, top, width, height)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(QPen(QColor(fg), 1))
    painter.setBrush(QColor(bg))
    painter.drawRoundedRect(pill, height / 2, height / 2)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(fg))
    painter.drawEllipse(QRectF(pill.left() + px(7),
                               pill.center().y() - dot / 2, dot, dot))
    painter.setFont(font)
    painter.setPen(QPen(QColor(COLORS["text"])))
    painter.drawText(pill.adjusted(px(7) + dot + px(4), 0, 0, 0),
                     int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), text)
    painter.restore()
    return width


def _draw_compact_failure(painter: QPainter, right: int, top: int, text: str) -> int:
    """小档失败标签（右上角）：返回占用宽度。"""
    if not text:
        return 0
    font = QFont(painter.font())
    font.setPixelSize(px(10))
    font.setBold(True)
    fm = QFontMetrics(font)
    shown = fm.elidedText(text, Qt.TextElideMode.ElideRight, px(86))
    height = px(18)
    width = fm.horizontalAdvance(shown) + px(14)
    rect = QRectF(right - width, top, width, height)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(COLORS["danger"]))
    painter.drawRoundedRect(rect, height / 2, height / 2)
    painter.setFont(font)
    painter.setPen(QPen(QColor(COLORS["on_primary"])))
    painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), shown)
    painter.restore()
    return width


def _draw_small_card(painter: QPainter, rect: QRect, data: CardData,
                     hovered: bool, selected: bool) -> None:
    """小档：无封面、紧凑两行（第一行角标+用户名+失败标签，第二行任务/进度）。"""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    body = QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5)
    painter.setPen(QPen(QColor(COLORS["primary"] if (hovered or selected)
                               else COLORS["border"]),
                        px(2) if selected else 1))
    painter.setBrush(QColor(COLORS["card_bg"]))
    painter.drawRoundedRect(body, px(8), px(8))

    pad_x = px(8)
    pad_y = px(7)
    left = rect.left() + pad_x
    right = rect.right() - pad_x
    top = rect.top() + pad_y

    badge_text, badge_fg, badge_bg = badge_for(data.state, data.current_task)
    badge_w = _draw_compact_badge(painter, left, top, badge_text, badge_fg, badge_bg)

    fail_text = _failure_text(data)
    fail_w = _draw_compact_failure(painter, right, top, fail_text) if fail_text else 0

    name_left = left + badge_w + px(6)
    name_right = right - (fail_w + px(6) if fail_w else 0)
    name_w = max(px(20), name_right - name_left)
    name_font = QFont(painter.font())
    name_font.setPixelSize(px(13))
    name_font.setBold(True)
    name_rect = QRect(name_left, top, name_w, px(18))
    painter.setFont(name_font)
    painter.setPen(QPen(QColor(COLORS["text"])))
    painter.drawText(
        name_rect,
        int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
        QFontMetrics(name_font).elidedText(
            data.name, Qt.TextElideMode.ElideRight, name_rect.width()))

    # ---- 第二行：任务名 / 下次时间 / 预设进度（进度始终保留）----
    line_y = top + px(18) + px(4)
    line_h = px(16)
    progress = card_progress_text(data)
    task_text = str(data.current_task or "").strip()
    # 有任务名：任务在左、预设进度在右；预设无任务时进度直接左对齐（第二行更自然）。
    left_text = task_text or ("" if progress else (
        f"下次 {data.next_run}" if data.next_run else ""))
    progress_w = 0
    if progress:
        pfont = QFont(painter.font())
        pfont.setPixelSize(px(11))
        pm = QFontMetrics(pfont)
        max_progress_w = (
            max(px(32), int((right - left) * 0.48)) if left_text else (right - left))
        shown_progress = pm.elidedText(
            progress, Qt.TextElideMode.ElideRight, max_progress_w)
        progress_w = pm.horizontalAdvance(shown_progress)
        painter.setFont(pfont)
        painter.setPen(QPen(QColor(
            COLORS["danger"] if data.failed_count > 0 else COLORS["text_tertiary"])))
        if left_text:
            progress_rect = QRect(right - progress_w, line_y, progress_w, line_h)
            align = int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        else:
            progress_rect = QRect(left, line_y, progress_w, line_h)
            align = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        painter.drawText(progress_rect, align, shown_progress)
        if not left_text:
            progress_w = 0  # 已左对齐，不再为右侧进度预留空间

    if left_text:
        lfont = QFont(painter.font())
        lfont.setPixelSize(px(11))
        lm = QFontMetrics(lfont)
        avail_text_w = max(px(20), right - left - (
            progress_w + px(6) if progress_w else 0))
        painter.setFont(lfont)
        painter.setPen(QPen(QColor(COLORS["text_secondary"])))
        painter.drawText(
            QRect(left, line_y, avail_text_w, line_h),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            lm.elidedText(left_text, Qt.TextElideMode.ElideRight, avail_text_w))

    frac = _progress_fraction(card_progress_text(data))
    if frac is not None:
        bar_rect = QRect(left, rect.bottom() - px(6), right - left, px(3))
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


def draw_card(painter: QPainter, rect: QRect, data: CardData,
              hovered: bool = False, selected: bool = False,
              mode: str = CARD_MODE_LARGE) -> None:
    """把整张卡片画到 ``rect``（默认大档 ``CARD_W × CARD_H``）。"""
    mode_key = normalize_card_mode(mode)
    if mode_key == CARD_MODE_SMALL:
        _draw_small_card(painter, rect, data, hovered, selected)
        return
    metrics_ = card_metrics(mode_key)
    f = metrics_.factor
    cover_h = metrics_.cover_h
    pad = metrics_.pad
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    # 卡片底 + 边框（悬停/选中时主色描边）
    body = QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5)
    painter.setPen(QPen(QColor(COLORS["primary"] if (hovered or selected)
                               else COLORS["border"]),
                        _fpx(2, f) if selected else 1))
    painter.setBrush(QColor(COLORS["card_bg"]))
    painter.drawRoundedRect(body, _fpx(8, f), _fpx(8, f))

    # 封面
    draw_cover(painter, QRect(rect.left() + 1, rect.top() + 1,
                              rect.width() - 2, cover_h), data, factor=f)

    left = rect.left() + pad
    width = rect.width() - pad * 2
    cover_rect = QRect(rect.left() + 1, rect.top() + 1, rect.width() - 2, cover_h)

    # ---- 封面左上角：状态角标（未启动红 / 执行中黄 / 空闲绿）----
    badge_text, badge_fg, _badge_bg = badge_for(data.state, data.current_task)
    _draw_badge(painter, cover_rect, badge_text, badge_fg, factor=f)

    # ---- 封面下沿居中：正在执行的任务名（只显示任务名，不带前缀）----
    if data.current_task:
        task_font = QFont(painter.font())
        task_font.setPixelSize(_fpx(13, f))
        painter.setFont(task_font)
        qm = QFontMetrics(task_font)
        text = qm.elidedText(data.current_task, Qt.TextElideMode.ElideRight,
                             max(1, cover_rect.width() - _fpx(20, f)))
        text_w = qm.horizontalAdvance(text)
        strip_h = _fpx(22, f)
        strip = QRectF(cover_rect.center().x() - text_w / 2 - _fpx(8, f),
                       cover_rect.bottom() - strip_h - _fpx(6, f),
                       text_w + _fpx(16, f), strip_h)
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(*SEMANTIC_RGBA["scrim_heavy"]))
        painter.drawRoundedRect(strip, strip_h / 2, strip_h / 2)
        painter.setPen(QPen(QColor(COLORS["on_primary"])))
        painter.drawText(strip, int(Qt.AlignmentFlag.AlignCenter), text)
        painter.restore()

    # ---- 失败标签（封面右上角，运行中失败也能看到；不占模式标识）----
    fail_text = _failure_text(data)
    if fail_text:
        fail_font = QFont(painter.font())
        fail_font.setPixelSize(_fpx(11, f))
        fail_font.setBold(True)
        fm = QFontMetrics(fail_font)
        fail_text = fm.elidedText(fail_text, Qt.TextElideMode.ElideRight, _fpx(110, f))
        fw = fm.horizontalAdvance(fail_text) + _fpx(16, f)
        fh = _fpx(20, f)
        fail_rect = QRectF(cover_rect.right() - fw - _fpx(8, f),
                           cover_rect.top() + _fpx(8, f), fw, fh)
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(COLORS["danger"]))
        painter.drawRoundedRect(fail_rect, fh / 2, fh / 2)
        painter.setFont(fail_font)
        painter.setPen(QPen(QColor(COLORS["on_primary"])))
        painter.drawText(fail_rect, int(Qt.AlignmentFlag.AlignCenter), fail_text)
        painter.restore()

    # ---- 底部信息行：用户名 +（仅任务预设卡片显示进度/任务数）----
    row_y = rect.top() + cover_h + _fpx(8, f)
    row_h = _fpx(18, f)
    name_font = QFont(painter.font())
    name_font.setPixelSize(_fpx(15, f))
    name_font.setBold(True)
    progress = card_progress_text(data)
    progress_w = 0
    progress_font = QFont(painter.font())
    progress_font.setPixelSize(_fpx(12, f))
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
    name_w = max(_fpx(30, f), width - (progress_w + _fpx(8, f) if progress_w else 0))
    name_rect = QRect(left, row_y, name_w, row_h)
    painter.drawText(name_rect,
                     int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                     QFontMetrics(name_font).elidedText(
                         data.name, Qt.TextElideMode.ElideRight, name_rect.width()))

    # 执行进度细条（仅进度形如 a/b 时绘制；预设空闲时只有"共 N 个任务"）
    frac = _progress_fraction(shown_progress)
    if frac is not None:
        bar_y = rect.bottom() - _fpx(6, f)
        bar_rect = QRect(left, bar_y, width, _fpx(3, f))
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
