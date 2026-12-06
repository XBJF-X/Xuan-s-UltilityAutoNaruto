# -*- coding: utf-8 -*-
"""Qt 前端入口。

用法::

    python -m ui.main --port 4199                    # 连本机后端（launcher 拉起时用这个）
    python -m ui.main --demo                         # 不连后端，渲染主题样张
    python -m ui.main --demo --screenshot out.png    # 渲染一张 PNG 后退出（回归/评审用）
    python -m ui.main --demo --offscreen             # 无显示器环境（CI/单测）

必须从项目根目录运行（``ui`` 是包，``-m`` 需要根目录在 ``sys.path`` 上）。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="ui.main", description="Xuan Qt 前端")
    parser.add_argument("--port", type=int, default=4199, help="后端端口")
    parser.add_argument("--demo", action="store_true",
                        help="不连后端，用假数据渲染（主题样张）")
    parser.add_argument("--sample", action="store_true",
                        help="额外挂出控件样张（评审按钮/表格观感，日常不用）")
    parser.add_argument("--screenshot", default="",
                        help="渲染后保存 PNG 并退出")
    parser.add_argument("--offscreen", action="store_true",
                        help="使用 Qt offscreen 平台插件（无窗口）")
    parser.add_argument("--size", default="1380x860", help="窗口尺寸 宽x高")
    parser.add_argument("--page", default="home", choices=("home", "detail", "settings"),
                        help="启动后直接打开的页面（截图/评审用）")
    parser.add_argument("--shot-delay", type=int, default=600,
                        help="截图前等待的毫秒数（连后端时要留时间加载配置）")
    parser.add_argument("--dialog", default="",
                        choices=("", "task_params", "config_settings", "update",
                                 "startup", "limit"),
                        help="启动后弹出一个对话框并截图（评审用；不需要真实数据时配 --demo）")
    return parser.parse_args(argv)


def _demo_dialog(kind: str, window, app):
    """给截图/评审用的对话框样张（不依赖后端）。"""
    if kind == "task_params":
        from ui.dialogs.task_params import TaskParamsDialog

        schema: dict = {}
        intro = ""
        try:      # 优先用真实的 DefaultConfig，截图/评审与线上一致
            import json

            path = Path(__file__).resolve().parent.parent / "src" / "DefaultConfig.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            task = (data.get("任务") or {}).get("购买体力") or {}
            schema = task.get("执行参数") or {}
            intro = str(task.get("描述") or "")
        except Exception as exc:
            print(f"读取 DefaultConfig 失败，改用内置样张: {exc}")
        if not schema:
            schema = {
                "购买体力次数": {"描述": "设为0则不会购买体力", "类型": "INT",
                                 "最小值": 0, "最大值": 100, "当前值": 0},
                "购买后消耗体力": {"描述": "购买体力完成后自动执行[消耗体力]任务", "类型": "BOOL",
                                   "当前值": True},
            }
        dialog = TaskParamsDialog("购买体力", schema, {"购买体力次数": 3}, window,
                                  intro=intro or "购买体力任务（按次数购买，可设定买完是否立刻消耗）")
    elif kind == "config_settings":
        import json as _json

        from ui.dialogs.config_settings import ConfigSettingsDialog

        try:
            cfg_path = Path(__file__).resolve().parent.parent / "config" / "Config_1.json"
            data = _json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"读取配置失败，用最小样张: {exc}")
            data = {"用户名": "示例", "串口": "emulator-5560", "截图模式": 4,
                    "雷电实例索引": 3, "扫描间隔": 1000, "二级密码": "111111",
                    "调试模式": 0, "保存截图": 0, "错误自动截图": True}
        dialog = ConfigSettingsDialog("Config_1", data, window, http=window.http)
    elif kind == "update":
        from ui.dialogs.update import UpdateDialog

        dialog = UpdateDialog(window.http, "v0.18.0", window)   # 演示模式 window.http 为 None
    elif kind == "startup":
        from ui.dialogs.startup_notice import StartupNoticeDialog

        dialog = StartupNoticeDialog(window)
    else:
        from ui.dialogs.limit_notice import ScreenshotLimitDialog

        dialog = ScreenshotLimitDialog(
            {"config_id": "Config_1", "run_count": 120, "limit": 100, "today_count": 120},
            "玄不救非", 2, window)
    return dialog


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv if argv is not None else sys.argv[1:])
    if args.offscreen:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QGuiApplication

    # 必须在 QApplication 之前设置：per-monitor DPI，缩放 125%/150% 下不糊
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)

    from ui.app import MainWindow, build_app

    app = build_app([sys.argv[0] if sys.argv else "ui.main"])
    try:
        width, height = (int(x) for x in args.size.lower().split("x", 1))
    except ValueError:
        width, height = 1300, 860

    window = MainWindow(port=args.port, demo=args.demo, sample=args.sample)
    window.resize(width, height)
    if args.page == "detail":
        # 真实模式下配置是异步加载的，等一拍再进详情；演示模式直接进
        delay = 0 if args.demo else 2500
        QTimer.singleShot(delay, window.open_detail_demo)
    elif args.page == "settings":
        QTimer.singleShot(0 if args.demo else 1200, window.open_settings)
    window.show()

    if args.screenshot:
        out = Path(args.screenshot)
        out.parent.mkdir(parents=True, exist_ok=True)
        target = window

        if args.dialog:
            try:
                dialog = _demo_dialog(args.dialog, window, app)
            except Exception as exc:      # 对话框样张失败不该让整条命令挂掉
                print(f"dialog={args.dialog} failed: {exc}")
                dialog = None
            if dialog is not None:
                dialog.show()
                target = dialog

        def _grab() -> None:
            ok = target.grab().save(str(out))
            print(f"screenshot={'ok' if ok else 'failed'} {out}")
            app.quit()

        QTimer.singleShot(max(0, args.shot_delay), _grab)

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
