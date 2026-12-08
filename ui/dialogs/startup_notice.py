# -*- coding: utf-8 -*-
"""启动引导弹窗（对应 Vue 的 ``StartupNoticeDialog``）。

* 只在设置 ``启动提示 = True`` 时启动弹出一次；
* 前 **15 秒**按钮禁用（倒计时），期间不能关闭——与 Vue 版一致；
* 勾选「不再提示」→ 写回 ``启动提示 = False``；
* Vue 版有「跳转反馈界面」，Qt 侧反馈弹窗还没迁移，这里先用「打开日志目录」替代
  （反馈包里最先要的就是日志）。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QVBoxLayout, QWidget,
)

from ui.resources.theme import px
from ui.widgets.checkbox import CheckMark
from ui.widgets.common import text_button
from ui.widgets.controls import DenseDialog

COUNTDOWN_SECONDS = 15

STEPS = [
    "1. 打开日志面板右上角的「截图」开关，完整记录异常过程",
    "2. 点击顶部栏的文件夹图标（反馈），按指引确认代码是否为最新",
    "3. 选择日期与出现问题的任务，生成反馈包",
    "4. 把反馈包发给开发者",
]


class StartupNoticeDialog(DenseDialog):
    dont_remind_changed = Signal(bool)
    open_log_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("使用前提示")
        self.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        self.resize(px(560), px(380))
        self._countdown = COUNTDOWN_SECONDS

        root = QVBoxLayout(self)
        root.setContentsMargins(px(18), px(16), px(18), px(16))
        root.setSpacing(px(12))

        title = QLabel("使用前提示")
        title.setProperty("role", "title")
        root.addWidget(title)

        intro = QLabel("如果任务执行出现异常，按照如下指引操作：")
        intro.setWordWrap(True)
        root.addWidget(intro)

        for step in STEPS:
            line = QLabel(step)
            line.setWordWrap(True)
            line.setProperty("role", "secondary")
            root.addWidget(line)

        root.addStretch(1)

        footer = QHBoxLayout()
        self.dont_remind = CheckMark("不再提示")
        self.dont_remind.setChecked(False)
        self.dont_remind.toggled.connect(self.dont_remind_changed)
        footer.addWidget(self.dont_remind)
        self.countdown_label = QLabel("")
        self.countdown_label.setProperty("role", "tertiary")
        footer.addWidget(self.countdown_label)
        footer.addStretch(1)

        self.log_btn = text_button("打开日志目录")
        self.log_btn.clicked.connect(self.open_log_requested)
        footer.addWidget(self.log_btn)
        self.ok_btn = text_button("知道了", "CheckCircleOutlined", "primary")
        self.ok_btn.clicked.connect(self.accept)
        footer.addWidget(self.ok_btn)
        root.addLayout(footer)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self._tick()
        self._timer.start()

    def _tick(self) -> None:
        if self._countdown <= 0:
            self.countdown_label.setText("")
            self.ok_btn.setEnabled(True)
            self.log_btn.setEnabled(True)
            self._timer.stop()
            return
        self.countdown_label.setText(f"请阅读提示，{self._countdown}s 后可操作")
        self.ok_btn.setEnabled(False)
        self.log_btn.setEnabled(False)
        self._countdown -= 1

    def reject(self) -> None:      # noqa: D102 - 倒计时期间不允许 Esc 关闭
        if self._countdown > 0:
            return
        super().reject()


__all__ = ["StartupNoticeDialog", "STEPS", "COUNTDOWN_SECONDS"]
