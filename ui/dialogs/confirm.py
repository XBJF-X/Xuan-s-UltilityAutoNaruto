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

from PySide6.QtWidgets import QInputDialog, QLineEdit, QMessageBox, QWidget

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


def confirm(parent: QWidget | None = None, title: str = "请确认",
            text: str = "", *, confirm_text: str = "确定",
            cancel_text: str = "取消", destructive: bool = True,
            default_cancel: bool = True, default_confirm: bool = False) -> bool:
    """项目确认框（L-05，主题化、默认按钮安全、业务文案可配置）。

    破坏性操作默认焦点/ESC 均落在「取消」；调用方也可显式设置默认确认。
    模块级函数便于测试 patch ``ui.dialogs.confirm.confirm``，不弹真实窗口。
    """
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning if destructive else QMessageBox.Icon.Question)
    box.setWindowTitle(str(title or "请确认"))
    box.setText(str(title or "请确认"))
    if text:
        box.setInformativeText(str(text))
    cancel = box.addButton(str(cancel_text or "取消"),
                           QMessageBox.ButtonRole.RejectRole)
    ok = box.addButton(str(confirm_text or "确定"),
                       QMessageBox.ButtonRole.AcceptRole)
    if default_cancel:
        box.setDefaultButton(cancel)
    elif default_confirm:
        box.setDefaultButton(ok)
    else:
        box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    return box.clickedButton() is ok


def ask_text(parent: QWidget | None = None, title: str = "",
             label: str = "", text: str = "", *,
             placeholder: str = "", ok_text: str = "确定",
             cancel_text: str = "取消") -> tuple[str, bool]:
    """项目输入框（L-05，主题化、按钮文案可配置）；返回 ``(文本, 是否确认)``。"""
    dialog = QInputDialog(parent)
    dialog.setInputMode(QInputDialog.InputMode.TextInput)
    dialog.setWindowTitle(str(title or "请输入"))
    dialog.setLabelText(str(label or ""))
    dialog.setTextValue(str(text or ""))
    try:
        line = dialog.findChild(QLineEdit)
        if line is not None and placeholder:
            line.setPlaceholderText(str(placeholder))
    except Exception:
        pass
    dialog.setOkButtonText(str(ok_text or "确定"))
    dialog.setCancelButtonText(str(cancel_text or "取消"))
    accepted = dialog.exec() == QInputDialog.DialogCode.Accepted
    value = str(dialog.textValue()) if accepted else ""
    dialog.deleteLater()
    return value, bool(accepted)


# 语义别名（调用方/测试可用更直白的命名）
confirm_action = confirm
question = confirm
input_text = ask_text
get_text = ask_text


__all__ = ["DEBUG_MODE_TITLE", "DEBUG_MODE_TEXT", "DEBUG_MODE_OK",
           "DEBUG_MODE_CANCEL", "confirm_debug_mode", "confirm",
           "confirm_action", "question", "ask_text", "input_text", "get_text"]
