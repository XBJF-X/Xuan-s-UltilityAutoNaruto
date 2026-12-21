# -*- coding: utf-8 -*-
"""首页卡片档位选择器：单容器滑动分段（大 / 中 / 小）。

2026-12-21 用户确认方案 A：
* 一个全圆角胶囊容器，三段等宽；浅蓝滑块（primary_bg + primary 描边）在
  160ms OutCubic 缓动下平移到目标段；
* 仅点击/键盘切换，不启用跨段拖动；
* 保留三枚透明 QPushButton 作为交互子控件（原生点击、焦点、tooltip、
  可访问名称与 QButtonGroup 互斥），父控件自绘容器与滑块——既得到单容器
  滑块观感，也不重写焦点/键盘/测试入口；
* 仍由 MainWindow 负责 changed 信号后的档位切换与隐藏设置持久化。
"""
from __future__ import annotations

from PySide6.QtCore import (
    QEasingCurve, QEvent, QRectF, QSize, Qt, QVariantAnimation, Signal,
)
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QButtonGroup, QHBoxLayout, QPushButton, QSizePolicy, QWidget,
)

from ui.resources import theme
from ui.resources.theme import px
from ui.widgets.cards import (
    CARD_MODE_LABELS, CARD_MODES, CARD_MODE_LARGE, normalize_card_mode,
)

PAD = px(3)
SEGMENT_W = px(38)
HEIGHT = px(27)
WIDTH = SEGMENT_W * 3 + PAD * 2

_TOOLTIPS = {
    "large": "大：当前档（封面 + 用户名/任务名）",
    "medium": "中：带封面，线性缩小 0.75 倍",
    "small": "小：无预览，紧凑两行（角标 + 用户名 + 任务/进度）",
}


class CardSizeSelector(QWidget):
    """单容器滑动分段选择器（方案 A）；自身不读后端。"""

    changed = Signal(str)
    ANIMATION_MS = 160

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CardSizeSelector")
        self._mode = CARD_MODE_LARGE
        self._thumb_pos = float(CARD_MODES.index(self._mode))
        self._anim: QVariantAnimation | None = None
        self._anim_target = -1
        # 键盘焦点环只在“键盘方式聚焦到未选中段”时由父控件自绘圆角描边：
        # 鼠标选中不出现额外蓝色线框（2026-12-21 用户反馈 QSS :focus 方框问题）。
        self._keyboard_focus = False
        self._focused_mode: str | None = None

        self.setFixedSize(WIDTH, HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(PAD, PAD, PAD, PAD)
        layout.setSpacing(0)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: dict[str, QPushButton] = {}
        for mode in CARD_MODES:
            btn = QPushButton(CARD_MODE_LABELS[mode])
            # 透明分段按钮：容器/滑块由父控件 paintEvent 绘制
            btn.setProperty("variant", "segment")
            btn.setCheckable(True)
            btn.setChecked(mode == self._mode)
            # 让按钮填满滑块区域（布局边距 PAD 内 48×26），焦点框与滑块重合
            btn.setSizePolicy(QSizePolicy.Policy.Expanding,
                              QSizePolicy.Policy.Expanding)
            btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(_TOOLTIPS[mode])
            btn.setAccessibleName(f"卡片大小：{CARD_MODE_LABELS[mode]}")
            btn.installEventFilter(self)
            btn.clicked.connect(
                lambda _checked=False, m=mode: self._select(m))
            self._group.addButton(btn)
            layout.addWidget(btn, 1)
            self._buttons[mode] = btn

    # ---- 对外接口（与旧三枚 chip 版本保持一致）----
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        """程序化设置当前档（不发出 changed 信号，不播放滑动动画）。

        用户点击后 MainWindow 会把新的档位回写进来；此时模式已等于目标且
        动画也正朝同一目标滑动，必须直接返回，不能把滑块瞬间吸到终点。
        """
        normalized = normalize_card_mode(mode)
        idx = CARD_MODES.index(normalized)
        btn = self._buttons.get(normalized)
        if normalized == self._mode:
            if btn is not None and not btn.isChecked():
                btn.setChecked(True)
            if self._anim is not None and self._anim_target == idx:
                return
            self._stop_anim()
            self._thumb_pos = float(idx)
            self.update()
            return
        self._stop_anim()
        self._mode = normalized
        if btn is not None:
            btn.setChecked(True)
        self._thumb_pos = float(idx)
        self.update()

    # ---- 状态/测试辅助 ----
    def thumb_position(self) -> float:
        """当前滑块所在位置（0=大，1=中，2=小，动画中为插值）。"""
        return float(self._thumb_pos)

    def thumb_rect(self) -> QRectF:
        """滑块在控件本地坐标下的矩形（供绘制与测试断言）。"""
        return QRectF(
            PAD + float(self._thumb_pos) * SEGMENT_W,
            PAD,
            SEGMENT_W,
            self.height() - PAD * 2,
        )

    def is_animating(self) -> bool:
        return self._anim is not None

    def focus_ring_visible(self) -> bool:
        """是否需要绘制键盘焦点圆角环（选中段本身的滑块描边已足够）。"""
        return bool(self._keyboard_focus and self._focused_mode
                    and self._focused_mode != self._mode)

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(WIDTH, HEIGHT)

    # ---- 交互 ----
    def _select(self, mode: str) -> None:
        """用户选择（点击/键盘）：更新选中态、启动滑块动画并发出 changed。"""
        normalized = normalize_card_mode(mode)
        btn = self._buttons.get(normalized)
        if normalized == self._mode:
            if btn is not None and not btn.isChecked():
                btn.setChecked(True)
            return
        idx = CARD_MODES.index(normalized)
        self._mode = normalized
        if btn is not None:
            btn.setChecked(True)
        self._animate_to(idx)
        self.changed.emit(normalized)

    def _animate_to(self, idx: int) -> None:
        self._stop_anim()
        self._anim_target = idx
        anim = QVariantAnimation(self)
        anim.setDuration(self.ANIMATION_MS)
        anim.setStartValue(float(self._thumb_pos))
        anim.setEndValue(float(idx))
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        def _on_value(value) -> None:
            self._thumb_pos = float(value)
            self.update()

        def _on_finished() -> None:
            if self._anim is not anim:
                return
            self._thumb_pos = float(idx)
            self._anim = None
            self._anim_target = -1
            self.update()

        anim.valueChanged.connect(_on_value)
        anim.finished.connect(_on_finished)
        self._anim = anim
        anim.start()

    def _stop_anim(self) -> None:
        anim = self._anim
        self._anim = None
        self._anim_target = -1
        if anim is not None:
            anim.stop()
            anim.deleteLater()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        """分段按钮上的焦点/鼠标/方向键处理（Tab 与 Space/Enter 用原生）。

        焦点环只对键盘聚焦生效；鼠标点击/选中不显示额外线框（用户反馈的
        QSS ``:focus`` 方形蓝框已移除，改为父控件按需绘制圆角环）。
        """
        if watched in self._buttons.values():
            etype = event.type()
            if etype == QEvent.Type.FocusIn:
                self._focused_mode = next(
                    (m for m, b in self._buttons.items() if b is watched), None)
                self._keyboard_focus = event.reason() in (
                    Qt.FocusReason.TabFocusReason,
                    Qt.FocusReason.BacktabFocusReason,
                    Qt.FocusReason.ShortcutFocusReason,
                )
                self.update()
            elif etype == QEvent.Type.FocusOut:
                self._keyboard_focus = False
                self._focused_mode = None
                self.update()
            elif etype == QEvent.Type.MouseButtonPress:
                self._keyboard_focus = False
                self.update()
            elif etype == QEvent.Type.KeyPress:
                idx = CARD_MODES.index(self._mode)
                key = event.key()
                target = None
                if key in (Qt.Key.Key_Left, Qt.Key.Key_Up):
                    target = max(0, idx - 1)
                elif key in (Qt.Key.Key_Right, Qt.Key.Key_Down):
                    target = min(len(CARD_MODES) - 1, idx + 1)
                elif key == Qt.Key.Key_Home:
                    target = 0
                elif key == Qt.Key.Key_End:
                    target = len(CARD_MODES) - 1
                if target is not None:
                    target_mode = CARD_MODES[target]
                    btn = self._buttons[target_mode]
                    btn.setFocus(Qt.FocusReason.ShortcutFocusReason)
                    self._select(target_mode)
                    event.accept()
                    return True
        return super().eventFilter(watched, event)

    # ---- 绘制 ----
    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        colors = theme.COLORS

        # 单胶囊容器
        outer = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(QColor(colors["border_strong"]), 1))
        painter.setBrush(QColor(colors["surface_alt"]))
        painter.drawRoundedRect(outer, outer.height() / 2, outer.height() / 2)

        # 浅蓝滑块（primary_bg + primary 描边）；由父控件绘制在子按钮下方
        thumb = self.thumb_rect()
        painter.setPen(QPen(QColor(colors["primary"]), 1))
        painter.setBrush(QColor(colors["primary_bg"]))
        painter.drawRoundedRect(thumb, thumb.height() / 2, thumb.height() / 2)

        # 键盘焦点环：仅 Tab/方向键聚焦到未选中段时绘制圆角描边；
        # 选中段已有滑块描边，不再叠第二层；鼠标选中完全不绘制额外线框。
        if self.focus_ring_visible():
            focused = self._buttons.get(self._focused_mode or "")
            if focused is not None:
                ring = QRectF(focused.geometry())
                painter.setPen(QPen(QColor(colors["primary"]), 1))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(ring, ring.height() / 2, ring.height() / 2)
        painter.end()


__all__ = ["CardSizeSelector"]
