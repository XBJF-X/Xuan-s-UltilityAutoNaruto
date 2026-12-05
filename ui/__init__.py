# -*- coding: utf-8 -*-
"""Xuan 的 Qt 前端（``ui/`` 包）。

分层（见 docs/ui-qt-full-rewrite-plan.md §3）：

* ``ui/api/``     —— 唯一通信出口（HTTP + WS），不 import ``backend.*``
* ``ui/views/``   —— 页面（总览 / 配置详情 / 日志 / 设置）
* ``ui/dialogs/`` —— 弹窗（更新 / 启动引导 / 截图超限）
* ``ui/widgets/`` —— 复用控件（卡片 / 表格模型 / 流式布局）
* ``ui/resources/`` —— 主题 token、QSS 生成、SVG 图标

**纯 Python**：无 ``.ui`` 文件、不依赖 Qt Designer；样式由 ``theme.py`` 生成。
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
