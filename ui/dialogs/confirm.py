# -*- coding: utf-8 -*-
"""通用确认框（KISS：只做项目里真需要的两种）。

目前只有一处业务确认：**开启「调试模式」前的风险确认**（见
``docs/v18-日志优化计划.md`` §3.2）。为什么不直接写 ``QMessageBox.question``：

* 默认按钮必须是「取消」——用户误触不能直接把调试模式打开（DEBUG 会进面板、
  增加内存与卡顿）；
* 两个按钮的文案是业务话术，不能用系统默认的 Yes/No；
* 抽成模块级函数后，单元测试可以直接替换（``ui.dialogs.confirm.confirm_debug_mode``），
  不用弹真窗口。

调用方**不要** ``from ui.dialogs.confirm import confirm_debug_mode``（那样测试替换不到），
统一 ``from ui.dialogs import confirm as confirm_dialog`` 再 ``confirm_dialog.confirm_debug_mode(...)``。
"""

from __future__ import annotations

from PySide6.QtWidgets import QMessageBox, QWidget

#: 风险确认文案（两处入口共用，改文案只改这里）
DEBUG_MODE_TITLE = "调试模式仅建议开发者使用"
DEBUG_MODE_TEXT = (
    "开启后，该配置的调试日志会实时推送到日志面板，"
    "**可能明显增加内存占用与界面卡顿**。\n\n"
    "日常使用建议保持关闭（调试信息仍会写入 Xuan.log 文件）。"
)
DEBUG_MODE_OK = "我了解，仍然开启"
DEBUG_MODE_CANCEL = "取消"


def confirm_debug_mode(parent: QWidget | None = None) -> bool:
    """开「调试模式」前的风险确认；返回 True 表示"了解并仍然开启"。

    默认按钮是**取消**（回车/ESC 都不会误开）。
    """
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(DEBUG_MODE_TITLE)
    box.setText(DEBUG_MODE_TITLE)
    box.setInformativeText(DEBUG_MODE_TEXT)
    cancel = box.addButton(DEBUG_MODE_CANCEL, QMessageBox.ButtonRole.RejectRole)
    ok = box.addButton(DEBUG_MODE_OK, QMessageBox.ButtonRole.AcceptRole)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    return box.clickedButton() is ok


__all__ = ["DEBUG_MODE_TITLE", "DEBUG_MODE_TEXT", "DEBUG_MODE_OK",
           "DEBUG_MODE_CANCEL", "confirm_debug_mode"]
