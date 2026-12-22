# -*- coding: utf-8 -*-
"""发布前自检（U4/M8 打包收尾的一部分）。

在没有完整构建环境的机器上也能跑：只做**静态/轻量**检查，把"打出来才发现"的问题
提前暴露。真正的构建仍由 `build/build_release.py` 执行（它自己还有更严格的运行时
导入自检 / Qt offscreen 自检 / 组装产物自检）。

用法：
    .venv\\Scripts\\python.exe scripts\\release_check.py            # 人读输出
    .venv\\Scripts\\python.exe scripts\\release_check.py --json     # 机器读
    .venv\\Scripts\\python.exe scripts\\release_check.py --strict   # 有 WARN 也失败（发版用）
    .venv\\Scripts\\python.exe scripts\\release_check.py --skip-venv-check  # 不探测构建环境

退出码：0 = 通过（可能带 WARN）；1 = 有 FAIL；--strict 时 WARN 也算失败。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import xuan_process as xp

OK = "PASS"
WARN = "WARN"
FAIL = "FAIL"

#: 发版必须存在的文档（避免"发布说明还没写"）
REQUIRED_DOCS = (
    "docs/v18开发计划.md",
    "docs/ui-qt-full-rewrite-plan.md",
    "docs/refactor-plan-2026.md",
    "docs/release-checklist.md",
    "requirements.txt",
)

#: 构建脚本里必须保留的 M8 关键动作（防止回归成"安装包没有 Qt UI"）
BUILD_SCRIPT_MARKERS = (
    ("复制 app/", "step_assemble 必须把 app slot（backend/ui）复制进安装包"),
    ("_prune_pyside6", "运行时必须做 Qt 瘦身"),
    ("_check_runtime_pyside", "构建必须自检运行时 PySide6"),
    ("_check_release_ui", "组装产物必须自检 Qt UI 可导入"),
    ("_verify_qt_runtime", "必须做 offscreen Qt 运行时自检"),
    ("_verify_runtime_source_paths", "必须自检隔离解释器能 import 发行根的 backend/ui"),
    # 源码里的 python312._pth 内容含两个反斜杠：`..\\..`
    (r"..\\..", "python312._pth 必须包含 `..\\..`（隔离解释器找发行根源码）"),
)


@dataclass
class Check:
    id: str
    status: str
    message: str

    def to_dict(self) -> dict:
        return asdict(self)


def _ok(cid: str, message: str) -> Check:
    return Check(cid, OK, message)


def _warn(cid: str, message: str) -> Check:
    return Check(cid, WARN, message)


def _fail(cid: str, message: str) -> Check:
    return Check(cid, FAIL, message)


# ------------------------------------------------------------------ 基础信息
def _read_version(root: Path) -> str:
    path = root / "_version.py"
    if not path.is_file():
        return ""
    match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']',
                      path.read_text(encoding="utf-8", errors="ignore"))
    return match.group(1) if match else ""


def _read_min_release_tag(root: Path) -> str:
    path = root / "MIN_RELEASE_TAG"
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="ignore").strip()


def _git(root: Path, *args: str) -> tuple[int, str]:
    try:
        result = xp.run_hidden(
            ["git", *args], cwd=str(root), capture_output=True,
            text=True, timeout=15, encoding="utf-8", errors="ignore")
        return result.returncode, (result.stdout or "").strip()
    except Exception as e:                        # git 不可用/超时：按失败返回空
        return 1, str(e)


# ------------------------------------------------------------------ 各项检查
def check_version(root: Path) -> list[Check]:
    checks = []
    version = _read_version(root)
    if not version:
        checks.append(_fail("version", "_version.py 缺失或无法解析 __version__"))
    elif not re.compile(r"^\d+\.\d+\.\d+$").match(version):
        checks.append(_warn("version", f"_version.py 版本号格式不标准：{version}"))
    else:
        checks.append(_ok("version", f"_version.py = {version}"))
    tag = _read_min_release_tag(root)
    if not tag:
        checks.append(_fail("min-release-tag", "MIN_RELEASE_TAG 缺失（热更新依赖拦截要用）"))
    else:
        match = re.search(r"[vV]?(\d+\.\d+\.\d+)", tag)
        if not match:
            checks.append(_fail("min-release-tag",
                                f"MIN_RELEASE_TAG 里找不到版本号：{tag.splitlines()[0][:60]}"))
        else:
            checks.append(_ok("min-release-tag", f"MIN_RELEASE_TAG 版本 = {match.group(0)}"))
    return checks


def check_requirements(root: Path) -> list[Check]:
    path = root / "requirements.txt"
    if not path.is_file():
        return [_fail("requirements", "requirements.txt 缺失")]
    text = path.read_text(encoding="utf-8", errors="ignore")
    checks = []
    match = re.search(r"(?m)^PySide6-Essentials==(\S+)$", text)
    if match:
        checks.append(_ok("requirements-pyside6", f"PySide6-Essentials=={match.group(1)}"))
    else:
        checks.append(_fail("requirements-pyside6",
                            "requirements.txt 缺 `PySide6-Essentials==<版本>`（Qt UI 依赖）"))
    if re.search(r"(?m)^PySide6(_Addons|_Essentials)?==", text):
        checks.append(_fail("requirements-pyside6-legacy",
                            "requirements.txt 还留着旧 PySide6/PySide6_Addons 行"
                            "（会装进开发环境且与 Essentials 冲突）"))
    else:
        checks.append(_ok("requirements-pyside6-legacy", "无旧 PySide6/PySide6_Addons 残留"))
    if re.search(r"(?m)^psutil==", text):
        checks.append(_ok("requirements-psutil", "根 requirements.txt 含 psutil 固定版本"))
    else:
        # 运行期依赖以 backend/requirements.txt 为准；根 requirements.txt 是开发全量清单，
        # 没写 psutil 不算问题（构建自检读的是 backend/requirements.txt）。
        checks.append(_ok("requirements-psutil",
                          "根 requirements.txt 未列 psutil（运行期清单以 backend/requirements.txt 为准）"))
    backend_req = root / "backend" / "requirements.txt"
    if backend_req.is_file():
        backend_text = backend_req.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"(?m)^psutil==", backend_text):
            checks.append(_ok("backend-requirements-psutil", "backend/requirements.txt 有 psutil 固定版本"))
        else:
            checks.append(_fail("backend-requirements-psutil",
                                "backend/requirements.txt 缺 `psutil==`（构建自检会读它）"))
    else:
        checks.append(_fail("backend-requirements", "backend/requirements.txt 缺失"))
    return checks


def check_source_files(root: Path) -> list[Check]:
    checks = []
    required = {
        "ui/main.py": "Qt UI 入口",
        "ui/resources/icons": "Qt 图标资源目录",
        "backend/main.py": "后端入口",
        "launcher.py": "引导器",
        "src/DefaultConfig.json": "默认配置 JSON",
        "src/DefaultSetting.ini": "默认设置 ini",
        "src/ASDS.ico": "图标",
        "src/database.db": "场景资源数据库",
        "build/build_release.py": "构建脚本",
        "build/launcher.spec": "引导器 PyInstaller spec",
        "build/installer.iss": "Inno Setup 安装脚本",
    }
    for rel, desc in required.items():
        path = root / rel
        if path.exists():
            checks.append(_ok(f"file:{rel}", f"{desc} 存在"))
        else:
            checks.append(_fail(f"file:{rel}", f"{desc} 缺失：{rel}"))
    icons = root / "ui" / "resources" / "icons"
    if icons.is_dir():
        count = len(list(icons.glob("*.svg")))
        if count >= 10:
            checks.append(_ok("ui-icons", f"Qt 图标 {count} 个"))
        else:
            checks.append(_fail("ui-icons", f"Qt 图标过少（{count} 个），ui/resources/icons 可能被误删"))
    config_json = root / "src" / "DefaultConfig.json"
    if config_json.is_file():
        try:
            data = json.loads(config_json.read_text(encoding="utf-8"))
            checks.append(_ok("default-config-json", f"DefaultConfig.json 可解析（任务 {len(data.get('任务') or {})} 个）"))
        except Exception as e:
            checks.append(_fail("default-config-json", f"DefaultConfig.json 解析失败：{e}"))
    settings_ini = root / "src" / "DefaultSetting.ini"
    if settings_ini.is_file():
        text = settings_ini.read_text(encoding="utf-8", errors="ignore")
        expected = ("运行结束自动关闭模拟器", "运行结束自动关闭程序")
        missing = [k for k in expected if k not in text]
        if missing:
            checks.append(_warn("default-setting-keys", f"DefaultSetting.ini 缺新键：{missing}"))
        else:
            checks.append(_ok("default-setting-keys", "DefaultSetting.ini 含 v0.18 新增开关"))
    return checks


def check_build_script(root: Path) -> list[Check]:
    path = root / "build" / "build_release.py"
    if not path.is_file():
        return [_fail("build-script", "build/build_release.py 缺失")]
    text = path.read_text(encoding="utf-8", errors="ignore")
    checks = []
    for marker, why in BUILD_SCRIPT_MARKERS:
        if marker in text:
            checks.append(_ok(f"build-marker:{marker}", f"构建脚本含：{marker}"))
        else:
            checks.append(_fail(f"build-marker:{marker}", f"构建脚本缺 M8 关键动作（{why}）"))
    spec = root / "build" / "launcher.spec"
    if spec.is_file():
        spec_text = spec.read_text(encoding="utf-8", errors="ignore")
        if '"PySide6"' in spec_text and "excludes" in spec_text:
            checks.append(_ok("launcher-spec-thin", "launcher.spec 排除 PySide6（引导器只做薄壳）"))
        else:
            checks.append(_warn("launcher-spec-thin", "launcher.spec 未显式排除 PySide6（引导器体积可能变大）"))
    launcher = root / "launcher.py"
    if launcher.is_file():
        text = launcher.read_text(encoding="utf-8", errors="ignore")
        if "def check_qt_ui" in text:
            checks.append(_ok("launcher-qt-check", "launcher 启动前检查 Qt UI 可用性"))
        else:
            checks.append(_fail("launcher-qt-check",
                                "launcher.py 缺 check_qt_ui：打包缺 PySide6 时会没有界面（v0.18 无 Vue 回退）"))
    return checks


def check_ocr_models(root: Path) -> list[Check]:
    model_dir = root / "bin" / "ppocrv5"
    if not model_dir.is_dir():
        return [_fail("ocr-models", "bin/ppocrv5 缺失（OCR 模型不进 git，构建机需放置）")]
    checks = []
    for name in ("det.onnx", "rec.onnx"):
        path = model_dir / name
        if path.is_file() and path.stat().st_size > 0:
            checks.append(_ok(f"ocr:{name}", f"{name} {path.stat().st_size / 1048576:.1f}MB"))
        else:
            checks.append(_fail(f"ocr:{name}", f"OCR 模型缺失/为空：{path}"))
    dicts = sorted(p for p in model_dir.glob("*.txt") if p.is_file())
    if dicts:
        checks.append(_ok("ocr:dict", f"字典 {len(dicts)} 个"))
    else:
        checks.append(_fail("ocr:dict", "OCR 字典 txt 缺失"))
    return checks


def check_qt_only_no_frontend(root: Path) -> list[Check]:
    """v0.18 Qt-only 收口检查：无 Vue 回退，安装包/构建脚本不携带 frontend。"""
    checks: list[Check] = []
    launcher = root / "launcher.py"
    if launcher.is_file():
        text = launcher.read_text(encoding="utf-8", errors="ignore")
        bad = [marker for marker in ("vue_ready", "回退 Vue 界面", "import webview")
               if marker in text]
        if bad:
            checks.append(_fail("no-vue-fallback",
                                f"launcher.py 仍含 Vue 回退痕迹（{', '.join(bad)}）："
                                "v0.18 无 Vue 回退，Qt 不可用应直接报错"))
        else:
            checks.append(_ok("no-vue-fallback",
                              "launcher.py 无 Vue 回退（Qt 不可用时直接失败）"))
    build_script = root / "build" / "build_release.py"
    if build_script.is_file():
        text = build_script.read_text(encoding="utf-8", errors="ignore")
        if "step_frontend" in text or "frontend/dist" in text:
            checks.append(_fail("no-frontend-carry",
                                "build_release.py 仍构建/复制 frontend（v0.18 不再携带）"))
        else:
            checks.append(_ok("no-frontend-carry",
                              "构建脚本不构建/不复制 frontend（Qt-only）"))
    installer = root / "build" / "installer.iss"
    if installer.is_file():
        text = installer.read_text(encoding="utf-8", errors="ignore")
        # 只查真正的安装/卸载条目（注释里提到 frontend 不算）
        if "{app}\\frontend" in text or "frontend\\dist" in text:
            checks.append(_fail("installer-no-frontend",
                                "installer.iss 仍包含 frontend 安装条目（v0.18 不携带）"))
        else:
            checks.append(_ok("installer-no-frontend",
                              "安装包不含 frontend 条目"))
    return checks


def check_build_env(root: Path, skip: bool = False) -> list[Check]:
    if skip:
        return [_warn("build-venv", "已跳过构建环境检查（--skip-venv-check）")]
    checks = []
    venv_py = root / ".venv-build" / "Scripts" / "python.exe"
    if not venv_py.is_file():
        return [_fail("build-venv", ".venv-build 缺失（构建环境，需按 docs 创建并安装依赖）")]
    checks.append(_ok("build-venv", ".venv-build 存在"))
    site = root / ".venv-build" / "Lib" / "site-packages"
    if (site / "PySide6").is_dir():
        checks.append(_ok("build-venv-pyside6", ".venv-build 已装 PySide6"))
    else:
        checks.append(_fail("build-venv-pyside6",
                            ".venv-build 缺 PySide6（安装包会没有 Qt UI）："
                            ".venv-build\\Scripts\\pip install PySide6-Essentials==<pin> shiboken6==<pin>"))
    if (site / "PyInstaller").is_dir():
        checks.append(_ok("build-venv-pyinstaller", ".venv-build 已装 PyInstaller"))
    else:
        checks.append(_fail("build-venv-pyinstaller", ".venv-build 缺 PyInstaller"))
    pinned = ""
    req = root / "requirements.txt"
    if req.is_file():
        match = re.search(r"(?m)^PySide6-Essentials==(\S+)$",
                          req.read_text(encoding="utf-8", errors="ignore"))
        pinned = match.group(1) if match else ""
    try:
        result = xp.run_hidden(
            [str(venv_py), "-B", "-c",
             "import backend.core.wmi_compat as _w; _w.install_wmi_fallback()\n"
                "import PySide6, shiboken6, PyInstaller; print(PySide6.__version__)"],
            cwd=str(root), capture_output=True, text=True, timeout=60,
            encoding="utf-8", errors="ignore")
        out = (result.stdout or "").strip()
        if result.returncode == 0:
            if pinned and not out.startswith(pinned):
                checks.append(_fail("build-venv-pyside6-version",
                                    f"PySide6 版本不一致：requirements={pinned}，实际={out}"))
            else:
                checks.append(_ok("build-venv-pyside6-version", f"PySide6 {out} 可导入"))
        else:
            checks.append(_fail("build-venv-import",
                                "构建环境导入自检失败："
                                + ((result.stderr or "")[-400:] or out[-400:])))
    except Exception as e:
        checks.append(_fail("build-venv-import", f"构建环境导入自检异常：{e}"))
    return checks


def check_docs(root: Path) -> list[Check]:
    missing = [rel for rel in REQUIRED_DOCS if not (root / rel).is_file()]
    if missing:
        return [_fail("docs", f"缺少文档：{missing}")]
    return [_ok("docs", f"必需文档齐全（{len(REQUIRED_DOCS)} 份）")]


def check_git(root: Path) -> list[Check]:
    checks = []
    code, branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if code != 0:
        return [_warn("git", "不是 git 仓库或 git 不可用，跳过发版分支检查")]
    checks.append(_ok("git-branch", f"当前分支：{branch}"))
    code, status = _git(root, "status", "--porcelain")
    if code == 0 and status:
        checks.append(_warn("git-clean", "工作区有未提交改动（发版前应提交干净）"))
    else:
        checks.append(_ok("git-clean", "工作区干净"))
    code, tags = _git(root, "tag", "--list", "v0.18.*")
    if code == 0 and tags:
        checks.append(_ok("git-tags", f"本地 v0.18.* tag：{', '.join(tags.splitlines())}"))
    else:
        checks.append(_warn("git-tags", "本地没有 v0.18.* tag（发版要打 tag；推送只能由用户执行）"))
    code, describe = _git(root, "describe", "--tags", "--always")
    if code == 0 and describe:
        checks.append(_ok("git-describe", f"git describe = {describe}"))
    return checks


#: 所有检查（顺序即输出顺序）
CHECKERS = (
    ("version", check_version),
    ("requirements", check_requirements),
    ("source", check_source_files),
    ("build-script", check_build_script),
    ("ocr", check_ocr_models),
    ("qt-only", check_qt_only_no_frontend),
    ("docs", check_docs),
    ("git", check_git),
)


def run_checks(root: Path | str = ROOT, *, skip_venv_check: bool = False) -> list[Check]:
    """跑全部检查并返回结果列表（顺序稳定，测试/CI 用）。"""
    root = Path(root)
    results: list[Check] = []
    for _name, checker in CHECKERS:
        try:
            results.extend(checker(root))
        except Exception as e:                    # 单个检查器异常不掩盖其它结果
            results.append(_fail(_name, f"检查器异常：{type(e).__name__}: {e}"))
    results.extend(check_build_env(root, skip=skip_venv_check))
    return results


def summarize(results: list[Check]) -> dict:
    counts = {OK: 0, WARN: 0, FAIL: 0}
    for item in results:
        counts[item.status] = counts.get(item.status, 0) + 1
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xuan 发布前自检")
    parser.add_argument("--root", default=str(ROOT), help="项目根目录（默认脚本上一级）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--strict", action="store_true", help="WARN 也算失败（发版用）")
    parser.add_argument("--skip-venv-check", action="store_true",
                        help="跳过 .venv-build 探测（只做源码/脚本检查）")
    args = parser.parse_args(argv)

    results = run_checks(args.root, skip_venv_check=args.skip_venv_check)
    counts = summarize(results)
    if args.json:
        print(json.dumps({"ok": counts[FAIL] == 0 and (not args.strict or counts[WARN] == 0),
                          "counts": counts,
                          "checks": [item.to_dict() for item in results]},
                         ensure_ascii=False, indent=2))
    else:
        for item in results:
            print(f"[{item.status:4}] {item.id:32} {item.message}")
        print(f"\n汇总：PASS={counts[OK]} WARN={counts[WARN]} FAIL={counts[FAIL]}")
        if counts[FAIL]:
            print("存在 FAIL 项，按上面的提示修复后再发版。")
        elif counts[WARN]:
            print("没有 FAIL；WARN 项建议在发版前逐条确认（--strict 会把 WARN 当失败）。")
        else:
            print("全部通过。")
    failed = counts[FAIL] > 0 or (args.strict and counts[WARN] > 0)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
