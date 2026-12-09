"""更新链路服务（阶段 3.4 后半）

本模块承载"更新"相关的**知识与非路由逻辑**，路由只做参数映射：

- 更新源平台配置（GitHub / Gitee 双源与 auto 降级顺序）
- PAT 读取与请求头构造（`platform_headers` / `github_pat_configured`）
- 版本/Release 地址工具（`api_url` / `get_releases_url`）
- 更新进度状态（`UPDATE_STATUS` + `set_update_status` / `update_status_snapshot`）
- TLS 校验开关常量 `UPDATE_VERIFY_TLS`

分层：`api → services` 允许；本模块不依赖 api。
`api/utils/common.py` 以同名再导出（状态字典为**同一对象**），
`api/utils/update.py` 的路由继续复用这些名字，既有测试 patch 目标不受影响。

后续（下一轮）：把 `check_update`（提交历史比对）、`_verify_update_integrity`、
`_do_apply_update` / `_do_apply_release_update`（下载安装链路）也迁到本模块。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import threading
from datetime import datetime
from pathlib import Path
from typing import Optional
import zipfile

import requests

from backend.core.version_info import (
    allowed_branches,
    branch_allowed,
    client_line,
    default_branch_for_line,
    is_major_minor_update,
    line_eol_note,
    read_client_version,
    read_min_release_tag,
    version_gt,
)
from backend.services.update_packages import (
    PACKAGE_DIR_NAME,
    prune_packages,
    save_package,
    snapshot_overwritten_files,
)
from backend.utils import get_real_path

logger = logging.getLogger("UpdateService")

# ===== 仓库与分支 =====
GITHUB_OWNER = "XBJF-X"
GITHUB_REPO = "Xuan-s-UltilityAutoNaruto"
# 默认更新分支（v0.17 线的稳定分支）。**实际默认值按客户端版本线计算**：
# v0.17 → v17，v0.18 → v18（见 core/version_info.LINE_BRANCHES）。
# 该常量保留给「v17 线未知/兜底」与既有调用点、测试断言使用。
DEFAULT_BRANCH = "v17"
# 兼容既有再导出（backend/api/utils/common.py → `_BRANCH`）与测试断言的常量名
BRANCH = DEFAULT_BRANCH

# 大更新：GitHub Release 安装包资产名前缀
INSTALLER_ASSET_PREFIX = "XuanInstaller_V"

# 本 commit 需要的最旧依赖库 ReleaseTag（根目录 MIN_RELEASE_TAG 文件，随 commit 提交）
# 依赖库（OCR 模型/DLL 等）随 Release 安装包分发、热更新不携带；本地 _version.py
# 低于该版本时，检查更新将提示用户前往 Release 下载完整安装包。
# 文件名常量的唯一实现见 core/version_info。

# ===== 更新源平台配置（GitHub + Gitee 双源） =====
# Gitee OpenAPI（gitee.com/api/v5）的 branches/commits 响应结构与 GitHub 兼容（已实测），
# releases/latest 在未发布时返回 404（按"无 release"处理）；zipball 走 archive 直链匿名下载。
PLATFORM_GITHUB = {
    "key": "github",
    "label": "GitHub",
    "owner": GITHUB_OWNER,
    "repo": GITHUB_REPO,
    "api_base": "https://api.github.com/repos",
    "headers": {"Accept": "application/vnd.github+json"},
    "zip_url": "https://codeload.github.com/{owner}/{repo}/zip/refs/heads/{branch}",
    "zip_commit_url": "https://codeload.github.com/{owner}/{repo}/zip/{ref}",
    "releases_url": "https://github.com/{owner}/{repo}/releases",
}
PLATFORM_GITEE = {
    "key": "gitee",
    "label": "Gitee",
    "owner": "xuan-bu-jiu-fei",
    "repo": "Xuan-s-UltilityAutoNaruto",
    "api_base": "https://gitee.com/api/v5/repos",
    "headers": {},
    "zip_url": "https://gitee.com/{owner}/{repo}/repository/archive/{branch}.zip",
    "zip_commit_url": "https://gitee.com/{owner}/{repo}/repository/archive/{ref}.zip",
    "releases_url": "https://gitee.com/{owner}/{repo}/releases",
}
PLATFORMS = {"github": PLATFORM_GITHUB, "gitee": PLATFORM_GITEE}
# auto 时按此顺序尝试（github 优先；失败自动降级 gitee 兜底）
AUTO_PLATFORM_ORDER = ("github", "gitee")

# ===== 更新进度状态（前端轮询） =====
UPDATE_STATUS: dict = {
    "running": False,
    "mode": "",            # update / rollback（前端据此切换文案）
    "branch": "",          # 本次热更新拉取的分支（空 = 默认分支）
    "target_sha": "",      # 本次操作的目标提交
    "phase": "",          # downloading / extracting / replacing / writing-version / done / error
    "percent": 0,
    "message": "",
    "error": "",
    "output": None,       # 更新解压根目录
}
STATUS_LOCK = threading.Lock()

# 更新链路必须校验 TLS 证书：旧实现全部 `verify=False`，而热更新会下载 zip →
# 解压 → 覆盖 backend/ 与 frontend/dist → 写 restart 请求触发重启；关闭证书校验
# 意味着任何能劫持 DNS/代理/局域网的人都能让客户端执行任意代码。
# 保留常量便于企业内网/自签代理场景显式调整（改这里即可，不要散落 verify=）。
UPDATE_VERIFY_TLS = True


def set_update_status(**kwargs) -> None:
    """更新更新进度状态（原 `_set_update_status`）"""
    with STATUS_LOCK:
        UPDATE_STATUS.update(kwargs)


def update_status_snapshot() -> dict:
    """读取更新进度快照（`GET /update-status` 的逻辑）"""
    with STATUS_LOCK:
        return dict(UPDATE_STATUS)


def get_update_source() -> str:
    """读取 [助手设置] 更新源：github / gitee / auto（默认 auto）。"""
    try:
        from backend.services.settings_service import SettingsService
        value = (SettingsService().get("助手设置", "更新源") or "").strip().lower()
        if value in PLATFORMS:
            return value
    except Exception as e:
        logger.debug("读取更新源设置失败，按 auto 处理: %s", e)
    return "auto"


def get_github_pat() -> str:
    """读取 [助手设置] GithubPAT（默认为空 = 匿名调用）。

    GitHub 对未认证请求限流很严（匿名 60 次/小时/IP），多人共用出口 IP 时
    「检查更新」很容易被 403 限流。填 PAT 后带 ``Authorization`` 头即可把额度
    提升到 5000 次/小时。空值/读取失败一律视为未配置。

    注意：本函数的返回值**绝不允许**写入日志或接口响应。
    """
    try:
        from backend.services.settings_service import SettingsService
        return (SettingsService().get("助手设置", "GithubPAT") or "").strip()
    except Exception as e:
        logger.debug("读取 GithubPAT 失败，按未配置处理: %s", e)
        return ""


def platform_headers(platform: dict) -> dict:
    """构造请求头：GitHub 平台在配置了 PAT 时附加认证头。

    Gitee 走匿名（其 OpenAPI 无需 token 即可读公开仓库），只有 GitHub 需要。
    """
    headers = dict(platform.get("headers") or {})
    if platform.get("key") == "github":
        pat = get_github_pat()
        if pat:
            headers["Authorization"] = f"Bearer {pat}"
    return headers


def github_pat_configured() -> bool:
    """当前是否已配置 GitHub PAT（供状态展示，不泄露 token 本身）。"""
    return bool(get_github_pat())


def select_platforms() -> list:
    """按优先级返回更新源平台列表（auto = github 优先、gitee 兜底）。"""
    source = get_update_source()
    if source in PLATFORMS:
        return [PLATFORMS[source]]
    return [PLATFORMS[key] for key in AUTO_PLATFORM_ORDER if key in PLATFORMS]


def api_url(platform: dict, path: str) -> str:
    return f"{platform['api_base']}/{platform['owner']}/{platform['repo']}/{path}"


def get_releases_url(platform: dict = None) -> str:
    pf = platform or select_platforms()[0]
    return pf["releases_url"].format(owner=pf["owner"], repo=pf["repo"])


# ============================================================
# 检查更新（版本比对 + 云端提交历史）
# ============================================================

def check_full_update(local_version: str, platform: dict = None) -> dict:
    """查询更新源最新 Release，判断是否存在需要走安装包的大更新。

    按更新源配置依次尝试平台；某平台未发布 Release（404）时降级到下一个平台；
    全部平台均无 Release 时视为"无大更新"（has_update=False），不阻塞热更新检查。
    """
    platforms = [platform] if platform else select_platforms()
    tried = []
    for pf in platforms:
        tried.append(pf["label"])
        try:
            resp = requests.get(
                api_url(pf, "releases/latest"),
                headers=platform_headers(pf), verify=UPDATE_VERIFY_TLS, timeout=15,
            )
            if resp.status_code == 404:
                continue  # 该平台尚未发布 Release，降级尝试下一个平台
            if resp.status_code != 200:
                continue
            rel = json.loads(resp.content.decode("utf-8"))
            tag = str(rel.get("tag_name", ""))
            version = tag.lstrip("vV")
            asset = None
            for a in rel.get("assets", []) or []:
                name = str(a.get("name", ""))
                if name.lower().startswith(INSTALLER_ASSET_PREFIX.lower()) and name.lower().endswith(".exe"):
                    asset = a
                    break
            # 仅 major/minor 提升才触发大更新；同 minor 的 PATCH 级 Release 走热更新
            has_update = (
                bool(asset)
                and bool(local_version)
                and version_gt(version, local_version)
                and is_major_minor_update(version, local_version)
            )
            return {
                "ok": True,
                "has_update": has_update,
                "tag": tag,
                "version": version,
                "name": str(rel.get("name") or tag),
                "published_at": rel.get("published_at"),
                "body": (rel.get("body") or "").strip(),
                "local_version": local_version,
                "asset": {
                    "name": str(asset.get("name")),
                    "size": int(asset.get("size") or 0),
                    "download_url": str(asset.get("browser_download_url")
                                        or asset.get("download_url") or ""),
                    "digest": str(asset.get("digest") or ""),
                } if asset else None,
                "source": pf["label"],
            }
        except Exception as e:
            logger.debug("查询 %s Release 失败（尝试下一个平台）: %s", pf.get("label"), e)
            continue
    return {
        "ok": True, "has_update": False,
        "tag": "", "version": "", "name": "",
        "published_at": "", "body": "", "local_version": local_version,
        "asset": None, "source": " / ".join(tried) or "none",
    }


def _commit_payload(c: dict) -> dict:
    """把 GitHub/Gitee 提交对象压成前端展示结构。

    ``message`` 取首行用于列表展示，``full_message`` 保留完整提交消息
    （前端提交项悬浮提示用；多行提交说明在列表里会被省略号截断）。
    """
    raw = (c.get("commit", {}).get("message") or "")
    commit_meta = c.get("commit", {})
    return {
        "sha": c["sha"],
        "short_sha": c["sha"][:7],
        "message": raw.splitlines()[0] if raw.strip() else "",
        "full_message": raw.strip(),
        "date": commit_meta.get("committer", {}).get("date", ""),
        "author": (commit_meta.get("author", {}).get("name") or ""),
    }


def check_update(branch: Optional[str] = None) -> dict:
    """检查更新：对比本地 version.json 与更新源分支，返回云端提交历史。

    :param branch: 目标分支；空/None = ``DEFAULT_BRANCH``（v17 稳定分支）。
        前端更新窗口可显式指定 dev 等测试分支，非法分支名直接拒绝。
    """
    current_sha = read_local_sha()
    # 本地版本：既用于大更新/依赖库版本判定，也随响应返回供前端展示（各分支都要带上）
    local_version = read_client_version()
    # 版本线闸门：v0.17 客户端只能拉 v17，v0.18 客户端只能拉 v18/dev
    line = client_line(local_version)
    meta = client_update_meta(line)
    raw_branch = str(branch or "").strip()
    selected_branch, branch_error = resolve_branch(raw_branch, line)
    if branch_error:
        return {"ok": False, "local_version": local_version,
                "branch": raw_branch[:100],
                "message": branch_error, **meta}
    try:
        # 按更新源配置依次尝试平台（auto = github 优先、gitee 兜底），分支请求成功即使用该平台
        used_platform = None
        latest_sha = latest_message = ""
        commits = []
        current_commit = None
        for pf in select_platforms():
            try:
                resp = requests.get(
                    api_url(pf, f"branches/{selected_branch}"),
                    headers=platform_headers(pf), verify=UPDATE_VERIFY_TLS, timeout=15,
                )
            except Exception as e:
                logger.debug("分支请求失败（尝试下一个平台）: %s", e)
                continue
            if resp.status_code != 200:
                continue
            used_platform = pf
            branch_data = json.loads(resp.content.decode("utf-8"))
            latest_sha = branch_data["commit"]["sha"]
            latest_message = branch_data["commit"]["commit"]["message"]

            # 提交历史
            try:
                commits_resp = requests.get(
                    api_url(pf, "commits"),
                    params={"sha": selected_branch, "per_page": 20},
                    headers=platform_headers(pf), verify=UPDATE_VERIFY_TLS, timeout=15,
                )
                if commits_resp.status_code == 200:
                    for c in json.loads(commits_resp.content.decode("utf-8")):
                        commits.append(_commit_payload(c))
            except Exception as e:
                # 提交历史属展示信息：失败不阻断检查更新，仅留痕
                logger.debug("拉取提交历史失败: %s", e)

            # 本地提交详情（云端历史中没有时按 sha 单独拉取）
            if current_sha:
                for c in commits:
                    if c["sha"] == current_sha:
                        current_commit = c
                        break
                if not current_commit:
                    try:
                        c_resp = requests.get(
                            api_url(pf, f"commits/{current_sha}"),
                            headers=platform_headers(pf), verify=UPDATE_VERIFY_TLS, timeout=15,
                        )
                        if c_resp.status_code == 200:
                            c = json.loads(c_resp.content.decode("utf-8"))
                            current_commit = _commit_payload(c)
                    except Exception as e:
                        logger.debug("拉取本地提交详情失败: %s", e)
            break  # 分支请求成功即使用该平台

        if used_platform is None:
            logger.warning("检查更新失败：更新源（GitHub/Gitee）均不可达")
            return {"ok": False, "local_version": local_version,
                    "branch": selected_branch,
                    "message": "检查更新失败：更新源（GitHub/Gitee）均不可达",
                    **meta}

        has_update = current_sha is None or current_sha != latest_sha

        # 大更新检查：更新源 Releases/latest 版本对比（依赖库/正式版本走安装包）
        full = check_full_update(local_version, used_platform)
        full_update = bool(full.get("ok") and full.get("has_update"))

        # 依赖库版本检查：本 commit 需要的最旧 ReleaseTag（根目录 MIN_RELEASE_TAG）
        # 热更新只替换代码、不替换 _version.py（随安装包分发）。若本地版本低于本 commit
        # 所需版本，说明缺少对应安装包中的依赖库（OCR 模型/DLL 等），必须走 Release 更新。
        required_tag, required_version = read_min_release_tag()
        deprecate = (
            bool(required_version)
            and bool(local_version)
            and version_gt(required_version, local_version)
        )
        if deprecate:
            full_update = True
            if full.get("ok"):
                full["has_update"] = True
                # 云端最新 Release 仍低于本 commit 所需版本时（所需 Release 尚未发布），
                # 置空 asset，前端改为引导用户前往 Release 页面手动下载
                if full.get("version") and version_gt(required_version, full["version"]):
                    full["asset"] = None
            else:
                full = {
                    "ok": True, "has_update": True, "tag": required_tag,
                    "version": required_version, "name": required_tag,
                    "published_at": "", "body": "", "local_version": local_version,
                    "asset": None,
                }
            full["deprecated"] = True
            full["required_tag"] = required_tag
            full["required_version"] = required_version
            full["release_url"] = get_releases_url(used_platform)

        # 有大更新时优先大更新（Release 包含全部变更）；否则走热更新
        update_type = "full" if full_update else ("hot" if has_update else "none")
        if full_update:
            if deprecate:
                message = (
                    f"当前版本 {local_version} 过低，本版本需要 {required_tag} 及以上的"
                    f"完整安装包（含依赖库），请前往 Release 更新"
                )
            else:
                message = f"检测到新版本 {full.get('version')}（正式版更新，需安装新版本）"
        elif has_update:
            message = f"检测到新版本：{latest_message}"
        else:
            message = "当前已是最新版本"
        return {
            "ok": True,
            "has_update": has_update or full_update,
            "update_type": update_type,
            "branch": selected_branch,
            "local_version": local_version,
            "current_sha": current_sha,
            "latest_sha": latest_sha,
            "latest_message": latest_message,
            "current_commit": current_commit,
            "commits": commits,
            "full": full,
            "message": message,
            **meta,
        }
    except Exception as e:
        logger.error("检查更新出错: %s", e, exc_info=e)
        return {"ok": False, "local_version": local_version,
                "branch": selected_branch,
                "message": f"检查更新出错：{e}", **meta}


def read_local_sha() -> Optional[str]:
    """读取本地 version.json 的提交 sha（缺失/异常返回 None）"""
    try:
        vf = Path(get_real_path("version.json"))
        if vf.exists():
            with open(vf, "r", encoding="utf-8") as f:
                return json.load(f)["commit"]["sha"]
    except Exception as e:
        logger.debug("读取本地 version.json 失败: %s", e)
    return None


def write_restart_request(mode: str, installer: str = "") -> bool:
    """写重启请求文件（launcher 轮询识别），用于更新完成后程序自动重启。

    mode: hot  = 热更新完成，重启当前程序
          full = 大更新，使用安装包静默安装后重启
    """
    try:
        req = {
            "mode": mode,
            "installer": installer,
            "ts": datetime.now().isoformat(timespec="seconds"),
        }
        log_dir = Path(get_real_path("log"))
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / "restart_request.json", "w", encoding="utf-8") as f:
            json.dump(req, f, ensure_ascii=False, indent=2)
        logger.info("已写入重启请求: %s", req)
        return True
    except Exception as e:
        logger.warning("写入重启请求失败: %s", e)
        return False


def backup_for_hot_update(project_root: Path):
    """热更新替换前备份 backend + frontend/dist 到 .update_backup（失败可回滚）。"""
    try:
        backup_dir = project_root / ".update_backup"
        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
        backup_dir.mkdir(parents=True, exist_ok=True)
        for rel in ("backend", "frontend/dist"):
            src = project_root / rel
            if src.exists():
                dst = backup_dir / rel
                if src.is_dir():
                    shutil.copytree(src, dst)
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
        logger.info("热更新前已备份 backend / frontend/dist 到 .update_backup")
        return backup_dir
    except Exception as e:
        logger.warning("热更新备份失败（继续更新，无回滚保护）: %s", e)
        return None


def restore_hot_update_backup(project_root: Path, backup_dir: Path | None,
                              planned_relpaths: list[str]) -> tuple[int, list[str]]:
    """失败自动还原：只回滚本次更新清单里、且备份中存在的文件。

    - 备份里没有的目标（本次新增文件）→ 删除，避免半新半旧；
    - 备份里有的目标 → copy2 回原路径；
    - 返回 (还原数, 失败列表)；调用方负责把失败信息写进错误状态。
    """
    if backup_dir is None:
        return 0, ["没有 .update_backup（更新前备份失败）"]
    restored = 0
    failed: list[str] = []
    for rel_text in planned_relpaths:
        rel = Path(rel_text)
        src = backup_dir / rel
        dst = project_root / rel
        try:
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                restored += 1
            elif dst.is_file() and (rel.parts and rel.parts[0] == "backend"):
                # 本次新增的 backend 文件：旧版本没有，回滚时删除
                dst.unlink()
                restored += 1
        except Exception as e:
            failed.append(f"{rel_text}（{type(e).__name__}: {e}）")
    # database.db 走独立 .bak（不在 backend 备份里）；只有本次更新包含它才回滚
    bak = project_root / "src" / "database.db.bak"
    if "src/database.db" in planned_relpaths and bak.is_file():
        try:
            shutil.copy2(bak, project_root / "src" / "database.db")
            restored += 1
        except Exception as e:
            failed.append(f"src/database.db（{type(e).__name__}: {e}）")
    return restored, failed


# ============================================================
# 应用更新（后台线程 + 进度轮询）
# ============================================================
UPDATE_EXCLUDE_DIRS = {
    ".git", "log", "config", "frontend_node_modules", ".venv", "__pycache__",
    "release", "test_scene", "image", ".idea", "node_modules",
    "del", ".update_tmp", ".update_backup", ".rollback_tmp", PACKAGE_DIR_NAME,
}
UPDATE_EXCLUDE_FILES = {".clineignore"}

_SHA_SUFFIX_RE = re.compile(r"-(?P<sha>[0-9a-f]{7,40})$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
# 分支名白名单：只允许单段简单名字（v17 / dev / master / feature-x）。
# 不含 "/"：该值会拼进 `branches/{branch}` 与 zip URL 的 path，
# 允许路径分隔符会把请求拼到别的地址上（注入）。
_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def normalize_target_sha(value) -> Optional[str]:
    """校验并规范化前端传来的目标提交 SHA；非法值返回 None。

    只允许 7~40 位十六进制：该值会拼进下载 URL，必须严格校验（防注入/误传）。
    """
    text = str(value or "").strip()
    if not text:
        return None
    if not _COMMIT_SHA_RE.fullmatch(text):
        logger.warning("拒绝非法的目标提交 SHA: %r", text[:80])
        return None
    return text.lower()


def normalize_branch(value) -> Optional[str]:
    """校验并规范化前端传来的更新分支名。

    :return: 空字符串 = 未指定（调用方回退 ``DEFAULT_BRANCH``）；非法返回 None。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if (not _BRANCH_NAME_RE.fullmatch(text)
            or ".." in text or text.endswith(".lock")):
        logger.warning("拒绝非法的更新分支名: %r", text[:80])
        return None
    return text


# ============================================================
# 版本线闸门（v0.17 / v0.18 隔离，见 core/version_info 的说明）
# ============================================================

# 前端下拉展示用的分支标签（顺序即展示顺序）
_BRANCH_LABELS = {
    "v17": "v17（稳定分支）",
    "v18": "v18（稳定分支）",
    "dev": "dev（开发者测试）",
}


def default_branch(line: Optional[str] = None) -> str:
    """当前版本线的默认更新分支（未知线回退 ``DEFAULT_BRANCH``）。"""
    return default_branch_for_line(line)


def branch_options(line: Optional[str] = None) -> list[dict]:
    """当前版本线允许的分支（前端下拉直接消费，不再硬编码）。"""
    return [{"label": _BRANCH_LABELS.get(b, b), "value": b}
            for b in allowed_branches(line)]


def client_update_meta(line: Optional[str] = None) -> dict:
    """随 check-update 一起返回的"版本线"元信息（失败分支也要带）。"""
    key = client_line() if line is None else line
    note = line_eol_note(key)
    return {
        "client_line": key,
        "line": key,
        "line_default": default_branch(key),
        "branch_options": branch_options(key),
        "line_eol": bool(note),
        "line_eol_note": note,
    }


def resolve_branch(value, line: Optional[str] = None) -> tuple[str, str]:
    """把前端传入的分支解析成"本线可用的分支"。

    Returns:
        ``(branch, error)``：``error`` 非空表示拒绝（跨线/非法），调用方直接返回错误；
        未指定分支时回退到本线默认分支。
    """
    normalized = normalize_branch(value)
    if normalized is None:
        return "", f"非法的分支名：{str(value or '')[:40]}"
    selected = normalized or default_branch(line)
    if not branch_allowed(selected, line):
        current = client_line() if line is None else line
        allowed = " / ".join(allowed_branches(line))
        return "", (f"当前客户端版本线为 {current or '未知'}，只允许更新分支 {allowed}；"
                    f"拒绝跨线拉取 {selected}")
    return selected, ""


def _file_sha256(path: Path) -> str:
    """计算文件 sha256（分块读取，避免大文件占用内存）。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_replaced_files(project_root: Path, expected: dict[str, str]) -> None:
    """校验热更新是否真的覆盖了全部目标文件（内容一致、无遗漏）。

    :param project_root: 安装/开发根目录
    :param expected: ``{相对路径(posix): 源文件 sha256}``
    :raises RuntimeError: 任一文件缺失或 sha256 不一致（version.json 不得更新）

    只有本函数通过后调用方才允许写 version.json —— 这是「本地版本记录必须
    与实际文件一致」的保证：复制失败、被占用、被杀软拦截等情况下，宁可保留
    旧版本记录（下次仍会提示更新），也不能谎报已是最新。
    """
    missing: list[str] = []
    mismatched: list[str] = []
    for rel, expected_sha in expected.items():
        dst = project_root / rel
        if not dst.is_file():
            missing.append(rel)
            continue
        try:
            actual = _file_sha256(dst)
        except Exception as e:
            mismatched.append(f"{rel}（读取失败：{e}）")
            continue
        if actual != expected_sha:
            mismatched.append(f"{rel}（期望 {expected_sha[:8]}，实际 {actual[:8]}）")
    if missing or mismatched:
        problems = []
        if missing:
            problems.append(f"缺失 {len(missing)} 个：" + "、".join(missing[:5]))
        if mismatched:
            problems.append(f"内容不一致 {len(mismatched)} 个：" + "、".join(mismatched[:5]))
        raise RuntimeError(
            "更新文件校验失败（version.json 未更新）：" + "；".join(problems))
    logger.info("更新文件校验通过：%d 个文件均已覆盖且内容一致", len(expected))


def write_version_json(commit_sha: str, branch: Optional[str] = None) -> None:
    """写入 version.json（仅在文件替换与校验全部成功后调用）。

    额外写入 ``updated_by/updated_at``：安装目录里可能残留旧版遗留的
    version.json（例如切换分支前的 master SHA）。读取端据此判断该记录是否
    来自热更新，避免把过期 SHA 当成实时版本。
    ``branch`` 记录本次拉取的分支（v17/dev...），便于排查「当前代码来自哪个分支」。
    """
    vf = Path(get_real_path("version.json"))
    payload = {
        "commit": {"sha": commit_sha},
        "branch": branch or default_branch(),
        "line": client_line(),
        "updated_by": "hot-update",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    with open(vf, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    logger.info("version.json 已更新为提交 %s", commit_sha[:7])


def refresh_build_info(commit_sha: str, branch: Optional[str] = None) -> None:
    """安装版存在 ``_build_info.py`` 时同步刷新其 commit/构建时间。

    ``_build_info.py`` 是打包快照，热更新不会自动重写；旧版启动横幅因此永远
    显示构建时的 commit。这里在更新成功后一并刷新（开发模式没有该文件，跳过）。
    """
    try:
        path = Path(get_real_path("_build_info.py"))
        if not path.exists():
            return
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        path.write_text(
            "# 由 build_release.py 自动生成，请勿手动修改\n"
            f'__build_time__ = "{now}"\n'
            f'__commit__ = "{commit_sha}"\n'
            f'__branch__ = "{branch or default_branch()}"\n',
            encoding="utf-8",
        )
        logger.info("_build_info.py 已刷新为提交 %s", commit_sha[:7])
    except Exception as e:
        # 横幅信息不是更新成败的关键：记录 WARNING 并继续（version.json 已更新）
        logger.warning("刷新 _build_info.py 失败（不影响本次更新）: %s", e)



def get_latest_sha(branch: Optional[str] = None) -> Optional[str]:
    """获取更新源分支最新 SHA（按更新源配置依次尝试平台）。

    :param branch: 目标分支；空/None = ``DEFAULT_BRANCH``；非法分支名返回 None。
    """
    selected, branch_error = resolve_branch(branch)
    if branch_error:
        logger.warning("拒绝非法/跨线分支的 SHA 查询: %s", branch_error)
        return None
    for pf in select_platforms():
        try:
            resp = requests.get(
                api_url(pf, f"branches/{selected}"),
                headers=platform_headers(pf), verify=UPDATE_VERIFY_TLS, timeout=15,
            )
            if resp.status_code == 200:
                return json.loads(resp.content.decode("utf-8"))["commit"]["sha"]
        except Exception as e:
            logger.debug("查询 %s 最新 SHA 失败（尝试下一个平台）: %s", pf.get("label"), e)
            continue
    return None


def verify_update_integrity(src_dir: Path, platform: dict,
                            expected_sha: Optional[str] = None) -> None:
    """把解压出的源码目录钉到"已确认的云端提交 SHA"上。

    GitHub 的 zipball 顶层目录名为 ``{repo}-{commit_sha}``，因此可以用它做内容绑定：
    下载 → 解压后若目录名里的 sha 与目标提交不一致，说明
    （在已启用 TLS 校验的前提下）内容被替换或更新源发生了漂移 → 中止更新并保留
    `.update_backup`，绝不覆盖 backend/ 与 frontend/dist。

    :param expected_sha: 目标提交（按 commit 拉取时传入）；为空则查询分支最新 SHA。

    Gitee 的 archive 目录名可能不含 sha，只能依赖 TLS；目录名无法识别时记
    WARNING 放行，避免因命名差异把正常更新卡死。
    """
    match = _SHA_SUFFIX_RE.search(src_dir.name)
    if not match:
        logger.warning(
            "更新包目录名 %r 不含提交 SHA，跳过完整性绑定（依赖 TLS 校验）", src_dir.name)
        return
    got = match.group("sha")
    if expected_sha:
        expected = expected_sha
    elif platform.get("key") == "github":
        expected = get_latest_sha()
    else:
        logger.info("更新源 %s 的目录 SHA 前缀=%s（非 GitHub 且未指定目标提交，未做提交比对）",
                    platform.get("label"), got)
        return
    if not expected:
        logger.warning("无法获取目标提交 SHA，跳过完整性绑定（依赖 TLS 校验）")
        return
    if not expected.startswith(got) and not got.startswith(expected):
        raise RuntimeError(
            f"更新包完整性校验失败：下载内容的提交 {got} 与目标提交 "
            f"{expected[:7]} 不一致，已中止更新（未修改任何程序文件）")
    logger.info("更新包完整性校验通过（提交 %s）", got[:7])


def start_apply_update(target_sha: Optional[str] = None,
                       branch: Optional[str] = None) -> dict:
    """启动热更新后台任务（原 `POST /apply-update` 的逻辑）。

    :param target_sha: 目标提交；为空表示更新到分支最新提交。传入任意云端提交
        时用于「拉取指定 commit」（即使当前已是最新也允许回退/重拉）。
    :param branch: 目标分支；空/None = ``DEFAULT_BRANCH``（v17）。非法分支名直接拒绝
        （不回退默认，避免用户以为在测 dev 实际拉了 v17）。
    """
    raw = str(target_sha or "").strip()
    target = normalize_target_sha(raw) if raw else None
    if raw and target is None:
        return {"ok": False, "message": f"非法的提交 SHA：{raw[:40]}"}
    raw_branch = str(branch or "").strip()
    selected_branch, branch_error = resolve_branch(raw_branch)
    if branch_error:
        return {"ok": False, "message": branch_error}
    with STATUS_LOCK:
        if UPDATE_STATUS["running"]:
            logger.info("热更新请求被忽略：更新已在执行中")
            return {"ok": False, "message": "更新已在执行中"}
        UPDATE_STATUS.update({
            "running": True, "mode": "update", "branch": selected_branch,
            "target_sha": target or "",
            "phase": "", "percent": 0,
            "message": "", "error": "", "output": None,
        })
    threading.Thread(target=do_apply_update, args=(target, selected_branch),
                     daemon=True).start()
    return {"ok": True, "message": "更新任务已启动", "branch": selected_branch}


def start_apply_release_update() -> dict:
    """启动大更新后台任务（原 `POST /apply-release-update` 的逻辑）"""
    with STATUS_LOCK:
        if UPDATE_STATUS["running"]:
            logger.info("大更新请求被忽略：更新已在执行中")
            return {"ok": False, "message": "更新已在执行中"}
        UPDATE_STATUS.update({
            "running": True, "phase": "", "percent": 0,
            "message": "", "error": "", "output": None,
        })
    threading.Thread(target=do_apply_release_update, daemon=True).start()
    return {"ok": True, "message": "大更新任务已启动"}


def do_apply_update(target_sha: Optional[str] = None,
                    branch: Optional[str] = None) -> None:
    """热更新线程体（原 `_do_apply_update`）：下载 zipball → 完整性绑定 → 备份 →
    替换文件 → **覆盖校验** → 写 version.json → 请求重启。

    :param target_sha: 目标提交；为空表示分支最新提交。指定后下载该 commit 的
        归档包（允许在当前已是最新时拉取任意历史 commit）。
    :param branch: 目标分支；空/None = ``DEFAULT_BRANCH``（v17）。
    """
    target = normalize_target_sha(target_sha) if target_sha else None
    if target_sha and target is None:
        set_update_status(phase="error", percent=0, running=False,
                          message=f"更新失败：非法的提交 SHA {str(target_sha)[:40]}",
                          error="invalid_sha")
        return
    raw_branch = str(branch or "").strip()
    selected_branch, branch_error = resolve_branch(raw_branch)
    if branch_error:
        set_update_status(phase="error", percent=0, running=False,
                          message=f"更新失败：{branch_error}",
                          error="invalid_branch")
        return
    target_label = (f"提交 {target[:7]}" if target
                    else f"分支 {selected_branch} 的最新版本")
    try:
        project_root = Path(get_real_path(""))
        tmp_root = project_root / ".update_tmp"
        if tmp_root.exists():
            shutil.rmtree(tmp_root, ignore_errors=True)
        tmp_root.mkdir(parents=True, exist_ok=True)

        # ---- 1. 下载 zipball（按更新源配置依次尝试平台）----
        set_update_status(phase="downloading", percent=5,
                          message=f"正在下载{target_label}...")
        zip_path = tmp_root / "update.zip"
        download_ok = False
        pf = None
        for pf in select_platforms():
            if target:
                zip_url = pf["zip_commit_url"].format(
                    owner=pf["owner"], repo=pf["repo"], ref=target)
            else:
                zip_url = pf["zip_url"].format(
                    owner=pf["owner"], repo=pf["repo"], branch=selected_branch)
            try:
                with requests.get(zip_url, verify=UPDATE_VERIFY_TLS, timeout=60, stream=True) as r:
                    r.raise_for_status()
                    # Gitee 匿名下载 archive 可能触发机器验证：返回 200 + HTML 验证页而非 zip。
                    # 先根据 Content-Type 识别非 zip 响应，直接降级到下一个平台（如 GitHub）。
                    ctype = (r.headers.get("Content-Type") or "").lower()
                    if "zip" not in ctype and ("html" in ctype or "json" in ctype or "text/plain" in ctype):
                        logger.warning(f"从 {pf['label']} 下载更新包被拦截（Content-Type={ctype or '未知'}，疑似人机验证页），降级下一个更新源")
                        continue
                    total = int(r.headers.get("Content-Length", 0))
                    downloaded = 0
                    with open(zip_path, "wb") as f:
                        for chunk in r.iter_content(chunk_size=1024 * 256):
                            f.write(chunk)
                            downloaded += len(chunk)
                            if total:
                                pct = 5 + int(downloaded / total * 45)
                                set_update_status(phase="downloading", percent=pct, message=f"下载中 {downloaded // 1024}KB / {total // 1024}KB")
                    # 下载完成后校验文件确为 zip（部分验证页/代理未带正确 Content-Type 时的兜底判断）
                    if not zipfile.is_zipfile(zip_path):
                        logger.warning(f"从 {pf['label']} 下载的更新包不是有效 zip（可能返回了机器验证网页），降级下一个更新源")
                        continue
                    download_ok = True
                    break
            except Exception as e:
                logger.warning(f"从 {pf['label']} 下载更新包失败: {e}")
                continue
        if not download_ok:
            set_update_status(phase="error", percent=0, running=False,
                              message="更新包下载失败：所有更新源均不可达", error="download_failed")
            return

        # ---- 2. 解压 ----
        set_update_status(phase="extracting", percent=50, message="正在解压更新包...")
        extract_dir = tmp_root / "extract"
        extract_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract_dir)
        # 找到唯一顶层目录
        top_dirs = [d for d in extract_dir.iterdir() if d.is_dir()]
        if not top_dirs:
            raise RuntimeError("更新包结构异常：未找到源码目录")
        src_dir = top_dirs[0]
        # ---- 2-1. 完整性绑定：把解压内容钉到"已确认的云端提交"上 ----
        verify_update_integrity(src_dir, pf, expected_sha=target)

        # ---- 2.4 热更新前备份 backend + frontend/dist（失败可回滚）----
        backup_dir = backup_for_hot_update(project_root)

        # ---- 2.5 释放数据库文件占用（Windows 下 SQLite 连接会锁定文件，覆盖前必须释放）----
        # 更新完成后提示用户重启程序；重启后 ResourceDBManager 会自动重建连接读取新库
        try:
            from backend.tools.resource_db import ResourceDBManager
            if ResourceDBManager.dispose_engine():
                logger.info("已释放 ResourceDBManager 数据库连接，准备覆盖 src/database.db")
        except Exception as e:
            logger.warning(f"释放数据库连接失败（继续执行更新）：{e}")

        # ---- 3. 替换文件（先登记目标清单，替换后逐个校验）----
        all_files = sorted(p for p in src_dir.rglob("*") if p.is_file())
        planned: list[tuple[Path, Path]] = []
        for src_file in all_files:
            rel_path = src_file.relative_to(src_dir)
            if any(part in UPDATE_EXCLUDE_DIRS for part in rel_path.parts):
                continue
            if rel_path.name in UPDATE_EXCLUDE_FILES:
                continue
            planned.append((rel_path, src_file))
        total_files = len(planned)

        # ---- 3-0. 更新前快照：把「即将被覆盖的当前文件」打包留档（离线回滚用）----
        # 保证「上一版」永远有本地包可退：安装版基线从未下载过归档也能回滚。
        # 快照失败不阻断更新（只在完成消息里标注本次没有回滚点）。
        rollback_note = ""
        if planned:
            try:
                if snapshot_overwritten_files(
                        project_root, read_local_sha(),
                        [rel.as_posix() for rel, _ in planned],
                        message=f"更新前快照（{target_label}）"):
                    rollback_note = "，已保留回滚点"
            except Exception as e:
                logger.warning("更新前快照失败（本次没有回滚点）：%s", e)
        copied = 0
        failed_files: list[str] = []
        expected_files: dict[str, str] = {}
        replacement_started = bool(planned)
        for i, (rel, src_file) in enumerate(planned):
            dst = project_root / rel
            # 场景资源数据库覆盖前自动备份（保护用户本地编辑；同名 .bak 保留一份）
            if rel.as_posix() == "src/database.db" and dst.exists():
                try:
                    shutil.copy2(dst, dst.with_name("database.db.bak"))
                except Exception as e:
                    logger.warning(f"备份 database.db 失败（继续更新）：{e}")
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                src_sha = _file_sha256(src_file)
                shutil.copy2(src_file, dst)
                expected_files[rel.as_posix()] = src_sha
                copied += 1
            except Exception as e:
                failed_files.append(f"{rel.as_posix()}（{type(e).__name__}: {e}）")
                logger.warning("替换文件失败: %s -> %s: %s", src_file, dst, e)
            pct = 50 + int((i + 1) / max(total_files, 1) * 40)
            set_update_status(phase="replacing", percent=pct, message=f"正在替换文件 {i + 1}/{total_files}：{rel}")

        if total_files == 0:
            raise RuntimeError("更新包中没有可替换的文件（排除目录/文件后为空），已中止")
        if failed_files:
            raise RuntimeError(
                f"有 {len(failed_files)} 个文件替换失败（version.json 未更新）："
                + "；".join(failed_files[:5]))

        # ---- 3-1. 覆盖校验：每个目标文件都必须存在且内容一致（无遗漏）----
        set_update_status(phase="verifying-files", percent=91,
                          message="正在校验更新文件覆盖情况...")
        verify_replaced_files(project_root, expected_files)

        # ---- 4. 更新 version.json（仅在覆盖校验通过后）----
        set_update_status(phase="writing-version", percent=92, message="正在更新版本记录...")
        final_sha = target or get_latest_sha(selected_branch)
        if not final_sha:
            raise RuntimeError("无法获取本次更新的提交 SHA，version.json 未更新")
        write_version_json(final_sha, selected_branch)
        refresh_build_info(final_sha, selected_branch)

        # ---- 4-1. 保留本次下载的更新包（离线回滚用）----
        # 失败只告警：更新本身已经成功，不能因为"留包失败"把它判成失败。
        try:
            save_package(zip_path, final_sha, kind="download",
                         source=(pf or {}).get("key", ""),
                         message=f"更新到 {final_sha[:7]}")
            removed = prune_packages(project_root, protect_sha=final_sha)
            if removed:
                logger.info("已清理超出保留数量的旧更新包: %s",
                            ", ".join(sha[:7] for sha in removed))
        except Exception as e:
            logger.warning("保存/清理更新包失败（不影响本次更新）：%s", e)

        # ---- 5. 清理 ----
        shutil.rmtree(tmp_root, ignore_errors=True)

        # ---- 6. 请求程序自动重启（launcher 检测到 restart_request.json 后自动重启）----
        write_restart_request(mode="hot")
        set_update_status(
            phase="done", percent=100, running=False,
            message=f"更新完成（{final_sha[:7]}），共更新 {copied} 个文件{rollback_note}，程序即将自动重启生效。",
            output=str(project_root),
        )
    except Exception as e:
        logger.error("热更新失败: %s", e, exc_info=e)
        restore_note = ""
        if locals().get("replacement_started") and locals().get("backup_dir") is not None:
            try:
                restored, failed_restore = restore_hot_update_backup(
                    project_root, backup_dir,
                    [rel.as_posix() for rel, _ in locals().get("planned", [])])
                if restored:
                    restore_note = f"；已自动还原 {restored} 个文件"
                if failed_restore:
                    restore_note += f"；{len(failed_restore)} 个文件还原失败，请用回滚包手动恢复"
            except Exception as restore_error:
                logger.error("更新失败后自动还原异常: %s", restore_error, exc_info=restore_error)
                restore_note = "；自动还原异常，请用回滚包手动恢复"
        set_update_status(phase="error", percent=0, running=False,
                          message=f"更新失败：{e}{restore_note}", error=str(e))


def do_apply_release_update() -> None:
    """大更新线程体（原 `_do_apply_release_update`）：下载安装包 → 校验 sha256 → 请求安装重启"""
    try:
        project_root = Path(get_real_path(""))
        local_version = read_client_version()
        info = check_full_update(local_version)
        if not info.get("ok"):
            set_update_status(phase="error", percent=0, running=False,
                              message=info.get("message", "检查大更新失败"), error="check_failed")
            return
        if not info.get("has_update") or not info.get("asset"):
            set_update_status(phase="error", percent=0, running=False,
                              message="当前已是最新正式版本，无需安装更新", error="no_update")
            return

        asset = info["asset"]
        download_url = asset["download_url"]
        expected_digest = asset.get("digest") or ""
        pending = project_root / "log" / "pending_update"
        pending.mkdir(parents=True, exist_ok=True)
        installer_path = pending / asset["name"]
        tmp_path = pending / (asset["name"] + ".part")

        # ---- 1. 下载安装包（stream + 进度）----
        set_update_status(phase="downloading-installer", percent=2, message="正在下载新版本安装包...")
        with requests.get(download_url, verify=UPDATE_VERIFY_TLS, timeout=60, stream=True) as r:
            r.raise_for_status()
            total = int(r.headers.get("Content-Length", 0))
            downloaded = 0
            with open(tmp_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 256):
                    if not chunk:
                        continue
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total:
                        pct = 2 + int(downloaded / total * 90)
                        set_update_status(
                            phase="downloading-installer", percent=pct,
                            message=f"下载安装包中 {downloaded // 1024 // 1024}MB / {total // 1024 // 1024}MB",
                        )

        # ---- 2. 校验 sha256（GitHub asset digest 格式 sha256:<hex>）----
        set_update_status(phase="verifying", percent=94, message="正在校验安装包完整性...")
        if expected_digest and ":" in expected_digest:
            import hashlib
            h = hashlib.sha256()
            with open(tmp_path, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            actual = f"sha256:{h.hexdigest()}"
            if actual.lower() != expected_digest.lower():
                tmp_path.unlink(missing_ok=True)
                set_update_status(phase="error", percent=0, running=False,
                                  message="安装包完整性校验失败，已中止", error="digest_mismatch")
                return
        tmp_path.replace(installer_path)

        # ---- 3. 请求程序退出并由 launcher 静默安装重启（full 模式）----
        if not write_restart_request(mode="full", installer=str(installer_path)):
            set_update_status(phase="error", percent=0, running=False,
                              message="无法写入重启请求", error="write_request")
            return
        set_update_status(
            phase="done", percent=100, running=False,
            message=f"安装包已就绪（{asset['name']}），程序即将自动重启完成升级。",
            output=str(installer_path),
        )
    except Exception as e:
        logger.error("大更新失败: %s", e, exc_info=e)
        set_update_status(phase="error", percent=0, running=False, message=f"大更新失败：{e}", error=str(e))


__all__ = [
    "GITHUB_OWNER", "GITHUB_REPO", "BRANCH", "DEFAULT_BRANCH",
    "INSTALLER_ASSET_PREFIX",
    "PLATFORM_GITHUB", "PLATFORM_GITEE", "PLATFORMS", "AUTO_PLATFORM_ORDER",
    "UPDATE_STATUS", "STATUS_LOCK", "UPDATE_VERIFY_TLS",
    "set_update_status", "update_status_snapshot", "get_update_source",
    "get_github_pat", "platform_headers", "github_pat_configured",
    "select_platforms", "api_url", "get_releases_url",
    "check_full_update", "check_update", "read_local_sha",
    "write_restart_request", "backup_for_hot_update",
    "UPDATE_EXCLUDE_DIRS", "UPDATE_EXCLUDE_FILES", "get_latest_sha",
    "normalize_target_sha", "normalize_branch",
    "default_branch", "branch_options", "client_update_meta", "resolve_branch",
    "verify_replaced_files", "write_version_json",
    "refresh_build_info",
    "verify_update_integrity", "start_apply_update", "start_apply_release_update",
    "do_apply_update", "do_apply_release_update",
]
