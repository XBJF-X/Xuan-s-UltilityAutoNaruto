# -*- mode: python ; coding: utf-8 -*-
"""
Xuan 引导器 PyInstaller spec

只打包引导器（launcher.py）。V18 起应用运行时独立放在安装目录的 runtime/，
不再嵌入本 PyInstaller 产物的 _internal/venv；launcher 通过 runtime/python.exe
启动 app/versions/<slot>/ 下的 backend 与 ui。
"""
import os

from PyInstaller.utils.hooks import collect_submodules, collect_data_files, collect_dynamic_libs

# PyInstaller 以 exec 方式执行 spec，无 __file__；用 SPECPATH（spec 所在目录）
try:
    _spec_dir = SPECPATH  # type: ignore[name-defined]
except NameError:
    _spec_dir = os.getcwd()
ROOT = os.path.abspath(os.path.join(_spec_dir, ".."))
a = Analysis(
    [os.path.join(ROOT, "launcher.py")],
    pathex=[ROOT],
    binaries=collect_dynamic_libs("pythonnet") + collect_dynamic_libs("clr_loader"),
    datas=[],
    hiddenimports=["xuan_process"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # V18 bootstrap 只做进程管理；backend/ui 必须从 app/versions/<slot> 加载，
        # 否则 PyInstaller 会把构建机源码打进 _internal，更新后运行旧代码。
        "backend", "ui",
        # 后端运行时依赖由内置 venv 提供，引导器不需要（排除以减小体积、加快打包）
        "fastapi", "uvicorn", "websockets", "python_multipart", "pydantic",
        "sqlmodel", "sqlalchemy", "cv2", "numpy", "aiofiles",
        "adbutils", "uiautomator2", "minidevice", "pyminitouch", "win32gui",
        "win32ui", "comtypes", "onnxruntime", "loguru",
        # 旧版 UI / 开发工具（确保不混入）
        "PySide6", "PySide6_Addons", "PySide6_Essentials", "shiboken6",
        "PyAutoGUI", "MouseInfo", "PyGetWindow", "PyMsgBox", "pyperclip",
        "PyRect", "PyScreeze", "pytweening", "retry2", "py_spy",
        "altgraph", "commitizen", "questionary", "prompt_toolkit", "decli",
        "tomlkit",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Xuan",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(ROOT, "src", "ASDS.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Xuan",
)
