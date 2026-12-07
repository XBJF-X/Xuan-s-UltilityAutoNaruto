# -*- coding: utf-8 -*-
"""
Xuan Release 构建脚本

流程：
  1. 前端构建   pnpm build -> frontend/dist
  2. 引导器打包 PyInstaller(launcher.spec) -> build/dist/Xuan（exe + _internal）
  3. 组装安装内容 -> build/release/（venv 内置环境 + backend + frontend/dist + src）
  4. Inno Setup 安装包  build/installer.iss -> build/out/XuanInstaller_<version>.exe

用法（在项目根执行）：
  .venv-build\\Scripts\\python.exe build\\build_release.py [all|frontend|launcher|assemble|inno]

注意：long-running，建议以分离后台方式运行并轮询 build/release.log。
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
RELEASE = BUILD / "release"
RUNTIME = BUILD / "runtime"
BUILD_VENV_PY = ROOT / ".venv-build" / "Scripts" / "python.exe"

# 随包分发的 src 必要文件（含场景资源数据库，供首次启动与热更新）
SRC_FILES = ["DefaultConfig.json", "DefaultSetting.ini", "ASDS.ico", "database.db", "README.md"]


def log(msg: str):
    print(msg, flush=True)


def run(cmd, cwd):
    log("RUN " + " ".join(str(c) for c in cmd))
    full_cmd = [str(c) for c in cmd]
    if os.name == "nt":
        # Windows 下 pnpm/npm 等为 .cmd shim，subprocess 直接 CreateProcess 找不到；
        # 用 shutil.which 解析到实际可执行文件（含 PATHEXT 后缀查找）
        resolved = shutil.which(full_cmd[0])
        if resolved:
            full_cmd[0] = resolved
    r = subprocess.run(
        full_cmd, cwd=str(cwd),
        capture_output=True, text=True, encoding="utf-8", errors="ignore",
    )
    if r.returncode != 0:
        log((r.stdout or "")[-3000:])
        log((r.stderr or "")[-1500:])
        raise SystemExit(f"命令失败: {cmd[0]}")
    return r


def step_runtime():
    """[0/5] 构造可移植 Python 运行时（build/runtime/）。

    从构建环境 .venv-build 的 pyvenv.cfg 读取 base 解释器目录，组装自包含目录：
      python.exe/pythonw.exe/python312.dll/python3.dll + base stdlib(Lib)
      + .venv-build 的 site-packages + base DLLs + VC 运行库
      + python312._pth（相对 exe 目录解析，无任何构建机硬编码路径）。
    随后由 launcher.spec 的 datas 打进 _internal/venv/，做到换电脑也能运行。
    """
    log("[0/5] 构造可移植 Python 运行时 ...")
    cfg = (ROOT / ".venv-build" / "pyvenv.cfg").read_text(encoding="utf-8")
    base = Path(next(l.split("=", 1)[1].strip() for l in cfg.splitlines()
                     if l.strip().startswith("home")))
    log(f"  base 解释器: {base}")

    if RUNTIME.exists():
        shutil.rmtree(RUNTIME)
    RUNTIME.mkdir(parents=True)

    # 1. 解释器本体 + 运行时 DLL（python3.dll 是 cv2 等扩展依赖的稳定 ABI 转发 DLL）
    for f in ("python.exe", "pythonw.exe", "python312.dll", "python3.dll"):
        src = base / f
        if src.exists():
            shutil.copy2(src, RUNTIME / f)
        else:
            log(f"  WARN 缺失 base 文件: {f}")

    # 2. base 的 stdlib（排除全局 site-packages 与缓存）
    def _ignore_base_lib(_src, names):
        return [n for n in names
                if n == "site-packages" or n == "__pycache__"
                or n.endswith((".pyc", ".pyo")) or n.endswith(".pyi")]
    shutil.copytree(base / "Lib", RUNTIME / "Lib", ignore=_ignore_base_lib)

    # 3. 干净构建环境 .venv-build 的 site-packages（覆盖 base 的全局包）
    sp = RUNTIME / "Lib" / "site-packages"
    if sp.exists():
        shutil.rmtree(sp)
    shutil.copytree(ROOT / ".venv-build" / "Lib" / "site-packages", sp,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))

    # 4. base 的 DLLs（_ctypes/_ssl/_decimal 等 C 扩展）
    shutil.copytree(base / "DLLs", RUNTIME / "DLLs")

    # 5. VC++ 运行库（cv2/onnxruntime/pywin32 等依赖，保证目标机无 VC redist 也可运行）
    for dll in ("vcruntime140.dll", "vcruntime140_1.dll",
                "msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll"):
        src = Path("C:/Windows/System32") / dll
        if src.exists():
            shutil.copy2(src, RUNTIME / dll)

    # 6. embeddable 风格 _pth：相对 exe 目录解析，彻底摆脱注册表/环境变量/构建机路径
    #    注意最后一行 `..\..`：`_pth` 里的解释器是**隔离模式**，既不加 cwd 也不认
    #    PYTHONPATH；而 launcher 用 `-m uvicorn backend.main:app` / `-m ui.main`
    #    跑的是**发行根目录**下的源码。运行时在 release/_internal/venv/，
    #    往上两级正好是发行根目录（单独构建时 build/runtime 往上两级是项目根）。
    #    没有这一行，装出来的程序会 ModuleNotFoundError: backend（M8 实测踩到）。
    (RUNTIME / "python312._pth").write_text(
        "Lib\nLib/site-packages\nDLLs\n..\\..\nimport site\n", encoding="utf-8")
    # 7. v0.18 起 System.log 依赖 psutil：运行时缺库时直接让构建失败，
    #    避免把「装完就 ImportError」的包发出去（热更新不携带依赖）
    _check_runtime_psutil()
    # 7-1. Qt UI 是 v0.18 起的正式入口：运行时必须带 PySide6 + shiboken6，
    #     否则安装包只有 Vue 回退界面（M8 的核心缺口，历史上就漏在这里）
    _check_runtime_pyside()
    # 8. 运行时瘦身：删掉运行期确定用不到的文件（构建工具 / Qt 未用模块 /
    #    stdlib 测试套件 / OpenCV 视频编解码与 Haar 数据 / pywin32 IDE），
    #    并做导入自检兜底。
    _prune_runtime()
    _prune_pyside6()
    _verify_runtime()
    log("  可移植运行时完成 -> build/runtime")


# ============================================================
# 运行时瘦身（安装包体积）
# ============================================================
# 说明：这些都是「运行期确定不会被 import」的内容，删掉不影响安装/热更新流程
# （热更新只替换 backend / frontend / src 等源码目录，从不触碰 _internal/venv）。
# 每项 = (相对 build/runtime 的 glob, 原因)。删除前后都打印体积便于审计。
RUNTIME_PRUNE_PATTERNS = [
    # --- CPython 自带的开发/测试/教学内容 ---
    ("Lib/test", "CPython 测试套件（约 27MB，运行期不用）"),
    ("Lib/idlelib", "IDLE 编辑器（GUI 开发工具）"),
    ("Lib/lib2to3", "lib2to3（Python 2 迁移工具）"),
    ("Lib/ensurepip", "ensurepip 内置 pip 引导包（安装版不装依赖）"),
    ("Lib/pydoc_data", "pydoc 文档数据"),
    ("Lib/turtledemo", "turtle 示例"),
    ("Lib/tkinter", "tkinter 标准库（图形界面由 PyInstaller 自带的 tkinter 提供）"),
    ("DLLs/_tkinter.pyd", "tkinter 的 C 扩展（图形界面由 PyInstaller 自带的一份提供）"),
    ("DLLs/tcl86t.dll", "Tcl 运行时（仅 tkinter 需要）"),
    ("DLLs/tk86t.dll", "Tk 运行时（仅 tkinter 需要）"),
    ("DLLs/_testcapi.pyd", "测试用 C 扩展"),
    ("DLLs/python_lib.cat", "标准库目录签名清单（运行期不校验）"),
    # --- 构建期工具（只服务于「打安装包」，运行期没有任何模块 import 它们）---
    ("Lib/site-packages/pip", "pip（运行期不安装依赖）"),
    ("Lib/site-packages/pip-*.dist-info", "pip 元数据"),
    ("Lib/site-packages/setuptools", "setuptools（无模块 import pkg_resources）"),
    ("Lib/site-packages/setuptools-*.dist-info", "setuptools 元数据"),
    ("Lib/site-packages/_distutils_hack", "setuptools 的 distutils 劫持"),
    ("Lib/site-packages/distutils-precedence.pth", "setuptools 的 distutils 劫持（随 setuptools 一起删）"),
    ("Lib/site-packages/PyInstaller", "PyInstaller（手机器上用于打 exe，不随包运行）"),
    ("Lib/site-packages/pyinstaller-*.dist-info", "PyInstaller 元数据"),
    ("Lib/site-packages/_pyinstaller_hooks_contrib", "PyInstaller hooks 扩展"),
    ("Lib/site-packages/pyinstaller_hooks_contrib-*.dist-info", "PyInstaller hooks 元数据"),
    ("Lib/site-packages/altgraph", "PyInstaller 依赖（图分析）"),
    ("Lib/site-packages/altgraph-*.dist-info", "altgraph 元数据"),
    ("Lib/site-packages/pefile.py", "PyInstaller 依赖（PE 解析）"),
    ("Lib/site-packages/pefile-*.dist-info", "pefile 元数据"),
    ("Lib/site-packages/ordlookup", "pefile 的序数表"),
    ("Lib/site-packages/win32ctypes", "PyInstaller 依赖（win32 API 代理）"),
    ("Lib/site-packages/pywin32_ctypes-*.dist-info", "win32ctypes 元数据"),
    # --- onnxruntime 的依赖 sympy（仅 symbolic_shape_infer 工具用，OCR 推理不用）---
    ("Lib/site-packages/sympy", "sympy（onnxruntime 的 shape 推断工具依赖，OCR 不 import）"),
    ("Lib/site-packages/sympy-*.dist-info", "sympy 元数据"),
    ("Lib/site-packages/mpmath", "sympy 的数值依赖"),
    ("Lib/site-packages/mpmath-*.dist-info", "mpmath 元数据"),
    # --- OpenCV：只做图像解码/模板匹配，不读视频、不跑 Haar 分类器 ---
    ("Lib/site-packages/cv2/opencv_videoio_ffmpeg*.dll", "OpenCV 视频编解码后端（只用图像 I/O）"),
    ("Lib/site-packages/cv2/data", "OpenCV Haar 级联分类器数据（未使用）"),
    # --- pywin32：程序只用 win32ui 取窗口 DC，不用 Pythonwin IDE ---
    ("Lib/site-packages/PyWin32.chm", "pywin32 离线文档（2.5MB）"),
    ("Lib/site-packages/pythonwin/scintilla.dll", "Pythonwin 编辑器控件"),
    ("Lib/site-packages/pythonwin/Pythonwin.exe", "Pythonwin IDE 可执行文件"),
    ("Lib/site-packages/pythonwin/pywin", "Pythonwin IDE 的 Python 代码"),
    ("Lib/site-packages/pythonwin/win32uiole.pyd", "win32ui 的 OLE 扩展（未使用）"),
    ("Lib/site-packages/pythonwin/dde.pyd", "win32ui 的 DDE 扩展（未使用）"),
]

# 静默批量清理：数量多、单个体积小，只汇总成一条日志（避免刷屏）。
RUNTIME_PRUNE_GLOBS = [
    ("Lib/**/__pycache__", "构建机产生的 .pyc 缓存（与源码重复）"),
]

# 瘦身后必须仍可导入的运行时依赖（与 backend/ 的实际 import 对齐）。
# 少一个就说明瘦身删过头了 —— 构建失败，避免发「装完就 ImportError」的包。
RUNTIME_SMOKE_IMPORTS = (
    "cv2", "numpy", "onnxruntime", "PIL.Image", "sqlalchemy", "sqlmodel",
    "fastapi", "starlette", "uvicorn", "websockets", "aiofiles", "multipart",
    "adbutils", "uiautomator2", "minidevice", "pyminitouch", "psutil",
    "requests", "pydantic", "shapely", "pyclipper", "lxml.etree", "loguru",
    "tzdata", "comtypes", "win32gui", "win32ui", "win32com", "webview",
    # Qt UI（v0.18 正式入口）：只 import UI 真正用到的模块
    # （ui/ 里出现的是 QtCore/QtGui/QtWidgets/QtNetwork/QtSvg）
    "shiboken6", "PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets",
    "PySide6.QtNetwork", "PySide6.QtSvg",
)

#: PySide6 里运行期确定用不到的重目录（相对 runtime/Lib/site-packages/PySide6）
#: Qt UI 只用了 Core/Gui/Widgets/Network/Svg 五个模块，QML/Quick/Labs/Designer/
#: 翻译/文档/类型存根全部与 UI 无关；删除后由 `_verify_qt_runtime`（offscreen
#: 起 QApplication + 渲染 SVG 图标）兜底验证。
PYSIDE6_PRUNE_DIRS = (
    ("qml", "Qt Quick/QML 运行时（UI 是 QWidgets，不用 QML）"),
    ("translations", "Qt 自带翻译（界面文案全在源码里）"),
    ("doc", "Qt 文档"),
    ("include", "Qt C++ 头文件"),
    ("scripts", "Qt 工具脚本"),
    ("support", "Qt 支持文件"),
    ("typesystems", "Qt 类型存根（仅 IDE/工具用）"),
    ("metatypes", "Qt 元类型签名（仅信号签名工具用）"),
)
#: PySide6 根目录下可删的 Qt6*.dll / 模块 .pyd（UI 不用到的 Qt 模块）
PYSIDE6_PRUNE_MODULES = (
    "Qt6Qml", "Qt6QmlCompiler", "Qt6QmlCore", "Qt6QmlDesignSupport",
    "Qt6QmlLocalStorage", "Qt6QmlMeta", "Qt6QmlModels", "Qt6QmlNetwork",
    "Qt6QmlWorkerScript", "Qt6QmlXmlListModel",
    "Qt6Quick", "Qt6QuickControls2", "Qt6QuickControls2Basic",
    "Qt6QuickControls2BasicStyleImpl", "Qt6QuickControls2FluentWinUI3",
    "Qt6QuickControls2FluentWinUI3StyleImpl", "Qt6QuickControls2Fusion",
    "Qt6QuickControls2FusionStyleImpl", "Qt6QuickControls2Imagine",
    "Qt6QuickControls2ImagineStyleImpl", "Qt6QuickControls2Impl",
    "Qt6QuickControls2Material", "Qt6QuickControls2MaterialStyleImpl",
    "Qt6QuickControls2Native", "Qt6QuickControls2Universal",
    "Qt6QuickControls2UniversalStyleImpl", "Qt6QuickControls2Windows",
    "Qt6QuickControls2WindowsStyleImpl", "Qt6QuickDialogs2",
    "Qt6QuickDialogs2QuickImpl", "Qt6QuickDialogs2Utils", "Qt6QuickEffects",
    "Qt6QuickLayouts", "Qt6QuickNativeStyle", "Qt6QuickParticles",
    "Qt6QuickShapes", "Qt6QuickShapesDesignHelpers", "Qt6QuickTemplates2",
    "Qt6QuickTest", "Qt6QuickTimeline", "Qt6QuickTimelineBlendTrees",
    "Qt6QuickVectorImage", "Qt6QuickVectorImageGenerator",
    "Qt6QuickVectorImageHelpers", "Qt6QuickWidgets",
    "Qt6LabsAnimation", "Qt6LabsFolderListModel", "Qt6LabsPlatform",
    "Qt6LabsQmlModels", "Qt6LabsSettings", "Qt6LabsSharedImage",
    "Qt6LabsStyleKit", "Qt6LabsStyleKitImpl", "Qt6LabsSynchronizer",
    "Qt6LabsWavefrontMesh", "Qt6Lottie", "Qt6LottieVectorImageGenerator",
    "Qt6LottieVectorImageHelpers",
    "Qt6Designer", "Qt6DesignerComponents", "Qt6Help", "Qt6Test",
    "Qt6Concurrent", "Qt6DBus", "Qt6OpenGL", "Qt6OpenGLWidgets",
    "Qt6PrintSupport", "Qt6Sql", "Qt6UiTools", "Qt6Xml", "Qt6SvgWidgets",
    # Python 绑定层（与上面 Qt DLL 一一对应，删 DLL 不删 .pyd 会让 import 崩）
    "QtQml", "QtQuick", "QtQuickControls2", "QtQuickTest", "QtQuickWidgets",
    "QtDesigner", "QtHelp", "QtTest", "QtConcurrent", "QtDBus", "QtOpenGL",
    "QtOpenGLWidgets", "QtPrintSupport", "QtSql", "QtUiTools", "QtXml",
    "QtSvgWidgets",
)
#: PySide6/plugins 下保留的插件目录（平台/样式/图片/图标引擎是 UI 必需的）
PYSIDE6_KEEP_PLUGIN_DIRS = ("platforms", "styles", "imageformats",
                            "iconengines", "platformthemes")


def _path_size(path: Path) -> int:
    """文件或目录的字节数（目录递归累加）。"""
    if path.is_file():
        return path.stat().st_size
    total = 0
    for f in path.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            continue  # 统计失败只影响日志里的体积数字，不影响删除决策
    return total


def _prune_runtime() -> None:
    """按 RUNTIME_PRUNE_PATTERNS / RUNTIME_PRUNE_GLOBS 删除运行时里的死重量。"""
    log("  运行时瘦身 ...")
    freed = 0
    removed = 0

    def _drop(target: Path) -> int:
        """删除单个目标，返回释放字节数；失败记 WARN 并返回 0。"""
        size = _path_size(target)
        rel = target.relative_to(RUNTIME).as_posix()
        try:
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        except OSError as e:
            log(f"  WARN 瘦身跳过 {rel}: {e}")
            return 0
        log(f"    - {rel}  {size / 1048576:.1f} MB")
        return size

    for pattern, reason in RUNTIME_PRUNE_PATTERNS:
        for target in sorted(RUNTIME.glob(pattern)):
            if not target.exists():
                continue
            size = _drop(target)
            if size:
                freed += size
                removed += 1
                log(f"      （{reason}）")

    # 批量项：数量多、单个体积小，只打一条汇总
    for pattern, reason in RUNTIME_PRUNE_GLOBS:
        targets = [t for t in sorted(RUNTIME.glob(pattern)) if t.exists()]
        batch = 0
        for target in targets:
            batch += _drop(target)
        if batch:
            freed += batch
            removed += len(targets)
            log(f"    - {pattern}  ×{len(targets)}  {batch / 1048576:.1f} MB（{reason}）")

    if removed:
        log(f"  瘦身完成：删除 {removed} 项，释放 {freed / 1048576:.1f} MB")
    else:
        log("  瘦身完成：没有可删除项（清单里的目标都不存在，可能是已瘦身过的运行时）")


def _prune_pyside6() -> None:
    """Qt 运行时瘦身：删掉 UI 用不到的 Qt 模块/插件/翻译（安装包体积）。

    保留：QtCore / QtGui / QtWidgets / QtNetwork / QtSvg（ui/ 只 import 这五个）
    + platforms/styles/imageformats/iconengines 插件。
    删完由 `_verify_qt_runtime()` 兜底（offscreen 起 QApplication + 渲染 SVG 图标）；
    若自检失败，把对应项从 `PYSIDE6_PRUNE_DIRS / PYSIDE6_PRUNE_MODULES` 挪出来即可。
    """
    pyside = RUNTIME / "Lib" / "site-packages" / "PySide6"
    if not pyside.is_dir():
        log("  跳过 Qt 瘦身：运行时里没有 PySide6（自检阶段会报错）")
        return
    log("  Qt 瘦身 ...")
    freed = 0

    def _size_of(path: Path) -> int:
        return _path_size(path)

    def _drop(path: Path, reason: str = "") -> None:
        nonlocal freed
        size = _size_of(path)
        rel = path.relative_to(RUNTIME).as_posix()
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError as e:
            log(f"  WARN Qt 瘦身跳过 {rel}: {e}")
            return
        freed += size
        log(f"    - {rel}  {size / 1048576:.1f} MB" + (f"（{reason}）" if reason else ""))

    for name, reason in PYSIDE6_PRUNE_DIRS:
        target = pyside / name
        if target.exists():
            _drop(target, reason)

    for name in PYSIDE6_PRUNE_MODULES:
        for suffix in (".dll", ".pyd"):
            target = pyside / f"{name}{suffix}"
            if target.exists():
                _drop(target)

    plugins = pyside / "plugins"
    if plugins.is_dir():
        for item in sorted(plugins.iterdir()):
            if item.is_dir() and item.name not in PYSIDE6_KEEP_PLUGIN_DIRS:
                _drop(item, "Qt 插件（UI 用不到）")

    # Qt 的调试符号/源码包（pip 包偶尔带）
    for pattern in ("*.pdb", "*.so.debug"):
        for target in sorted(pyside.glob(pattern)):
            _drop(target)

    log(f"  Qt 瘦身完成：释放 {freed / 1048576:.1f} MB")


def _verify_runtime_source_paths() -> None:
    """验证 `_pth` 的 `..\\..` 生效：隔离模式下也能 import 发行根目录的 backend/ui。

    打包后的后端与 Qt UI 都是以 ``-m`` 方式跑**发行根目录**里的源码；
    而 `_pth` 让解释器进入隔离模式（不认 PYTHONPATH、不加 cwd），必须靠
    `..\\..`（runtime/_internal/venv → 发行根）把源码目录放进 sys.path。
    """
    py = RUNTIME / "python.exe"
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)       # 显式验证不依赖环境变量
    neutral = Path(tempfile.gettempdir())
    result = subprocess.run(
        [str(py), "-B", "-c",
         "import backend.main, backend.services.config_service, ui.main\n"
         "print('SRC_IMPORT_OK')"],
        cwd=str(neutral), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="ignore",
    )
    out = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0 or "SRC_IMPORT_OK" not in out:
        raise SystemExit(
            "运行时源码路径自检失败：隔离解释器 import backend/ui 失败。\n"
            f"stdout: {(result.stdout or '')[:800]}\n"
            f"stderr: {(result.stderr or '')[:1500]}\n"
            "检查 build/build_release.py 写 python312._pth 时是否包含 `..\\..`"
            "（指向发行根目录）。")
    log("  源码路径自检通过（_pth 的 ..\\.. 能 import backend / ui）")


def _verify_runtime() -> None:
    """瘦身后的导入自检：运行时必须仍能导入全部后端依赖 + 查到 DML 提供器。"""
    py = RUNTIME / "python.exe"
    if not py.exists():
        raise SystemExit(f"运行时导入自检失败：找不到解释器 {py}（runtime 步骤没跑完？）")
    script = (
        "import importlib\n"
        f"mods = {list(RUNTIME_SMOKE_IMPORTS)!r}\n"
        "bad = []\n"
        "for m in mods:\n"
        "    try:\n"
        "        importlib.import_module(m)\n"
        "    except Exception as e:\n"
        "        bad.append(f'{m}: {type(e).__name__}: {e}')\n"
        "print('BAD=' + repr(bad))\n"
        "import onnxruntime\n"
        "print('PROVIDERS=' + ','.join(onnxruntime.get_available_providers()))\n"
    )
    try:
        result = subprocess.run(
            [str(py), "-B", "-c", script], cwd=str(ROOT), capture_output=True,
            text=True, encoding="utf-8", errors="ignore",
        )
    except OSError as e:
        raise SystemExit(f"运行时导入自检失败：无法执行 {py}：{e}") from e
    out = (result.stdout or "")
    if result.returncode != 0 or "BAD=[]" not in out:
        raise SystemExit(
            "运行时瘦身后导入自检失败（删掉了运行期需要的文件？）：\n"
            f"stdout: {out[:1500]}\n"
            f"stderr: {(result.stderr or '')[:1500]}\n"
            "修复：在 build/build_release.py 的 RUNTIME_PRUNE_PATTERNS 里去掉对应项，"
            "或重新执行 runtime 步骤重建 build/runtime。")
    if "DmlExecutionProvider" not in out:
        raise SystemExit(
            "运行时瘦身后 OCR GPU 提供器缺失（DirectML）：\n" + out[:800] +
            "\n检查 onnxruntime-directml 是否完整（含 capi/DirectML.dll）。")
    log("  导入自检通过：" + ", ".join(RUNTIME_SMOKE_IMPORTS[:6]) + " 等 "
        f"{len(RUNTIME_SMOKE_IMPORTS)} 个模块 + DirectML 提供器")
    _verify_runtime_source_paths()
    _verify_qt_runtime()


_QPA_OFFSCREEN_CHECK = r"""
import os, sys
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QByteArray, QSize
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication, QLabel
app = QApplication(sys.argv)
svg = (b'<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16">'
       b'<rect width="16" height="16" fill="#4a9eff"/></svg>')
renderer = QSvgRenderer(QByteArray(svg))
if not renderer.isValid():
    raise SystemExit("SVG 渲染器不可用（QtSvg 被裁掉或插件缺失）")
pixmap = QPixmap(QSize(16, 16))
pixmap.fill(0)
painter = QPainter(pixmap)
try:
    renderer.render(painter)
finally:
    painter.end()
if pixmap.isNull():
    raise SystemExit("SVG 渲染到 QPixmap 失败")
icon = QIcon(pixmap)
if icon.isNull():
    raise SystemExit("QIcon 构造失败")
label = QLabel("xuan")
label.resize(40, 20)
print("QT_SMOKE_OK")
"""


def _verify_qt_runtime() -> None:
    """Qt 运行时自检：offscreen 起 QApplication + 用 QtSvg 渲染图标。

    这一步覆盖"砍过头"的典型故障：platforms 插件缺失（QApplication 直接崩）、
    imageformats/iconengines 被删（图标渲染不出来）、QtSvg 被误删。
    """
    py = RUNTIME / "python.exe"
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env.pop("PYTHONPATH", None)      # 用运行时自带的 site-packages，别混入构建机环境
    try:
        result = subprocess.run(
            [str(py), "-B", "-c", _QPA_OFFSCREEN_CHECK], cwd=str(ROOT), env=env,
            capture_output=True, text=True, encoding="utf-8", errors="ignore",
        )
    except OSError as e:
        raise SystemExit(f"Qt 运行时自检失败：无法执行 {py}：{e}") from e
    out = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0 or "QT_SMOKE_OK" not in out:
        raise SystemExit(
            "Qt 运行时自检失败（瘦身删过头 / 缺插件）：\n"
            f"stdout: {(result.stdout or '')[:1200]}\n"
            f"stderr: {(result.stderr or '')[:2000]}\n"
            "修复：把对应项从 build/build_release.py 的 "
            "PYSIDE6_PRUNE_DIRS / PYSIDE6_PRUNE_MODULES 挪出，或检查 "
            "PySide6/plugins/platforms/qwindows.dll 是否存在。")
    log("  Qt 自检通过（offscreen QApplication + SVG 图标渲染）")


def _ocr_models_size_text(model_dir: Path) -> str:
    """OCR 模型目录的体积摘要（写构建日志用）。"""
    total = sum(p.stat().st_size for p in model_dir.glob("*") if p.is_file())
    parts = []
    for name in ("det.onnx", "rec.onnx"):
        p = model_dir / name
        if p.is_file():
            parts.append(f"{name} {p.stat().st_size / 1048576:.1f}MB")
    return f"{', '.join(parts)}，合计 {total / 1048576:.1f}MB"


def _check_ocr_models() -> Path:
    """自检：随包分发的 OCR 模型必须齐全（det / rec / 字典）。

    ``bin/ppocrv5`` 不纳入 git，构建机若缺文件会静默打出一个「OCR 不可用」的包
    （热更新同样不带模型，用户无法自救）→ 这里直接让构建失败。
    """
    model_dir = ROOT / "bin" / "ppocrv5"
    missing = [n for n in ("det.onnx", "rec.onnx") if not (model_dir / n).is_file()]
    dicts = sorted(p for p in model_dir.glob("*.txt") if p.is_file())
    if missing or not dicts:
        raise SystemExit(
            "缺少 OCR 模型，无法组装安装包：\n"
            f"  目录: {model_dir}\n"
            f"  缺失: {missing or '无（det/rec 都在）'}"
            f"{'；字典 txt 缺失' if not dicts else ''}\n"
            "模型下载地址与校验值见 docs/ocr-models.md（模型不进 git，需本机放置）。")
    for p in [model_dir / "det.onnx", model_dir / "rec.onnx", *dicts]:
        if p.stat().st_size <= 0:
            raise SystemExit(f"OCR 模型文件为空: {p}")
    log(f"  OCR 模型自检通过：{_ocr_models_size_text(model_dir)}")
    return model_dir


def _pinned_psutil_version() -> str:
    """从 backend/requirements.txt 读取 psutil 的固定版本（构建自检用）。"""
    text = (ROOT / "backend" / "requirements.txt").read_text(encoding="utf-8")
    match = re.search(r"(?m)^psutil==(\S+)$", text)
    return match.group(1) if match else ""


def _check_runtime_psutil() -> None:
    """自检：可移植运行时里必须装好 psutil，且版本与 backend/requirements.txt 一致。

    失败信息直接给出修复命令，避免有人只改了 requirements 就打包。
    """
    pinned = _pinned_psutil_version()
    if not pinned:
        raise SystemExit(
            "backend/requirements.txt 缺少 `psutil==<版本>`：v0.18 起 System.log 依赖它")
    py = RUNTIME / "python.exe"
    if not py.exists():
        raise SystemExit(f"可移植运行时缺少解释器：{py}")
    # -B：自检不写 .pyc（否则构建机导入一次就在运行时里留下十几 MB 字节码缓存）
    result = subprocess.run(
        [str(py), "-B", "-c", "import psutil; print(psutil.__version__)"],
        cwd=str(ROOT), capture_output=True, text=True,
        encoding="utf-8", errors="ignore",
    )
    got = (result.stdout or "").strip()
    if result.returncode != 0 or got != pinned:
        raise SystemExit(
            "可移植运行时 psutil 自检失败：期望 %s，实际 %s。\n"
            "修复：.venv-build\\Scripts\\pip install psutil==%s\n"
            "stdout: %s\nstderr: %s"
            % (pinned, got or "未安装", pinned,
               (result.stdout or "").strip()[:500],
               (result.stderr or "").strip()[:1500]))
    log(f"  psutil 自检通过：{got}")


def _pinned_pyside_version() -> str:
    """从 requirements.txt 读取 PySide6-Essentials 的固定版本（构建自检用）。"""
    text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    match = re.search(r"(?m)^PySide6-Essentials==(\S+)$", text)
    return match.group(1) if match else ""


def _check_runtime_pyside() -> None:
    """自检：可移植运行时必须带 PySide6 + shiboken6（v0.18 Qt UI 的正式入口）。

    历史上 `.venv-build` 从没装过 PySide6，安装包一直是"没有 Qt"的（靠 Vue 回退），
    M8 的核心缺口就在这里 —— 这里直接让构建失败，并给出修复命令。
    """
    pinned = _pinned_pyside_version()
    if not pinned:
        raise SystemExit(
            "requirements.txt 缺少 `PySide6-Essentials==<版本>`：v0.18 起 Qt 是正式 UI")
    py = RUNTIME / "python.exe"
    if not py.exists():
        raise SystemExit(f"可移植运行时缺少解释器：{py}")
    script = ("import PySide6, shiboken6\n"
              "from PySide6 import QtCore, QtGui, QtWidgets, QtNetwork, QtSvg\n"
              "print(PySide6.__version__, shiboken6.__version__)\n")
    result = subprocess.run(
        [str(py), "-B", "-c", script], cwd=str(ROOT), capture_output=True,
        text=True, encoding="utf-8", errors="ignore",
    )
    got = (result.stdout or "").strip()
    if result.returncode != 0 or not got.startswith(pinned):
        raise SystemExit(
            "可移植运行时 PySide6 自检失败：期望 %s，实际 %s。\n"
            "修复（构建机）：.venv-build\\Scripts\\pip install PySide6-Essentials==%s shiboken6==%s\n"
            "stdout: %s\nstderr: %s"
            % (pinned, got or "未安装", pinned, pinned,
               (result.stdout or "").strip()[:500],
               (result.stderr or "").strip()[:1500]))
    log(f"  PySide6 自检通过：{got}")


def step_frontend():
    log("[1/5] 前端构建 ...")
    run(["pnpm", "build"], ROOT / "frontend")
    log("前端构建完成 -> frontend/dist")


def step_launcher():
    log("[2/5] PyInstaller 打包引导器 ...")
    if not RUNTIME.exists():
        raise SystemExit("缺少 build/runtime，请先执行 runtime 步骤")
    for d in (BUILD / "dist", BUILD / "work"):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
    run([BUILD_VENV_PY, "-m", "PyInstaller",
         "build/launcher.spec", "--distpath", "build/dist", "--workpath", "build/work"],
        ROOT)
    log("引导器打包完成 -> build/dist/Xuan")


def step_assemble():
    log("[3/5] 组装安装内容 -> build/release ...")
    if RELEASE.exists():
        shutil.rmtree(RELEASE, ignore_errors=True)
    RELEASE.mkdir(parents=True, exist_ok=True)

    src_xuan = BUILD / "dist" / "Xuan"
    if not (src_xuan / "Xuan.exe").exists():
        raise SystemExit("缺少引导器产物，请先执行 launcher 步骤")

    # 1. 引导器产物（Xuan.exe + _internal，其中 _internal/venv 为可移植 Python 运行时）
    for item in src_xuan.iterdir():
        dst = RELEASE / item.name
        if item.is_dir():
            shutil.copytree(item, dst)
        else:
            shutil.copy2(item, dst)
    log("  复制引导器产物（含 _internal/venv 可移植运行时）")

    # 2. 后端源码（热更新）
    shutil.copytree(ROOT / "backend", RELEASE / "backend",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
    log("  复制 backend 源码")

    # 2-1. Qt UI 源码（热更新）：v0.18 起 launcher 用 `python -m ui.main` 起界面，
    #      模块 + ui/resources/icons/*.svg 必须随包分发；漏了会静默回退到 Vue 界面。
    shutil.copytree(ROOT / "ui", RELEASE / "ui",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
    log("  复制 ui 源码（Qt 界面）")

    # 3. 前端构建产物（热更新；Vue 回退界面 + 资源页子窗口仍需要）
    shutil.copytree(ROOT / "frontend" / "dist", RELEASE / "frontend" / "dist")
    log("  复制 frontend/dist")

    # 4. src 必要文件（热更新）
    dst_src = RELEASE / "src"
    dst_src.mkdir(parents=True, exist_ok=True)
    for name in SRC_FILES:
        p = ROOT / "src" / name
        if p.exists():
            shutil.copy2(p, dst_src / name)
    log("  复制 src 必要文件")

    # 5. OCR 模型（随包分发，避免热更新重复下载；不纳入 git）
    #    模型文件不在版本库里，缺失时必须在构建阶段就失败 —— 否则会发出
    #    「装完 OCR 全挂」的安装包（热更新也不携带模型，用户无法自救）。
    ocr_src = _check_ocr_models()
    shutil.copytree(ocr_src, RELEASE / "bin" / "ppocrv5")
    log(f"  复制 OCR 模型（{_ocr_models_size_text(ocr_src)}）")

    # 6. 版本号随包分发（大更新/版本对比用，后端读取 _version.py）
    src_version = ROOT / "_version.py"
    if src_version.exists():
        shutil.copy2(src_version, RELEASE / "_version.py")
        log("  复制 _version.py（版本号）")
    # 6-1. 最小依赖库随包分发（大更新/版本对比用，后端读取 MIN_RELEASE_TAG）
    src_min_release_tag = ROOT / "MIN_RELEASE_TAG"
    if src_min_release_tag.exists():
        shutil.copy2(src_min_release_tag, RELEASE / "MIN_RELEASE_TAG")
        log("  复制 MIN_RELEASE_TAG（最小依赖库ReleaseTag）")

    # 6-2. 构建信息随包分发（日志启动横幅显示 commit/构建时间，launcher/backend 运行时读取 _build_info.py）
    try:
        def _git(*args):
            return subprocess.run(
                ["git", *args], cwd=str(ROOT), capture_output=True, text=True,
                timeout=10, encoding="utf-8", errors="ignore",
            )
        commit_res = _git("rev-parse", "--short", "HEAD")
        commit_short = (commit_res.stdout.strip()[:12]
                        if commit_res.returncode == 0 and commit_res.stdout.strip() else "unknown")
        branch_res = _git("rev-parse", "--abbrev-ref", "HEAD")
        branch = (branch_res.stdout.strip()
                  if branch_res.returncode == 0 and branch_res.stdout.strip() else "")
    except Exception:
        commit_short, branch = "unknown", ""
    from datetime import datetime as _dt
    build_time = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
    (RELEASE / "_build_info.py").write_text(
        "# 由 build_release.py 自动生成，请勿手动修改\n"
        f'__build_time__ = "{build_time}"\n'
        f'__commit__ = "{commit_short}"\n'
        f'__branch__ = "{branch}"\n',
        encoding="utf-8",
    )
    log("  生成 _build_info.py（commit/构建时间）")

    # 7. 用户数据目录（首次为空，运行后生成）
    (RELEASE / "config").mkdir(exist_ok=True)
    (RELEASE / "log").mkdir(exist_ok=True)
    # 8. 组装产物自检：安装包里必须同时有「Qt UI 源码 + 运行时 PySide6」，
    #    否则装出来的程序只能靠 Vue 回退界面（M8 的典型漏项）。
    _check_release_ui()
    log("组装完成 -> build/release")


def _check_release_ui() -> None:
    """组装产物自检：Qt UI 可用的最后一道闸（漏了就是"装完没界面"）。

    * 源码：``release/ui/main.py`` + ``ui/resources/icons`` 必须在；
    * 运行时：``_internal/venv/Lib/site-packages/PySide6`` 必须在；
    * 用 release 里的运行时 python 实际 import 一次 ``ui.main``（PYTHONPATH=release）。
    """
    if not (RELEASE / "ui" / "main.py").is_file():
        raise SystemExit(
            "组装产物缺少 Qt UI 源码：release/ui/main.py 不存在。\n"
            "修复：build_release.py 的 step_assemble 必须包含『复制 ui 源码』（M8）。")
    icons = RELEASE / "ui" / "resources" / "icons"
    if not icons.is_dir() or not any(icons.glob("*.svg")):
        raise SystemExit(
            f"组装产物缺少 Qt 图标资源：{icons} 为空。\n"
            "修复：确认 ui/resources/icons/*.svg 在版本库里（被 .gitignore 误删过）。")
    runtime_py = RELEASE / "_internal" / "venv" / "python.exe"
    if not runtime_py.is_file():
        raise SystemExit(f"组装产物缺少内置运行时：{runtime_py}")
    app_dir = RELEASE / "_internal" / "venv" / "Lib" / "site-packages"
    if not (app_dir / "PySide6").is_dir():
        raise SystemExit(
            "组装产物运行时缺少 PySide6：安装包将只能回退 Vue 界面。\n"
            "修复：.venv-build\\Scripts\\pip install PySide6-Essentials==%s shiboken6==%s "
            "后重跑 runtime 步骤。" % (_pinned_pyside_version(), _pinned_pyside_version()))
    env = dict(os.environ)
    env["PYTHONPATH"] = str(RELEASE)
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [str(runtime_py), "-X", "utf8", "-B", "-c",
         "import ui.main, PySide6; print('RELEASE_UI_OK', PySide6.__version__)"],
        cwd=str(RELEASE), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="ignore",
    )
    out = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0 or "RELEASE_UI_OK" not in out:
        raise SystemExit(
            "组装产物 Qt UI 自检失败（release 里 import ui.main 不通过）：\n"
            f"stdout: {(result.stdout or '')[:1200]}\n"
            f"stderr: {(result.stderr or '')[:2000]}")
    log("  Qt UI 组装自检通过（ui 源码 + PySide6 + release 内 import ui.main）")


def _read_version() -> str:
    """从 _version.py 读取版本号，失败时兜底 2.0.0。"""
    try:
        import re
        text = (ROOT / "_version.py").read_text(encoding="utf-8", errors="ignore")
        m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
        if m:
            return m.group(1)
    except Exception:
        pass
    return "2.0.0"


def _sync_iss_version(iss: Path, version: str):
    """构建前将 installer.iss 内 MyAppVersion 自动替换为当前版本号（与 _version.py 保持一致）。

    以 UTF-8 BOM 读写：Inno Setup 6 编译器识别脚本中的中文需要 BOM。
    """
    import re
    try:
        text = iss.read_text(encoding="utf-8-sig", errors="ignore")
    except Exception:
        return
    new_text = re.sub(
        r'(#define\s+MyAppVersion\s+)"[^"]*"',
        rf'\1"{version}"',
        text,
    )
    if new_text != text:
        iss.write_text(new_text, encoding="utf-8-sig")
        log(f"installer.iss MyAppVersion 已同步为 {version}")


def _find_iscc() -> str:
    """定位 Inno Setup 编译器 ISCC.exe。

    查找顺序：环境变量 ISCC → 项目内 del/bin/InnoSetup6 → 系统默认安装路径 → PATH。
    """
    candidates = []
    env = os.environ.get("ISCC")
    if env:
        candidates.append(env)
    candidates.extend([
        str(ROOT / "del" / "bin" / "InnoSetup6" / "ISCC.exe"),
        r"D:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        r"C:\Program Files\Inno Setup 6\ISCC.exe",
    ])
    for c in candidates:
        if os.path.isfile(c):
            return c
    found = shutil.which("ISCC")
    if found:
        return found
    raise SystemExit(
        "未找到 Inno Setup 编译器（ISCC.exe）。\n"
        "请安装 Inno Setup 6（https://jrsoftware.org/isdl.php），\n"
        "或设置环境变量 ISCC 指向 ISCC.exe，或将便携版放入 del/bin/InnoSetup6/。"
    )


def step_inno():
    log("[4/5] Inno Setup 打包安装程序 ...")
    out_dir = BUILD / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    iss = BUILD / "installer.iss"
    if not iss.exists():
        raise SystemExit(f"缺少 Inno Setup 脚本: {iss}")
    version = _read_version()
    _sync_iss_version(iss, version)
    iscc = _find_iscc()
    out_name = f"XuanInstaller_V{version}"
    run([
        iscc,
        f"/DMyAppVersion={version}",
        f"/DReleaseDir={RELEASE}",
        f"/DMyAppIcon={ROOT / 'src' / 'ASDS.ico'}",
        f"/O{out_dir}",
        f"/F{out_name}",
        str(iss),
    ], ROOT)
    out_file = out_dir / f"{out_name}.exe"
    if not out_file.exists():
        raise SystemExit(f"Inno Setup 未生成安装包: {out_file}")
    log("Inno Setup 完成 -> " + str(out_file))


STEPS = {
    "all": ["step_runtime", "step_frontend", "step_launcher", "step_assemble", "step_inno"],
    "runtime": ["step_runtime"],
    "frontend": ["step_frontend"],
    "launcher": ["step_launcher"],
    "assemble": ["step_assemble"],
    "inno": ["step_inno"],
}
_FNS = {
    "step_runtime": step_runtime,
    "step_frontend": step_frontend,
    "step_launcher": step_launcher,
    "step_assemble": step_assemble,
    "step_inno": step_inno,
}

USAGE = """\
Xuan Release 构建脚本
用法:  python build_release.py [steps...]
steps:
  runtime   构造可移植 Python 运行时 -> build/runtime（PyInstaller datas 来源）
  frontend  仅构建前端  pnpm build -> frontend/dist（热更新补丁用，不发 Release）
  launcher  PyInstaller 打包引导器 -> build/dist/Xuan（exe + _internal/venv）
  assemble  组装安装内容 -> build/release/
  inno      Inno Setup 打包安装程序 -> build/out/XuanInstaller_<version>.exe
  all       以上全部（默认）
示例:
  python build_release.py frontend            # 只构建前端生成 dist
  python build_release.py runtime launcher assemble inno  # 增量重打（不改前端）
  python build_release.py                     # 完整 Release
"""


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        args = ["all"]
    if any(a in ("help", "--help", "-h") for a in args):
        print(USAGE)
        sys.exit(0)
    unknown = [a for a in args if a not in STEPS]
    if unknown:
        print(f"未知步骤: {unknown}\n")
        print(USAGE)
        sys.exit(1)
    for which in args:
        for step_name in STEPS[which]:
            _FNS[step_name]()
    log("BUILD_DONE")
