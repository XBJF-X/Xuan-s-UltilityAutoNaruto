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
    parser.add_argument("--size", default="",
                        help="窗口尺寸 宽x高；留空=按屏幕可用区域自动计算"
                             "（--offscreen/--screenshot 时沿用 1380x860）")
    parser.add_argument("--page", default="home",
                        choices=("home", "detail", "settings", "config", "task", "editor", "graph"),
                        help="启动后直接打开的页面（截图/评审用）")
    parser.add_argument("--shot-delay", type=int, default=600,
                        help="截图前等待的毫秒数（连后端时要留时间加载配置）")
    parser.add_argument("--dialog", default="",
                        choices=("", "update", "startup", "limit"),
                        help="启动后弹出一个对话框并截图（评审用；不需要真实数据时配 --demo）")
    parser.add_argument("--tray", action="store_true",
                        help="启动后隐藏到系统托盘（任务计划唤醒时由 launcher 传入；不弹主窗口）")
    return parser.parse_args(argv)


def _demo_dialog(kind: str, window, app):
    """给截图/评审用的对话框样张（不依赖后端）。"""
    if kind == "update":
        from ui.dialogs.update_v18 import UpdateDialogV18

        dialog = UpdateDialogV18(window.http, "v0.18.0", window)   # 演示模式 window.http 为 None
    elif kind == "startup":
        from ui.dialogs.startup_notice import StartupNoticeDialog

        dialog = StartupNoticeDialog(window)
    else:
        from ui.dialogs.limit_notice import ScreenshotLimitDialog

        dialog = ScreenshotLimitDialog(
            {"config_id": "Config_1", "run_count": 120, "limit": 100, "today_count": 120},
            "玄不救非", 2, window)
    return dialog


#: 单实例通道名（Windows 上就是命名管道 \\.\pipe\Xuan-UI，
#: launcher 用裸文件写入通知，不必依赖 PySide6）
SINGLE_INSTANCE_NAME = "Xuan-UI"


def _acquire_single_instance():
    """返回 (是否主实例, QLocalServer|None)。

    - 已有实例 → 发一条 "raise" 让它把窗口置前，然后本次启动直接退出（幂等）；
    - 监听失败（名字被非本程序占用）→ 打日志后照常启动（降级，不阻塞用户）。
    """
    from PySide6.QtNetwork import QLocalServer, QLocalSocket

    probe = QLocalSocket()
    probe.connectToServer(SINGLE_INSTANCE_NAME)
    if probe.waitForConnected(300):
        probe.write(b"raise")
        probe.waitForBytesWritten(300)
        probe.disconnectFromServer()
        return False, None

    server = QLocalServer()
    server.removeServer(SINGLE_INSTANCE_NAME)     # 清理上一次的残留
    if not server.listen(SINGLE_INSTANCE_NAME):
        print(f"[ui] 单实例监听失败：{server.errorString()}（继续启动）", flush=True)
        return True, None
    return True, server


def _wire_raise(server, window) -> None:
    """已有实例收到 "raise" → 把窗口拉到最前。"""

    def _on_new_connection() -> None:
        while server.hasPendingConnections():
            conn = server.nextPendingConnection()
            if conn is None:
                continue
            conn.waitForReadyRead(200)
            conn.readAll()
            conn.disconnectFromServer()
        # 托盘隐藏时也要能被普通启动/单实例通知恢复出来
        show = getattr(window, "show_from_tray", None)
        if callable(show):
            show()
            return
        window.showNormal()
        window.raise_()
        window.activateWindow()

    server.newConnection.connect(_on_new_connection)


def _present_startup_window(window, app, args) -> bool:
    """按启动类型显示主窗口并配置托盘，返回是否隐藏到托盘启动。

    * 截图/批量渲染：只显示窗口，不创建托盘，保持离屏确定性；
    * ``--tray``（任务计划唤醒）：隐藏到托盘启动，关闭窗口仍收起到托盘；
    * 普通启动：默认创建托盘图标以便**最小化收起到托盘**，但关闭按钮仍按原行为
      退出程序（不悄悄改变普通启动的关闭语义）。
    """
    if args.screenshot:
        window.show()
        return False
    if args.tray:
        # 任务计划唤醒：只显示托盘图标，不弹主窗口；托盘不可用时回退显示窗口
        if window.setup_tray(start_hidden=True):
            # 主窗口隐藏时不能因"最后一个窗口关闭"触发退出；退出由托盘/运行结束显式 quit
            app.setQuitOnLastWindowClosed(False)
            return True
        window.show()
        return False
    # 普通启动：托盘只负责最小化收起/恢复，关闭仍走正常退出
    window.setup_tray(start_hidden=False, close_to_tray=False)
    window.show()
    return False


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv if argv is not None else sys.argv[1:])
    if args.offscreen:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QCursor, QGuiApplication
    from PySide6.QtWidgets import QApplication

    # 必须在 QApplication 之前设置：per-monitor DPI，缩放 125%/150% 下不糊
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)

    # 2026-12-21：启动自动 UI 缩放/窗口自适应。必须先创建 QApplication 拿到
    # QScreen，再确定 SCALE 并设置 XUAN_UI_SCALE，最后才 import ui.app（theme /
    # cards 的尺寸常量在导入期计算）；screenshot/offscreen 保持确定性默认档。
    app = QApplication.instance() or QApplication(
        [sys.argv[0] if sys.argv else "ui.main"])
    deterministic = bool(args.screenshot or args.offscreen)
    screen = None
    try:
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
    except Exception as e:
        print(f"[ui] 读取屏幕信息失败（按默认尺寸启动）: {e}", flush=True)
        screen = None
    avail = screen.availableGeometry() if screen is not None else None
    if (not deterministic and avail is not None
            and not str(os.environ.get("XUAN_UI_SCALE") or "").strip()):
        from ui.startup import auto_scale_for_available

        auto_scale = auto_scale_for_available(
            avail.width(), avail.height(),
            screen.devicePixelRatio() if screen is not None else 1.0)
        # theme.py 在 import 时读取该环境变量；后续所有 px()/CARD_* 一致缩放
        os.environ["XUAN_UI_SCALE"] = f"{auto_scale:.2f}"

    from ui.app import MainWindow, build_app

    app = build_app([sys.argv[0] if sys.argv else "ui.main"])

    # 单实例：已有 UI 在跑就把它拉到最前并退出（启动幂等）。
    # `--screenshot` 是一次性离屏渲染（回归/评审用），即使主程序开着也要能出图，
    # 否则自动化截图会被"已有实例"挡掉。
    if args.screenshot:
        primary, single_server = True, None
    else:
        primary, single_server = _acquire_single_instance()
    if not primary:
        print("[ui] 已有实例在运行，已请求置前；本次启动退出", flush=True)
        return 0
    app._single_server = single_server      # 保住引用，别被 GC

    window = MainWindow(port=args.port, demo=args.demo, sample=args.sample)
    explicit_size = str(args.size or "").strip()
    if explicit_size:
        try:
            width, height = (int(x) for x in explicit_size.lower().split("x", 1))
        except ValueError:
            width, height = 1300, 860
        window.resize(width, height)
    elif deterministic or avail is None:
        # 截图/离屏自动化保持历史确定性尺寸（XUAN_UI_SCALE 仍可覆盖缩放宽高）
        window.resize(1380, 860)
    else:
        from ui.resources import theme
        from ui.startup import window_geometry_for_screen

        geo = window_geometry_for_screen(
            avail.x(), avail.y(), avail.width(), avail.height(),
            scale=theme.SCALE)
        window.setMinimumSize(geo.min_width, geo.min_height)
        window.resize(geo.width, geo.height)
        window.move(geo.x, geo.y)
    if single_server is not None:
        _wire_raise(single_server, window)
    if args.page == "detail":
        # 真实模式下配置是异步加载的，等一拍再进详情；演示模式直接进
        delay = 0 if args.demo else 2500
        QTimer.singleShot(delay, window.open_detail_demo)
    elif args.page == "settings":
        QTimer.singleShot(0 if args.demo else 1200, window.open_settings)
    elif args.page == "graph":
        # 场景资源图（M7 S2.2b）：演示模式加载示例节点/边并选中第一个节点
        def _open_graph() -> None:
            window.open_scene_graph()
            if args.demo and window.scene_graph._nodes:
                first_id = next(iter(window.scene_graph._nodes))
                window.scene_graph.canvas.set_selected(first_id)

        QTimer.singleShot(0 if args.demo else 1500, _open_graph)
    elif args.page == "editor":
        # 场景编辑器（M7 S2.2a）：演示模式用内置示例场景出图（选中第一个元素）
        def _open_editor() -> None:
            window.open_scene_editor("demo-scene-1", "主场景")
            if args.demo:
                root = window.scene_editor.tree.topLevelItem(0)
                if root is not None and root.childCount() > 0:
                    window.scene_editor.tree.setCurrentItem(root.child(0))

        QTimer.singleShot(0 if args.demo else 1500, _open_editor)
    elif args.page == "task":
        # 进二级页后再点任务树里的某个任务（评审任务参数页）
        def _open_task() -> None:
            window.open_detail_demo()
            QTimer.singleShot(1500, lambda: window._open_task_params(
                window._detail_cid, "购买体力"))

        QTimer.singleShot(0 if args.demo else 4000, _open_task)
    elif args.page == "config":
        # 进二级页后再点 ⚙（评审配置设置页叠加效果）
        def _open_config() -> None:
            window.open_detail_demo()
            QTimer.singleShot(1200, lambda: window._open_config_page(window._detail_cid))

        QTimer.singleShot(0 if args.demo else 5000, _open_config)
    _present_startup_window(window, app, args)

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
